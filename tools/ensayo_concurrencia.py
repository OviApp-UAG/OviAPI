#!/usr/bin/env python
"""Ensayo de concurrencia de OviAPI (API-004, SRS §1.3.1).

Uso:
    python tools/ensayo_concurrencia.py --servidor gthread|hilos [--evidencia CARPETA] [--ayuda]

Crea una base propia ``<DB_NAME>_ensayo`` (y la borra al terminar), migra, carga la base
sintética A/B, arranca el servidor, ejecuta peticiones solapadas contra rutas de ensayo que
ejercitan controles reales de ``core`` y contra las rutas reales de registro y verificación
de API-005 (``/api/v1/auth/``), y escribe evidencia en Markdown y JSON.

Los procesos del ensayo no leen ``.env`` (``PYTHON_DOTENV_DISABLED=1``) y reciben fijas todas
las variables que lee ``config/settings.py`` (``ENTORNO_ENSAYO``); del ``.env`` local solo se
toman las ``DB_*`` que falten en el entorno.

Modos:
    gthread  Gunicorn ``--worker-class gthread --workers 2 --threads 2`` (solo Linux/macOS).
    hilos    Servidor WSGI multihilo de UN proceso (cualquier sistema). NO acredita gthread
             ni varios procesos: lo que requiere más de un proceso queda «no ejecutado».

Códigos de salida:
    0   todo lo ejecutado pasó y los canarios fallaron como debían
    1   alguna comprobación falló o un canario no detectó su defecto
    2   el entorno no permitió ejecutar (sin base de datos, sin Gunicorn, modo no disponible)
    64  argumentos incorrectos

Solo biblioteca estándar más dependencias de requirements.txt (psycopg, python-dotenv).
"""

import argparse
import http.client
import importlib.util
import itertools
import json
import os
import platform
import re
import secrets
import signal
import socket
import statistics
import subprocess
import sys
import threading
import time
import traceback
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from urllib.parse import urlencode
from zoneinfo import ZoneInfo

RAIZ = Path(__file__).resolve().parent.parent
if str(RAIZ) not in sys.path:
    sys.path.insert(0, str(RAIZ))

from ensayo import datos as D  # noqa: E402
from ensayo import evaluacion as E  # noqa: E402

SALIDA_OK, SALIDA_FALLO, SALIDA_ENTORNO, SALIDA_USO = 0, 1, 2, 64
ZONA = ZoneInfo('America/Mexico_City')
PROCESOS, HILOS = 2, 2
PAUSA_MS = 40
PREFIJO = '/api/ensayo'
NOMBRE_APP_BD = 'oviapi-ensayo'


class EntornoNoDisponible(Exception):
    """El entorno no permite ejecutar el ensayo (código 2)."""


class FalloPreparacion(Exception):
    """La preparación o el arranque del servidor falló por el código (código 1)."""


# ------------------------------------------------------------------------- argumentos


class Argumentos(argparse.ArgumentParser):
    def error(self, message):
        self.print_usage(sys.stderr)
        sys.stderr.write(f'{self.prog}: error: {message}\n')
        sys.exit(SALIDA_USO)


def leer_argumentos(argv):
    parser = Argumentos(
        prog='python tools/ensayo_concurrencia.py', add_help=False,
        description='Ensayo de concurrencia de OviAPI (API-004). Ver el docstring del script.',
    )
    parser.add_argument('--servidor', choices=['gthread', 'hilos'],
                        help='gthread: Gunicorn 2×2 (Linux/macOS); hilos: un proceso multihilo (no acredita gthread)')
    parser.add_argument('--evidencia', default=None,
                        help='Carpeta de evidencia (por omisión build/evidencia/ en la raíz del repositorio)')
    parser.add_argument('--ayuda', '-h', action='store_true', help='Muestra esta ayuda')
    args = parser.parse_args(argv)
    if args.ayuda:
        parser.print_help()
        print('\n' + (__doc__ or '').strip())
        sys.exit(SALIDA_OK)
    if not args.servidor:
        parser.error('falta --servidor gthread|hilos')
    return args


# ------------------------------------------------------------------------- entorno y base


def es_windows():
    return os.name == 'nt' or sys.platform.startswith('win')


def verificar_modo(modo):
    if modo == 'gthread':
        if es_windows():
            raise EntornoNoDisponible(
                'El modo gthread requiere Gunicorn, que solo funciona en Linux/macOS. '
                'Este ensayo se ejecuta en CI (Ubuntu) o en Linux. En Windows usa '
                '--servidor hilos, que valida la lógica del ensayo pero NO acredita gthread.'
            )
        if importlib.util.find_spec('gunicorn') is None:
            raise EntornoNoDisponible('Gunicorn no está instalado en este entorno (ver requirements.txt).')


VARIABLES_CONEXION = ('DB_NAME', 'DB_HOST', 'DB_PORT', 'DB_USER', 'DB_PASSWORD')


def conexion_de_env():
    """Solo las variables ``DB_*`` del ``.env`` local, si existe y no está desactivado.

    No modifica ``os.environ``: el resto del ``.env`` de quien desarrolla (versión del aviso,
    entrega de códigos, límites, proxies…) nunca llega a los procesos del ensayo.
    """
    if os.environ.get('PYTHON_DOTENV_DISABLED', '').casefold() in {'1', 'true', 't', 'yes', 'y'}:
        return {}
    try:
        from dotenv import dotenv_values
    except ImportError:
        return {}
    ruta = RAIZ / '.env'
    if not ruta.is_file():
        return {}
    valores = dotenv_values(ruta)
    return {k: valores[k] for k in VARIABLES_CONEXION if valores.get(k) is not None}


def leer_conexion():
    archivo = conexion_de_env()

    def valor(nombre, omision):
        # El entorno manda sobre el .env (igual que load_dotenv, que no sobrescribe).
        return os.environ.get(nombre, archivo.get(nombre, omision))

    nombre = valor('DB_NAME', 'oviapp')
    base = f'{nombre}_ensayo'
    if not base.endswith('_ensayo') or not re.fullmatch(r'[A-Za-z0-9_]{1,63}', base):
        raise EntornoNoDisponible('El nombre de la base de ensayo no es válido (letras, números y guion bajo).')
    return {
        'host': valor('DB_HOST', '127.0.0.1'),
        'port': valor('DB_PORT', '5432'),
        'user': valor('DB_USER', 'oviapp'),
        'password': valor('DB_PASSWORD', ''),
        'base_ensayo': base,
        'origen_conexion': 'entorno' if all(k in os.environ for k in ('DB_NAME', 'DB_HOST', 'DB_USER'))
        else ('.env y entorno' if archivo else 'entorno y valores por omisión'),
    }


def conectar_admin(conf):
    try:
        import psycopg
    except ImportError as exc:
        raise EntornoNoDisponible('psycopg no está instalado (ver requirements.txt).') from exc
    ultimo = None
    for base in ('postgres', 'template1'):
        try:
            return psycopg.connect(
                host=conf['host'], port=conf['port'], user=conf['user'], password=conf['password'],
                dbname=base, autocommit=True, connect_timeout=10,
                application_name='oviapi-ensayo-conductor',
            )
        except psycopg.Error as exc:
            ultimo = exc
    primera_linea = str(ultimo).strip().splitlines()[0] if str(ultimo).strip() else type(ultimo).__name__
    raise EntornoNoDisponible(
        f"No se pudo conectar a PostgreSQL en {conf['host']}:{conf['port']}: {primera_linea}"
    )


def _exigir_base_ensayo(base):
    if not base.endswith('_ensayo'):
        raise EntornoNoDisponible(f'Se rechaza operar sobre «{base}»: no termina en _ensayo.')


def recrear_base(conf):
    from psycopg import sql

    base = conf['base_ensayo']
    _exigir_base_ensayo(base)
    with conectar_admin(conf) as con:
        con.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(sql.Identifier(base)))
        try:
            con.execute(sql.SQL('CREATE DATABASE {}').format(sql.Identifier(base)))
        except Exception as exc:
            raise EntornoNoDisponible(f'El rol no pudo crear la base de ensayo: {type(exc).__name__}') from exc


def borrar_base(conf):
    from psycopg import sql

    base = conf['base_ensayo']
    _exigir_base_ensayo(base)
    with conectar_admin(conf) as con:
        con.execute(sql.SQL('DROP DATABASE IF EXISTS {} WITH (FORCE)').format(sql.Identifier(base)))


# Configuración fija de los procesos del ensayo (manage.py y servidor). Cubre TODAS las
# variables que lee config/settings.py (ensayo/tests.py lo comprueba con su AST), así que el
# resultado no depende del .env de quien desarrolla, del entorno heredado ni de CI.
ENTORNO_ENSAYO = {
    'DJANGO_SETTINGS_MODULE': 'config.settings_ensayo',
    'OVIAPI_ENSAYO': '1',
    'DJANGO_DEBUG': 'false',
    'DJANGO_ALLOWED_HOSTS': '127.0.0.1,localhost',
    'CORS_ALLOWED_ORIGINS': 'http://127.0.0.1:5173',
    'CSRF_TRUSTED_ORIGINS': 'http://127.0.0.1:5173',
    # API-005: versión del aviso propia del ensayo (sin el prefijo de desarrollo «dev-»),
    # entrega de ensayo, límites explícitos y un proxy de confianza para simular orígenes.
    'PRIVACY_NOTICE_VERSION': D.AVISO_ENSAYO,
    'VERIFICATION_DELIVERY_BACKEND': D.ENTREGA_ENSAYO,
    'CONTACT_VERIFICATION_REQUIRED': 'true',
    'REGISTRATION_RATE_LIMIT_PER_HOUR': str(D.LIMITE_REGISTRO_HORA),
    'VERIFICATION_DESTINATION_RESEND_SECONDS': '60',
    'VERIFICATION_DESTINATION_SENDS_PER_HOUR': '5',
    'VERIFICATION_DESTINATION_SENDS_PER_DAY': '10',
    'TRUSTED_PROXY_COUNT': str(D.PROXIES_CONFIANZA),
    # API-020: el ensayo no usa almacén de evidencias. Se fijan sus variables para no heredar
    # las del equipo: sin almacén, las rutas files/ responden 503.
    'EVIDENCE_STORAGE_BACKEND': '',
    'EVIDENCE_S3_BUCKET': '',
    'EVIDENCE_S3_REGION': '',
    'EVIDENCE_S3_ENDPOINT_URL': '',
    'EVIDENCE_URL_TTL_SECONDS': '300',
    # API-013: versión de las condiciones de afiliación propia del ensayo y sin días inhábiles
    # adicionales (el plazo de las bajas preparadas ya venció).
    'AFFILIATION_TERMS_VERSION': D.TERMINOS_AFILIACION,
    'AFFILIATION_NON_WORKING_DAYS': '',
    # Ningún proceso del ensayo lee .env (python-dotenv respeta esta variable).
    'PYTHON_DOTENV_DISABLED': '1',
    'PYTHONUNBUFFERED': '1',
    'PYTHONIOENCODING': 'utf-8',
}
PREFIJOS_NO_HEREDADOS = ('DJANGO_', 'DB_', 'OVIAPI_')


def entorno_hijo(conf):
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith(PREFIJOS_NO_HEREDADOS) and k not in ENTORNO_ENSAYO
    }
    env.update(ENTORNO_ENSAYO)
    env.update({
        'DB_NAME': conf['base_ensayo'],
        'DB_HOST': conf.get('host', '127.0.0.1'),
        'DB_PORT': str(conf.get('port', '5432')),
        'DB_USER': conf.get('user', 'oviapp'),
        'DB_PASSWORD': conf.get('password', ''),
        # Clave desechable propia del ensayo: nunca la del entorno de desarrollo o producción.
        'DJANGO_SECRET_KEY': 'ensayo-' + secrets.token_urlsafe(48),
    })
    return env


def configuracion_api005_esperada():
    return {
        'privacy_notice_version': D.AVISO_ENSAYO,
        'verification_delivery_backend': D.ENTREGA_ENSAYO,
        'registration_rate_limit_per_hour': D.LIMITE_REGISTRO_HORA,
        'destination_resend_seconds': 60,
        'destination_sends_per_hour': 5,
        'destination_sends_per_day': 10,
        'trusted_proxy_count': D.PROXIES_CONFIANZA,
        'debug': False,
    }


def manage(env, *argumentos, timeout=600):
    resultado = subprocess.run(
        [sys.executable, 'manage.py', *argumentos], cwd=RAIZ, env=env,
        capture_output=True, text=True, encoding='utf-8', errors='replace', timeout=timeout,
    )
    if resultado.returncode != 0:
        cola = (resultado.stdout + resultado.stderr).strip().splitlines()[-25:]
        raise FalloPreparacion(f'manage.py {" ".join(argumentos)} falló:\n' + '\n'.join(cola))
    return resultado.stdout


def puerto_libre():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(('127.0.0.1', 0))
        return sock.getsockname()[1]


def ejecutable_gunicorn():
    """El script gunicorn del mismo entorno virtual; si no existe, ``python -m gunicorn``."""
    script = Path(sys.executable).with_name('gunicorn')
    return [str(script)] if script.exists() else [sys.executable, '-m', 'gunicorn']


def comando_servidor(modo, puerto):
    if modo == 'gthread':
        return [
            *ejecutable_gunicorn(), 'config.wsgi:application',
            '--worker-class', 'gthread', '--workers', str(PROCESOS), '--threads', str(HILOS),
            '--bind', f'127.0.0.1:{puerto}',
            '--config', str(RAIZ / 'ensayo' / 'gunicorn_ensayo.py'),
            '--timeout', '60', '--graceful-timeout', '10', '--log-level', 'info',
            '--error-logfile', '-',
        ]
    return [sys.executable, '-m', 'ensayo.servidor_hilos', '--puerto', str(puerto)]


def comando_legible(comando):
    primero = 'python' if comando[0] == sys.executable else Path(comando[0]).name
    partes = [primero, *comando[1:]]
    return ' '.join(p.replace(str(RAIZ) + os.sep, '').replace(str(RAIZ), '.') for p in partes)


def detener(proceso):
    if proceso is None or proceso.poll() is not None:
        return
    try:
        if os.name == 'nt':
            proceso.terminate()
        else:
            proceso.send_signal(signal.SIGTERM)
        proceso.wait(timeout=25)
    except subprocess.TimeoutExpired:
        proceso.kill()
        proceso.wait(timeout=10)


# ------------------------------------------------------------------------- cliente HTTP


class Cliente:
    def __init__(self, puerto):
        self.puerto = puerto

    def pedir(self, metodo, ruta, cuenta=None, cuerpo=None, timeout=90, origen=None):
        conexion = http.client.HTTPConnection('127.0.0.1', self.puerto, timeout=timeout)
        encabezados = {'Accept': 'application/json'}
        if cuenta:
            encabezados['X-Ensayo-Cuenta'] = cuenta
        if origen:
            # Con TRUSTED_PROXY_COUNT=1 el servidor toma este salto como origen del cliente
            # (apps.accounts.origin); así se simulan clientes distintos desde un solo equipo.
            encabezados['X-Forwarded-For'] = origen
        datos = None
        if cuerpo is not None:
            datos = json.dumps(cuerpo).encode('utf-8')
            encabezados['Content-Type'] = 'application/json'
        inicio = time.monotonic()
        try:
            conexion.request(metodo, ruta, body=datos, headers=encabezados)
            respuesta = conexion.getresponse()
            crudo = respuesta.read()
            try:
                cuerpo_respuesta = json.loads(crudo) if crudo else None
            except ValueError:
                cuerpo_respuesta = None
            return {
                'estado_http': respuesta.status,
                'x_request_id': respuesta.getheader('X-Request-ID'),
                'encabezados': {
                    'cache_control': respuesta.getheader('Cache-Control'),
                    'retry_after': respuesta.getheader('Retry-After'),
                    'pid': respuesta.getheader('X-Ensayo-Pid'),
                    'hilo': respuesta.getheader('X-Ensayo-Hilo'),
                },
                'cuerpo': cuerpo_respuesta,
                'error': None,
                'duracion_ms': round((time.monotonic() - inicio) * 1000, 1),
            }
        except (OSError, http.client.HTTPException) as exc:
            return {
                'estado_http': None, 'x_request_id': None, 'encabezados': {}, 'cuerpo': None,
                'error': f'{type(exc).__name__}: {exc}',
                'duracion_ms': round((time.monotonic() - inicio) * 1000, 1),
            }
        finally:
            conexion.close()

    def datos(self, metodo, ruta, cuenta=D.CUENTA_A, cuerpo=None):
        respuesta = self.pedir(metodo, ruta, cuenta, cuerpo)
        datos = E.datos_de(respuesta)
        if datos is None:
            raise FalloPreparacion(f'{metodo} {ruta}: {E.describir(respuesta)}')
        return datos


def simultaneas(tareas):
    """Ejecuta las tareas del CLIENTE liberadas a la vez con una barrera."""
    barrera = threading.Barrier(len(tareas))

    def correr(tarea):
        try:
            barrera.wait(timeout=30)
        except threading.BrokenBarrierError:
            pass
        return tarea()

    with ThreadPoolExecutor(max_workers=len(tareas)) as grupo:
        return list(grupo.map(correr, tareas))


def en_paralelo(tareas, hilos):
    with ThreadPoolExecutor(max_workers=hilos) as grupo:
        return list(grupo.map(lambda tarea: tarea(), tareas))


def esperar_servidor(cliente, proceso, log, segundos=45):
    limite = time.monotonic() + segundos
    while time.monotonic() < limite:
        if proceso.poll() is not None:
            raise FalloPreparacion(f'El servidor terminó al arrancar (código {proceso.returncode}).\n' + cola_log(log))
        respuesta = cliente.pedir('GET', '/api/v1/health/', timeout=3)
        if respuesta['estado_http'] == 200:
            return
        time.sleep(0.25)
    raise FalloPreparacion(f'El servidor no respondió en {segundos} s.\n' + cola_log(log))


def cola_log(ruta, lineas=25):
    try:
        return '\n'.join(Path(ruta).read_text(encoding='utf-8', errors='replace').splitlines()[-lineas:])
    except OSError:
        return '(sin registro del servidor)'


# ------------------------------------------------------------------------- comprobaciones


def ruta(nombre, **parametros):
    consulta = urlencode({k: v for k, v in parametros.items() if v is not None})
    return f'{PREFIJO}/{nombre}/' + (f'?{consulta}' if consulta else '')


def conteos(cliente, **parametros):
    return cliente.datos('GET', ruta('conteos', **parametros))


# El instante UTC de la fecha y hora efectivas que envía ``cuerpo_parto``.
INSTANTE_PARTO = '2026-11-10T18:00:00Z'


def cuerpo_parto(madre, rancho, operacion, crias, dispositivo=D.DISPOSITIVO_A06):
    return {
        'operation_id': operacion,
        'device_id': dispositivo,
        'mother_id': madre,
        'ranch_id': rancho,
        'effective_date': '2026-11-10',
        'effective_time': '18:00:00Z',
        'registration_kind': 'HISTORICAL',
        'pregnancy_id': None,
        'evidence_pending': True,
        'reason': 'Gestación previa no documentada en el ensayo',
        'offspring': [
            {'breed_code': 'PELIBUEY', 'color_code': 'BLANCO', 'birth_condition': 'LIVE', **cria}
            for cria in crias
        ],
    }


# API-021: la ruta real de partos, con la cuenta, el rancho y las madres de ensayo.datos.
RAIZ_PARTOS = f'/api/v1/ranches/{D.RANCHO_PARTOS}'
RUTA_PARTOS = f'{RAIZ_PARTOS}/births/'


def cuerpo_parto_producto(madre, operacion, crias, **extra):
    """Parto de DOC-002 §1.6.2: sin gestación previa (D4-PARTO), con su motivo y hora conocida."""
    return {
        'operation_id': operacion,
        'madre_id': madre,
        'fecha_efectiva': '2026-11-10',
        'hora_efectiva': '18:00:00Z',
        'responsable_id': D.CUENTAS_PARTOS[D.CUENTA_P]['public_id'],
        'motivo_sin_gestacion': 'Gestación previa no documentada en el ensayo',
        'crias': [
            {'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO', 'condicion_nacimiento': 'LIVE',
             'padre': {'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Sin información paterna en el ensayo'},
             **cria}
            for cria in crias
        ],
        **extra,
    }


RUTA_REGISTRO = '/api/v1/auth/register/'
RUTA_TELEFONO = '/api/v1/auth/phone-verifications/'
RUTA_CORREO = '/api/v1/auth/email-verifications/'
# Frase de las cuentas ficticias que crea el ensayo en su base desechable. No es un secreto.
FRASE_ENSAYO = 'frase larga de ensayo para cuentas ficticias'
LIMITE_DESAFIOS_ORIGEN = 5  # apps.accounts.services.SENDS_PER_HOUR (regla 2.5, no configurable)
INTERVALO_DESTINO_S = 60


def ruta_confirmar(desafio):
    return f'/api/v1/auth/verifications/{desafio}/confirm/'


def cuerpo_registro(nombre, telefono, email):
    return {
        'nombre': nombre, 'telefono': telefono, 'email': email, 'password': FRASE_ENSAYO,
        'privacy_notice_version': D.AVISO_ENSAYO, 'privacy_accepted': True,
    }


class Ensayo:
    def __init__(self, modo, cliente):
        self.modo = modo
        self.cliente = cliente
        self.resultados = []
        self.configuraciones = {}
        self.respuestas_reparto = []
        self.latencias = {}
        self.respuestas_auth = []
        self.rafagas_auth = {}
        self.api005_configuracion = None
        self.reciclado_inicio = None
        self.reciclado_primero = None
        self.env = None
        self.operaciones_api013 = itertools.count(9001)

    def registrar(self, resultado):
        self.resultados.append(resultado)
        marca = resultado.estado + (' (defecto detectado)' if resultado.canario and resultado.estado == E.PASO else '')
        print(f'  [{marca}] {resultado.nombre}: {resultado.observado}', flush=True)
        for defecto in resultado.defectos[:5]:
            print(f'      - {defecto}', flush=True)

    def configuracion(self, cuenta=D.CUENTA_A):
        datos = self.cliente.datos('GET', ruta('configuracion'), cuenta)
        self.configuraciones.setdefault(datos['pid'], datos)
        return datos

    # --- identidad, reparto y conexiones

    def identidad(self, total=96, simultaneas_cliente=8):
        combinaciones = itertools.cycle([
            (D.CUENTA_A, D.RANCHO_A, True), (D.CUENTA_B, D.RANCHO_B, True),
            (D.CUENTA_W, D.RANCHO_A, True), (D.CUENTA_A, D.RANCHO_B, False),
            (D.CUENTA_B, D.RANCHO_A, False),
        ])
        solicitudes = []
        for indice in range(total):
            cuenta, rancho, vinculado = next(combinaciones)
            solicitudes.append({'cuenta': cuenta, 'rancho': rancho, 'vinculado': vinculado, 'marca': f'id-{indice:04d}'})

        muestras, detener_muestreo = [], threading.Event()

        def muestrear():
            while not detener_muestreo.is_set():
                respuesta = self.cliente.pedir('GET', ruta('configuracion'), D.CUENTA_B)
                datos = E.datos_de(respuesta)
                if datos:
                    muestras.append(datos['base_datos']['conexiones_aplicacion'])
                    self.configuraciones.setdefault(datos['pid'], datos)
                detener_muestreo.wait(0.1)

        muestreador = threading.Thread(target=muestrear, name='muestreo-conexiones', daemon=True)
        muestreador.start()
        try:
            respuestas = en_paralelo([
                (lambda s=s: self.cliente.pedir('GET', ruta(
                    'identidad', rancho=s['rancho'], marca=s['marca'], pausa_ms=PAUSA_MS,
                ), s['cuenta'])) for s in solicitudes
            ], simultaneas_cliente)
        finally:
            detener_muestreo.set()
            muestreador.join(timeout=30)

        concurrencia = {'peticiones': total, 'simultaneas_cliente': simultaneas_cliente, 'pausa_ms': PAUSA_MS,
                        'cuentas': sorted(D.CUENTAS), 'muestreo_paralelo': 'configuracion cada 100 ms'}
        pares = list(zip(solicitudes, respuestas))
        self.respuestas_reparto.extend(E.datos_de(r) for r in respuestas)
        self.latencias['identidad'] = [r['duracion_ms'] for r in respuestas]
        self.registrar(E.evaluar_identidad(pares, concurrencia))

        time.sleep(1.0)
        despues = self.configuracion()['base_datos']
        hilos_totales = PROCESOS * HILOS if self.modo == E.MODO_GTHREAD else simultaneas_cliente + 1
        conn_max_age = despues.get('conn_max_age') or 0
        limite_despues = 1 if conn_max_age == 0 else hilos_totales
        self.registrar(E.evaluar_conexiones(
            muestras, despues['conexiones_aplicacion'], hilos_totales, limite_despues,
            {**concurrencia, 'hilos_de_atencion_esperados': hilos_totales, 'conn_max_age': conn_max_age},
        ))
        return concurrencia

    def reparto(self, concurrencia):
        self.registrar(E.evaluar_reparto(self.respuestas_reparto, self.modo, PROCESOS, HILOS, concurrencia))

    # --- canarios

    def canario_identidad(self, total=48, simultaneas_cliente=8, intentos=3):
        resultado = None
        for intento in range(1, intentos + 1):
            solicitudes = [
                {'cuenta': (D.CUENTA_A, D.CUENTA_B)[i % 2], 'marca': f'can-{intento}-{i:03d}'}
                for i in range(total)
            ]
            respuestas = en_paralelo([
                (lambda s=s: self.cliente.pedir('GET', ruta(
                    'canario/identidad-global', marca=s['marca'], pausa_ms=PAUSA_MS,
                ), s['cuenta'])) for s in solicitudes
            ], simultaneas_cliente)
            self.respuestas_reparto.extend(E.datos_de(r) for r in respuestas)
            resultado = E.evaluar_canario_identidad(list(zip(solicitudes, respuestas)), {
                'peticiones': total, 'simultaneas_cliente': simultaneas_cliente, 'pausa_ms': PAUSA_MS,
                'intento': intento, 'intentos_maximos': intentos,
            })
            if resultado.estado == E.PASO:
                break
        self.registrar(resultado)

    def canario_candado(self, claves=1, por_clave=8, intentos=10):
        # Una clave por ronda: el primer envío que recibe cada proceso consulta antes de que
        # el otro inserte, que es justo la carrera que el candado local no puede impedir.
        rondas = intentos if self.modo == E.MODO_GTHREAD else 2
        filas = {}
        resultado = None
        for intento in range(1, rondas + 1):
            lote = [f'canario-{intento}-{k}' for k in range(claves)]
            tareas = [
                (lambda clave=clave, i=i: self.cliente.pedir(
                    'POST', ruta('canario/alta-unica'), (D.CUENTA_A, D.CUENTA_B)[i % 2],
                    {'clave': clave, 'pausa_ms': 50},
                ))
                for clave in lote for i in range(por_clave)
            ]
            simultaneas(tareas)
            for clave in lote:
                datos = conteos(self.cliente, clave_canario=clave)
                filas[clave] = (datos['canario_filas'], datos['canario_pids'])
            resultado = E.evaluar_canario_candado(filas, self.modo, {
                'claves': claves, 'peticiones_por_clave': por_clave, 'simultaneas_cliente': claves * por_clave,
                'pausa_ms': 50, 'intento': intento, 'intentos_maximos': rondas,
            })
            if resultado.estado == E.PASO:
                break
        self.registrar(resultado)

    # --- A-06 idempotencia, otro contenido, otra cuenta, rollback

    def a06(self, envios=20):
        crias = [dict(c) for c in D.CRIAS_A06]
        cuerpo = cuerpo_parto(D.MADRE_IDEMPOTENCIA_A, D.RANCHO_A, D.OPERACION_A06, crias)
        antes = conteos(self.cliente)['totales']

        def enviar(c=cuerpo, cuenta=D.CUENTA_W):
            return self.cliente.pedir('POST', ruta('partos'), cuenta, c)

        ronda1 = simultaneas([enviar] * envios)
        ronda2 = simultaneas([enviar] * envios)
        self.latencias['a06'] = [r['duracion_ms'] for r in ronda1 + ronda2]

        otro = cuerpo_parto(D.MADRE_IDEMPOTENCIA_A, D.RANCHO_A, D.OPERACION_A06,
                            [{**crias[0], 'birth_weight': '3.60'}, crias[1]])
        antes_conflicto = conteos(self.cliente)['totales']
        conflicto = simultaneas([lambda: enviar(otro)] * 10)
        despues_conflicto = conteos(self.cliente)['totales']
        reenvio = [enviar()]

        despues = conteos(self.cliente, operation_id=D.OPERACION_A06, madre=D.MADRE_IDEMPOTENCIA_A)
        observados = {
            'partos_madre': despues['partos_madre'], 'crias_madre': despues['crias_madre'],
            'operaciones_con_id': despues['operaciones_con_id'],
            **{f'nuevas_{k}': despues['totales'][k] - antes[k] for k in antes},
        }
        esperados = {
            'partos_madre': 1, 'crias_madre': 2, 'operaciones_con_id': 1,
            'nuevas_animales': 2, 'nuevas_partos': 1, 'nuevas_crias': 2, 'nuevas_folios': 2,
            'nuevas_operaciones': 1, 'nuevas_mediciones': 2,
        }
        self.registrar(E.evaluar_idempotencia(
            [ronda1, ronda2, reenvio], observados, esperados, 2,
            {'envios': f'{envios} simultáneos + {envios} simultáneos + 1 tras el conflicto',
             'cuenta': D.CUENTA_W, 'operation_id': D.OPERACION_A06},
        ))
        self.registrar(E.evaluar_conflicto_idempotencia(
            conflicto, antes_conflicto, despues_conflicto,
            {'envios': '10 simultáneos', 'cambio': 'birth_weight de la primera cría 3.50 → 3.60'},
        ))

        primera = next((E.datos_de(r) for r in ronda1 if r['estado_http'] == 200), None)
        self.auditoria_parto(primera, cuerpo, envios)
        cuerpo_b = cuerpo_parto(D.MADRE_IDEMPOTENCIA_B, D.RANCHO_B, D.OPERACION_A06, crias)
        respuesta_b = self.cliente.pedir('POST', ruta('partos'), D.CUENTA_B, cuerpo_b)
        resultado_b = E.evaluar_operacion_por_cuenta(respuesta_b, primera, {
            'envios': 1, 'cuenta': D.CUENTA_B, 'mismo_operation_id': D.OPERACION_A06,
        })
        total_ops = conteos(self.cliente, operation_id=D.OPERACION_A06)['operaciones_con_id']
        if total_ops != 2:
            resultado_b.defectos.append(f'{total_ops} operaciones con ese operation_id (se esperaban 2, una por cuenta)')
            resultado_b.estado = E.FALLO
        self.registrar(resultado_b)

        # Segunda cría inválida a mitad de la transacción: el responsable del faltante no existe.
        operacion_rb = D.U(8001)
        crias_rb = [
            {'client_ref': D.U(8002), 'folio': 'ENS-RB-001', 'sex': 'FEMALE', 'birth_weight': '3.20'},
            {'client_ref': D.U(8003), 'folio': 'ENS-RB-002', 'sex': 'MALE', 'faltantes': [{
                'field': 'birth_weight', 'motivo': 'Báscula no disponible en el ensayo',
                'responsable_id': 2147480000,
            }]},
        ]
        cuerpo_rb = cuerpo_parto(D.MADRE_ROLLBACK_A, D.RANCHO_A, operacion_rb, crias_rb)
        antes_rb = conteos(self.cliente)['totales']
        rechazos = simultaneas([lambda: enviar(cuerpo_rb)] * 10)
        despues_rb = conteos(self.cliente, operation_id=operacion_rb, madre=D.MADRE_ROLLBACK_A)
        self.registrar(E.evaluar_rollback(
            rechazos, antes_rb, despues_rb['totales'],
            {k: despues_rb[k] for k in ('operaciones_con_id', 'partos_madre', 'crias_madre')},
            {'envios': '10 simultáneos', 'defecto_de_la_segunda_cria': 'responsable del faltante inexistente'},
        ))

    # --- API-055 auditoría del parto e inmutabilidad

    def eventos(self, recurso):
        return conteos(self.cliente, auditoria_recurso=recurso).get('auditoria', [])

    def auditoria_parto(self, primera, cuerpo, envios):
        parto_id = (primera or {}).get('parto_id')
        leido = conteos(self.cliente, auditoria_recurso=parto_id) if parto_id else {}
        eventos = leido.get('auditoria', [])
        self.registrar(E.evaluar_auditoria_parto(
            eventos, parto_id, D.OPERACION_A06, D.CUENTA_W, cuerpo['reason'],
            {
                'envios': f'{envios} simultáneos + {envios} simultáneos + 10 con otro contenido + 1',
                'operation_id': D.OPERACION_A06,
                'hora_enviada': f"{cuerpo['effective_date']} {cuerpo['effective_time']}",
            },
            hecho=leido.get('parto'), instante_esperado=INSTANTE_PARTO,
        ))
        if not eventos:
            return
        respuesta = self.cliente.pedir('POST', ruta('auditoria/inmutable'), D.CUENTA_W, {'evento': eventos[0]['id']})
        self.registrar(E.evaluar_auditoria_inmutable(respuesta, self.eventos(parto_id), {
            'origen': 'ruta de ensayo en el servidor', 'evento': 'BIRTH_CREATED del parto A-06',
            'intentos': ', '.join(E.INTENTOS_INMUTABLES),
        }))

    # --- A-24 versión

    def a24(self, escritores=8):
        url = ruta(f'animales/{D.ANIMAL_VERSION_A}')
        inicial = self.cliente.datos('GET', url)
        valores = [f'Edición simultánea {i} del ensayo' for i in range(escritores)]
        cuentas = [(D.CUENTA_A, D.CUENTA_W)[i % 2] for i in range(escritores)]
        respuestas = simultaneas([
            (lambda i=i: self.cliente.pedir('PATCH', url, cuentas[i], {
                'base_version': inicial['version'], 'observations': valores[i],
            })) for i in range(escritores)
        ])
        final = self.cliente.datos('GET', url)
        self.registrar(E.evaluar_version(respuestas, valores, inicial['version'], final, {
            'escritores_simultaneos': escritores, 'cuentas': sorted(set(cuentas)), 'campo': 'observations',
        }))
        ganan = E.indices_ganadores(respuestas)
        self.registrar(E.evaluar_auditoria_version(
            self.eventos(D.ANIMAL_VERSION_A), inicial['version'], inicial['observations'],
            valores[ganan[0]] if len(ganan) == 1 else None, cuentas[ganan[0]] if len(ganan) == 1 else None,
            'observations',
            {'escritores_simultaneos': escritores, 'cuentas': sorted(set(cuentas)), 'campo': 'observations'},
        ))

        obsoleta = self.cliente.pedir('PATCH', url, D.CUENTA_W, {'base_version': inicial['version'], 'color_code': 'NEGRO'})
        despues = self.cliente.datos('GET', url)
        vigente = self.cliente.pedir('PATCH', url, D.CUENTA_W, {'base_version': despues['version'], 'color_code': 'NEGRO'})
        self.registrar(E.evaluar_campo_independiente(obsoleta, final, despues, vigente, {
            'envios': 'secuencial tras la carrera', 'campo': 'color_code',
        }))

    # --- unicidad

    def unicidad(self):
        folio = 'ENS-UNICO-001'
        tareas = [
            (lambda i=i, madre=madre: self.cliente.pedir('POST', ruta('partos'), D.CUENTA_W, cuerpo_parto(
                madre, D.RANCHO_A, D.U(8100 + i),
                [{'client_ref': D.U(8200 + i), 'folio': folio, 'sex': 'FEMALE', 'birth_weight': '3.10'}],
            )))
            for i, madre in enumerate(D.MADRES_UNICIDAD_A)
        ]
        respuestas = simultaneas(tareas)
        filas = conteos(self.cliente, folio=folio)['folio_por_rancho']
        self.registrar(E.evaluar_unicidad(respuestas, filas.get(D.RANCHO_A, 0), concurrencia={
            'altas_simultaneas': len(tareas), 'madres_distintas': len(tareas), 'folio': folio,
            'restriccion': 'uniq_folio_normalizado_ranch',
        }))
        respuesta_b = self.cliente.pedir('POST', ruta('partos'), D.CUENTA_B, cuerpo_parto(
            D.MADRE_UNICIDAD_B, D.RANCHO_B, D.U(8300),
            [{'client_ref': D.U(8301), 'folio': folio, 'sex': 'MALE', 'birth_weight': '3.30'}],
        ))
        filas = conteos(self.cliente, folio=folio)['folio_por_rancho']
        self.registrar(E.evaluar_folio_otro_rancho(respuesta_b, filas.get(D.RANCHO_B, 0), {'envios': 1}))

    # --- API-021: parto y crías por la ruta real del producto

    def api021(self, envios=20):
        def enviar(cuerpo):
            return self.cliente.pedir('POST', RUTA_PARTOS, D.CUENTA_P, cuerpo)

        # (1) Reserva vigente por su ruta real y el mismo parto reenviado: 20 + 20 simultáneos.
        reserva = self.cliente.pedir(
            'POST', f'{RAIZ_PARTOS}/animals/{D.MADRE_PARTO_REINTENTOS}/birth-reservations/', D.CUENTA_P, {})
        if reserva['estado_http'] != 201:
            raise FalloPreparacion(f'No se obtuvo la reserva de la madre de API-021: {E.describir(reserva)}')
        crias = [dict(c) for c in D.CRIAS_PARTO_REINTENTOS]
        cuerpo = cuerpo_parto_producto(D.MADRE_PARTO_REINTENTOS, D.OPERACION_PARTO_REINTENTOS, crias,
                                       reservation_id=E.datos_de(reserva)['id'])
        antes = conteos(self.cliente)['totales']
        ronda1 = simultaneas([lambda: enviar(cuerpo)] * envios)
        ronda2 = simultaneas([lambda: enviar(cuerpo)] * envios)
        self.latencias['api021'] = [r['duracion_ms'] for r in ronda1 + ronda2]

        otro = {**cuerpo, 'crias': [{**cuerpo['crias'][0], 'peso_nacimiento_kg': 3.6}, cuerpo['crias'][1]]}
        antes_conflicto = conteos(self.cliente)['totales']
        conflictos = simultaneas([lambda: enviar(otro)] * 10)
        despues_conflicto = conteos(self.cliente)['totales']
        reenvio = enviar(cuerpo)

        primera = next((r for r in ronda1 if r['estado_http'] == 201), {'cuerpo': None})
        parto_id = (E.datos_de(primera) or {}).get('id')
        despues = conteos(self.cliente, operation_id=D.OPERACION_PARTO_REINTENTOS, madre=D.MADRE_PARTO_REINTENTOS,
                          reserva=E.datos_de(reserva)['id'], auditoria_recurso=parto_id)
        observados = {
            'partos_madre': despues['partos_madre'], 'crias_madre': despues['crias_madre'],
            'revisiones_madre': despues['revisiones_madre'], 'operaciones_con_id': despues['operaciones_con_id'],
            'reserva_estado': despues['reserva_estado'],
            'eventos_auditoria': len([e for e in despues.get('auditoria', []) if e['action'] == 'BIRTH_CREATED']),
            **{f'nuevas_{k}': despues['totales'][k] - antes[k] for k in antes},
        }
        esperados = {
            'partos_madre': 1, 'crias_madre': 2, 'revisiones_madre': 0, 'operaciones_con_id': 1,
            'reserva_estado': 'CONSUMED', 'eventos_auditoria': 1,
            'nuevas_animales': 2, 'nuevas_partos': 1, 'nuevas_crias': 2, 'nuevas_folios': 2,
            'nuevas_operaciones': 1, 'nuevas_mediciones': 2,
        }
        self.registrar(E.evaluar_parto_producto(
            [ronda1, ronda2], observados, esperados, D.OPERACION_PARTO_REINTENTOS, 2,
            {'envios': f'{envios} simultáneos + {envios} simultáneos', 'ruta': 'POST ' + RUTA_PARTOS,
             'cuenta': D.CUENTA_P, 'operation_id': D.OPERACION_PARTO_REINTENTOS, 'reserva': 'vigente, por su ruta real'},
        ))
        self.registrar(E.evaluar_parto_producto_otro_contenido(
            conflictos, antes_conflicto, despues_conflicto, primera, reenvio,
            {'envios': '10 simultáneos + 1 con el contenido original', 'cambio': 'peso de la primera cría 3.5 → 3.6'},
        ))

        # (2) La segunda cría falla cuando la primera ya está escrita: su padre interno no existe.
        operacion_rb = D.U(9201)
        cuerpo_rb = cuerpo_parto_producto(D.MADRE_PARTO_ROLLBACK, operacion_rb, [
            {'client_ref': D.U(9202), 'folio': 'ENS-PRB-001', 'sexo': 'FEMALE', 'peso_nacimiento_kg': 3.2},
            {'client_ref': D.U(9203), 'folio': 'ENS-PRB-002', 'sexo': 'MALE', 'peso_nacimiento_kg': 3.4,
             'padre': {'tipo': 'INTERNAL', 'animal_id': D.U(9299), 'certeza': 'DECLARED'}},
        ])
        antes_rb = conteos(self.cliente)['totales']
        rechazos = simultaneas([lambda: enviar(cuerpo_rb)] * 10)
        despues_rb = conteos(self.cliente, operation_id=operacion_rb, madre=D.MADRE_PARTO_ROLLBACK)
        self.registrar(E.evaluar_parto_producto_rollback(
            rechazos, antes_rb, despues_rb['totales'],
            {k: despues_rb[k] for k in ('operaciones_con_id', 'partos_madre', 'crias_madre', 'revisiones_madre')},
            {'envios': '10 simultáneos', 'defecto_de_la_segunda_cria': 'padre interno inexistente (se detecta al '
             'guardar su filiación, con la primera cría ya escrita)'},
        ))

        # (3) Ocho capturas distintas (otro operation_id) de la misma madre y fecha, a la vez.
        capturas = [
            (D.U(9300 + i), cuerpo_parto_producto(D.MADRE_PARTO_DUPLICADO, D.U(9300 + i), [
                {'client_ref': D.U(9320 + i), 'folio': f'ENS-PD-{i:03d}', 'sexo': 'FEMALE', 'peso_nacimiento_kg': 3.1},
            ]))
            for i in range(8)
        ]
        antes_dup = conteos(self.cliente)['totales']
        respuestas = simultaneas([(lambda c=c: enviar(c)) for _, c in capturas])
        despues_dup = conteos(self.cliente, madre=D.MADRE_PARTO_DUPLICADO)
        self.registrar(E.evaluar_parto_producto_duplicado(
            [(operacion, r) for (operacion, _), r in zip(capturas, respuestas)],
            {
                'partos_madre': despues_dup['partos_madre'], 'crias_madre': despues_dup['crias_madre'],
                'revisiones_madre': despues_dup['revisiones_madre'],
                **{f'nuevas_{k}': despues_dup['totales'][k] - antes_dup[k] for k in ('animales', 'operaciones')},
            },
            {'capturas_simultaneas': len(capturas), 'misma_madre_y_fecha': True, 'folios': 'distintos'},
        ))

    # --- API-005: registro y verificación por las rutas reales de auth/
    #
    # Cada comprobación usa sus propias cuentas, destinos y orígenes (documentación: 192.0.2.0/24,
    # 198.51.100.0/24, 203.0.113.0/24 y 2001:db8::/32) para que los límites por hora y por destino
    # de una no contaminen a otra. El orden es fijo.

    def verificar_configuracion_api005(self):
        efectiva = self.configuracion().get('api005')
        esperada = configuracion_api005_esperada()
        if efectiva != esperada:
            raise FalloPreparacion(
                f'La configuración efectiva de API-005 del servidor no es la del ensayo: {efectiva} != {esperada}'
            )
        self.api005_configuracion = efectiva

    def auth(self, ruta_auth, cuerpo, cuenta=None, origen=None):
        respuesta = self.cliente.pedir('POST', ruta_auth, cuenta, cuerpo, origen=origen)
        self.respuestas_auth.append(respuesta)
        return respuesta

    def rafaga(self, nombre, tareas):
        respuestas = simultaneas(tareas)
        self.rafagas_auth[nombre] = [E.encabezado(r, 'pid') for r in respuestas if E.encabezado(r, 'pid')]
        self.latencias[f'api005_{nombre}'] = [r['duracion_ms'] for r in respuestas]
        return respuestas

    def verif(self, **parametros):
        return self.cliente.datos('GET', ruta('verificacion', **parametros))

    def cuenta_vf(self, usuario):
        return self.verif(usuarios=usuario)['cuentas'][usuario]

    def ultimo_codigo(self, canal, destino):
        codigo = self.verif(canal=canal, destino=destino)['ultimo_codigo']
        if not codigo:
            raise FalloPreparacion(f'La entrega de ensayo no guardó código para el canal {canal}.')
        return codigo

    def pedir_codigo(self, usuario, canal, origen):
        info = D.CUENTAS_VERIFICACION[usuario]
        if canal == 'PHONE':
            return self.auth(RUTA_TELEFONO, {'telefono': info['telefono']}, usuario, origen)
        return self.auth(RUTA_CORREO, {'email': info['correo']}, usuario, origen)

    def desafio_preparado(self, usuario, canal, origen):
        respuesta = self.pedir_codigo(usuario, canal, origen)
        datos = E.datos_de(respuesta)
        if respuesta['estado_http'] != 202 or not datos:
            raise FalloPreparacion(f'Preparación: solicitud de código de {usuario}: {E.describir(respuesta)}')
        info = D.CUENTAS_VERIFICACION[usuario]
        destino = info['telefono'] if canal == 'PHONE' else info['correo']
        return datos['challenge_id'], self.ultimo_codigo(canal, destino)

    def api005_preparar(self):
        """Primer desafío del contacto en disputa: el segundo debe esperar el intervalo por destino."""
        self.verificar_configuracion_api005()
        self.reciclado_inicio = time.monotonic()
        self.reciclado_primero = self.desafio_preparado(D.VF_RECICLADO[0], 'PHONE', '203.0.113.90')

    def api005(self):
        self.registro_limite_origen()
        self.registro_limite_ipv6()
        self.registro_mismo_contacto()
        self.codigo_intervalo_cuenta()
        self.codigo_limite_destino()
        self.codigo_limite_origen()
        self.confirmacion_simultanea()
        self.tope_intentos()
        self.contacto_en_disputa()
        self.registrar(E.evaluar_auth_transversal(self.respuestas_auth, {
            'rutas': 'auth/register, auth/phone-verifications, auth/email-verifications, auth/verifications/{id}/confirm',
        }))
        self.registrar(E.evaluar_reparto_auth(self.rafagas_auth, self.modo, concurrencia={
            'rafagas': len(self.rafagas_auth), 'procesos_esperados': PROCESOS,
        }))

    def registro_limite_origen(self, total=12):
        limite = D.LIMITE_REGISTRO_HORA
        origen = '192.0.2.10'
        respuestas = self.rafaga('registro_origen', [
            (lambda n=n: self.auth(RUTA_REGISTRO, cuerpo_registro(
                f'Persona QA registro {n:02d}', D.telefono(100 + n), D.correo(f'reg-origen-{n:02d}'),
            ), origen=origen)) for n in range(total)
        ])
        filas = self.verif(email_prefijo='reg-origen-')['cuentas_con_prefijo']
        self.registrar(E.evaluar_registro_limite(
            respuestas, limite, filas, 'registro_limite_origen',
            'Registro: límite por origen exacto con altas simultáneas', ['RF-01', 'Regla 2.5', 'SRS §1.3.1'],
            {'altas_simultaneas': total, 'origen': origen, 'limite_por_hora': limite,
             'contactos': 'distintos por alta'},
        ))

    def registro_limite_ipv6(self, total=12):
        limite = D.LIMITE_REGISTRO_HORA
        red = '2001:db8:5:1::'
        respuestas = self.rafaga('registro_ipv6', [
            (lambda n=n: self.auth(RUTA_REGISTRO, cuerpo_registro(
                f'Persona QA red {n:02d}', D.telefono(200 + n), D.correo(f'reg-v6-{n:02d}'),
            ), origen=f'{red}{n + 1:x}')) for n in range(total)
        ])
        filas = self.verif(email_prefijo='reg-v6-')['cuentas_con_prefijo']
        otra_red = self.auth(RUTA_REGISTRO, cuerpo_registro(
            'Persona QA otra red', D.telefono(299), D.correo('reg-otra-red'),
        ), origen='2001:db8:5:2::1')
        resultado = E.evaluar_registro_limite(
            respuestas, limite, filas, 'registro_limite_ipv6',
            'Registro: límite por red IPv6 /64 con direcciones distintas de la misma red',
            ['RF-01', 'Regla 2.5', 'SRS §1.3.1'],
            {'altas_simultaneas': total, 'red': red + '/64', 'direcciones_distintas': total,
             'limite_por_hora': limite, 'despues': '1 alta desde otra /64'},
        )
        resultado.esperado += '; después, 1 alta desde otra red /64 recibe HTTP 201'
        resultado.observado += f'; otra /64 → {E.describir(otra_red)}'
        if otra_red['estado_http'] != 201:
            resultado.defectos.append(f'el alta desde otra red /64 recibió {E.describir(otra_red)} (se esperaba 201)')
            resultado.estado = E.FALLO
        self.registrar(resultado)

    def registro_mismo_contacto(self, total=8):
        telefono, email = D.telefono(300), D.correo('reg-mismo')
        origenes = [f'198.51.100.{11 + i}' for i in range(total)]
        respuestas = self.rafaga('registro_mismo_contacto', [
            (lambda i=i: self.auth(RUTA_REGISTRO, cuerpo_registro(
                f'Persona QA mismo contacto {i:02d}', telefono, email,
            ), origen=origenes[i])) for i in range(total)
        ])
        filas = self.verif(email_prefijo='reg-mismo@')['cuentas_con_prefijo']
        self.registrar(E.evaluar_registro_mismo_contacto(respuestas, telefono, email, filas, {
            'altas_simultaneas': total, 'origenes_distintos': total, 'mismo_telefono_y_correo': True,
        }))

    def codigo_intervalo_cuenta(self, total=8):
        usuario = D.VF_INTERVALO
        info = D.CUENTAS_VERIFICACION[usuario]
        origenes = [f'198.51.100.{21 + i}' for i in range(total)]
        respuestas = self.rafaga('codigo_intervalo', [
            (lambda i=i: self.pedir_codigo(usuario, 'PHONE', origenes[i])) for i in range(total)
        ])
        entregados = self.verif(canal='PHONE', destino=info['telefono'])['codigos_entregados']
        correo = self.pedir_codigo(usuario, 'EMAIL', '198.51.100.29')
        resultado = E.evaluar_solicitudes_limitadas(
            respuestas, 1, 'codigo_intervalo_cuenta',
            'Solicitud de código: intervalo de 60 s por cuenta y canal', ['Regla 2.5', 'SRS §1.3.1'],
            '1 código entregado; después el otro canal de la misma cuenta recibe HTTP 202',
            {'solicitudes_simultaneas': total, 'cuenta': usuario, 'canal': 'PHONE', 'origenes_distintos': total},
        )
        resultado.observado += f'; códigos entregados = {entregados}; correo después → {E.describir(correo)}'
        if entregados != 1:
            resultado.defectos.append(f'{entregados} códigos entregados (se esperaba 1)')
        if correo['estado_http'] != 202:
            resultado.defectos.append(f'el canal de correo recibió {E.describir(correo)} (se esperaba 202)')
        if resultado.defectos:
            resultado.estado = E.FALLO
        self.registrar(resultado)

    def codigo_limite_destino(self):
        cuentas = D.VF_DESTINO
        destino = D.CUENTAS_VERIFICACION[cuentas[0]]['telefono']
        origenes = [f'198.51.100.{31 + i}' for i in range(len(cuentas))]
        respuestas = self.rafaga('codigo_destino', [
            (lambda i=i: self.pedir_codigo(cuentas[i], 'PHONE', origenes[i])) for i in range(len(cuentas))
        ])
        entregados = self.verif(canal='PHONE', destino=destino)['codigos_entregados']
        resultado = E.evaluar_solicitudes_limitadas(
            respuestas, 1, 'codigo_limite_destino',
            'Solicitud de código: límite por destino entre cuentas y orígenes distintos',
            ['Regla 2.5', 'SRS §1.3.1'], '1 código entregado a ese destino',
            {'solicitudes_simultaneas': len(cuentas), 'cuentas_distintas': len(cuentas),
             'origenes_distintos': len(cuentas), 'mismo_telefono': True},
        )
        resultado.observado += f'; códigos entregados al destino = {entregados}'
        if entregados != 1:
            resultado.defectos.append(f'{entregados} códigos entregados al mismo destino (se esperaba 1)')
            resultado.estado = E.FALLO
        self.registrar(resultado)

    def codigo_limite_origen(self):
        cuentas = D.VF_ORIGEN
        origen = '203.0.113.50'
        respuestas = self.rafaga('codigo_origen', [
            (lambda u=u: self.pedir_codigo(u, 'PHONE', origen)) for u in cuentas
        ])
        entregados = sum(
            self.verif(canal='PHONE', destino=D.CUENTAS_VERIFICACION[u]['telefono'])['codigos_entregados']
            for u in cuentas
        )
        resultado = E.evaluar_solicitudes_limitadas(
            respuestas, LIMITE_DESAFIOS_ORIGEN, 'codigo_limite_origen',
            'Solicitud de código: límite de 5 por hora por origen con cuentas distintas',
            ['Regla 2.5', 'SRS §1.3.1'], f'{LIMITE_DESAFIOS_ORIGEN} códigos entregados',
            {'solicitudes_simultaneas': len(cuentas), 'cuentas_distintas': len(cuentas), 'origen': origen,
             'destinos_distintos': len(cuentas)},
        )
        resultado.observado += f'; códigos entregados = {entregados}'
        if entregados != LIMITE_DESAFIOS_ORIGEN:
            resultado.defectos.append(f'{entregados} códigos entregados (se esperaban {LIMITE_DESAFIOS_ORIGEN})')
            resultado.estado = E.FALLO
        self.registrar(resultado)

    def confirmacion_simultanea(self, total=10):
        usuario = D.VF_CONFIRMA
        desafio, codigo = self.desafio_preparado(usuario, 'PHONE', '203.0.113.60')
        antes = self.cuenta_vf(usuario)
        respuestas = self.rafaga('confirmacion', [
            (lambda: self.auth(ruta_confirmar(desafio), {'code': codigo}, usuario, '203.0.113.61'))
        ] * total)
        despues = self.cuenta_vf(usuario)
        self.registrar(E.evaluar_confirmacion_simultanea(respuestas, antes, despues, 'phone_verified', 'PHONE_VERIFIED', {
            'confirmaciones_simultaneas': total, 'cuenta': usuario, 'canal': 'PHONE', 'codigo': 'correcto',
        }))

    def tope_intentos(self, total=12):
        usuario = D.VF_INTENTOS
        desafio, codigo = self.desafio_preparado(usuario, 'EMAIL', '203.0.113.80')
        incorrecto = f'{(int(codigo) + 1) % 10 ** 6:06d}'
        incorrectas = self.rafaga('intentos', [
            (lambda: self.auth(ruta_confirmar(desafio), {'code': incorrecto}, usuario, '203.0.113.81'))
        ] * total)
        correcta = self.auth(ruta_confirmar(desafio), {'code': codigo}, usuario, '203.0.113.81')
        estado = self.verif(desafio=desafio)['desafio']
        self.registrar(E.evaluar_tope_intentos(
            incorrectas, correcta, estado, self.cuenta_vf(usuario), 'email_verified', 5,
            {'confirmaciones_incorrectas_simultaneas': total, 'cuenta': usuario, 'canal': 'EMAIL',
             'despues': '1 confirmación con el código correcto'},
        ))

    def contacto_en_disputa(self, por_cuenta=4):
        primera, segunda = D.VF_RECICLADO
        # El intervalo por destino (60 s) impide un segundo desafío antes: se espera lo que falte.
        espera = INTERVALO_DESTINO_S + 1.5 - (time.monotonic() - self.reciclado_inicio)
        if espera > 0:
            print(f'  (esperando {espera:.0f} s el intervalo por destino del contacto en disputa)', flush=True)
            time.sleep(espera)
        desafio_1, codigo_1 = self.reciclado_primero
        desafio_2, codigo_2 = self.desafio_preparado(segunda, 'PHONE', '203.0.113.91')
        tareas, etiquetas = [], []
        for _ in range(por_cuenta):
            for usuario, desafio, codigo in ((primera, desafio_1, codigo_1), (segunda, desafio_2, codigo_2)):
                tareas.append(lambda u=usuario, d=desafio, c=codigo: self.auth(ruta_confirmar(d), {'code': c}, u, '203.0.113.92'))
                etiquetas.append(usuario)
        respuestas = self.rafaga('contacto_en_disputa', tareas)
        por_cuenta_resp = {primera: [], segunda: []}
        for usuario, respuesta in zip(etiquetas, respuestas):
            por_cuenta_resp[usuario].append(respuesta)
        finales = self.verif(usuarios=f'{primera},{segunda}')['cuentas']
        self.registrar(E.evaluar_contacto_en_disputa(
            por_cuenta_resp, finales, 'phone_verified', 'PHONE_VERIFIED', 'PHONE_VERIFICATION_WITHHELD', {
                'confirmaciones_simultaneas': len(tareas), 'cuentas': [primera, segunda],
                'por_cuenta': por_cuenta, 'mismo_telefono': True, 'codigo': 'correcto (cada una el suyo)',
            },
        ))

    # --- pendientes

    # --- API-013: afiliación por las rutas reales (autenticación de ensayo)

    def operacion_api013(self):
        return D.U(next(self.operaciones_api013))

    def afiliaciones_en_base(self, rancho):
        return conteos(self.cliente, afiliaciones_rancho=rancho)['afiliaciones']

    def api013(self):
        self.api013_aprobaciones()
        self.api013_salida()

    def api013_aprobaciones(self):
        """(a) Cada rancho pide alta a las dos asociaciones y ambas aprueban a la vez."""
        tareas, ranchos_de_tarea = [], []
        for rancho in D.RANCHOS_APROBACION:
            for asociacion, admin in ((D.ASOCIACION_1, D.ADMIN_1), (D.ASOCIACION_2, D.ADMIN_2)):
                respuesta = self.cliente.pedir('POST', f'/api/v1/ranches/{rancho}/affiliations/', D.CUENTA_C, {
                    'operation_id': self.operacion_api013(), 'association_id': asociacion,
                    'shared_sections': ['IDENTIFICATION', 'INVENTORY', 'BIRTHS'],
                    'terms_version': D.TERMINOS_AFILIACION, 'terms_accepted': True,
                })
                solicitud = E.datos_de(respuesta)
                if respuesta['estado_http'] != 201 or not solicitud:
                    raise FalloPreparacion(f'Preparación: alta de {rancho} en {asociacion}: {E.describir(respuesta)}')
                url = f"/api/v1/associations/{asociacion}/affiliation-requests/{solicitud['id']}/resolve/"
                cuerpo = {'operation_id': self.operacion_api013(), 'base_version': solicitud['version'],
                          'decision': 'APPROVE', 'motivo': 'Aprobación simultánea del ensayo de concurrencia'}
                tareas.append(lambda url=url, admin=admin, cuerpo=cuerpo: self.cliente.pedir('POST', url, admin, cuerpo))
                ranchos_de_tarea.append(rancho)
        respuestas = simultaneas(tareas)
        self.latencias['api013_aprobaciones'] = [r['duracion_ms'] for r in respuestas]
        por_rancho = [{
            'rancho': rancho,
            'respuestas': [r for r, de in zip(respuestas, ranchos_de_tarea) if de == rancho],
            'afiliaciones': self.afiliaciones_en_base(rancho),
        } for rancho in D.RANCHOS_APROBACION]
        self.registrar(E.evaluar_aprobaciones_simultaneas(por_rancho, concurrencia={
            'aprobaciones_simultaneas': len(tareas), 'ranchos': len(D.RANCHOS_APROBACION),
            'asociaciones': 2, 'procesos_que_atendieron': sorted(E.procesos_de(respuestas)),
        }))

    def api013_salida(self):
        """(b) Comandos de vencimiento en procesos propios mientras la API confirma bajas.

        Las confirmaciones recorren las bajas vencidas en orden inverso al del comando, en
        pasadas sucesivas mientras los comandos sigan corriendo, y la primera pasada incluye la
        baja vigente.
        """
        comando = [sys.executable, 'manage.py', 'vencer_bajas_afiliacion']
        procesos = [
            subprocess.Popen(comando, cwd=RAIZ, env=self.env, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                             text=True, encoding='utf-8', errors='replace')
            for _ in range(D.COMANDOS_SIMULTANEOS)
        ]
        # Cada comando avisa cuando ya consultó las bajas vencidas y empieza a terminarlas; las
        # confirmaciones salen en ese momento para competir con él y no con su arranque.
        inicios = [proceso.stdout.readline().strip() for proceso in procesos]

        def confirmar(solicitud):
            url = f'/api/v1/associations/{D.ASOCIACION_1}/affiliation-requests/{solicitud}/confirm-withdrawal/'
            return self.cliente.pedir('POST', url, D.ADMIN_1, {
                'operation_id': self.operacion_api013(), 'base_version': 1,
                'motivo': 'Confirmación de baja del ensayo de concurrencia',
            })

        respuestas_vencidas, respuesta_vigente, pasadas = [], None, 0
        while True:
            tareas = [lambda s=s: confirmar(s) for s in reversed(D.SOLICITUDES_BAJA_VENCIDAS)]
            mitad = len(tareas) // 2
            if respuesta_vigente is None:
                tareas.insert(mitad, lambda: confirmar(D.SOLICITUD_BAJA_VIGENTE))
            resultados = en_paralelo(tareas, hilos=8)
            if respuesta_vigente is None:
                respuesta_vigente = resultados.pop(mitad)
            respuestas_vencidas.extend(resultados)
            pasadas += 1
            if all(p.poll() is not None for p in procesos) or pasadas >= 30:
                break
        comandos = []
        for proceso in procesos:
            salida, _ = proceso.communicate(timeout=180)
            encontrado = re.search(r'terminadas por esta ejecución: ([0-9]+)', salida or '')
            comandos.append({'codigo': proceso.returncode, 'terminadas': int(encontrado.group(1)) if encontrado else None,
                             'salida': [inicios[len(comandos)], *(salida or '').strip().splitlines()[-2:]]})
        vencidas = [fila for rancho in D.RANCHOS_VENCIDOS for fila in self.afiliaciones_en_base(rancho)]
        vigente = (self.afiliaciones_en_base(D.RANCHO_BAJA_VIGENTE) or [{}])[0]
        self.latencias['api013_confirmaciones'] = [r['duracion_ms'] for r in respuestas_vencidas]
        self.registrar(E.evaluar_salida_simultanea(vencidas, vigente, respuestas_vencidas, respuesta_vigente, comandos,
                                                   concurrencia={
            'bajas_vencidas': len(D.RANCHOS_VENCIDOS), 'comandos_simultaneos': len(procesos),
            'pasadas_de_confirmacion': pasadas, 'confirmaciones_enviadas': len(respuestas_vencidas) + 1,
            'terminadas_por_comando': [c['terminadas'] for c in comandos],
        }))

    def pendientes(self):
        for args in PENDIENTES:
            self.registrar(E.pendiente(*args))


PENDIENTES = [
    ('api013_sesion_producto', 'API-013 con la sesión real del producto',
     ['RF-02', 'RF-03', 'API-006'],
     'Sin inicio de sesión (API-006): el ensayo autentica las rutas reales de afiliación con las cuentas de '
     'ensayo (X-Ensayo-Cuenta). La autorización ya es la política de API-009, con los permisos concedidos en '
     'los vínculos de la base sintética.'),
    ('api013_tecnico_asignado', 'Revisión de afiliaciones por técnico asignado', ['RF-03', 'API-014'],
     'Las asignaciones de técnicos a ranchos son de API-014; hoy el técnico recibe 403 en estas rutas.'),
    ('api013_ranchos_por_ruta', 'Crear ranchos por POST ranches/ antes de afiliarlos', ['RF-02', 'API-011'],
     'El ensayo de afiliación aún no usa las rutas de API-011: los ranchos y sus bajas vencidas se preparan por ORM.'),
    ('a03_completo', 'A-03 completo: elevación propia y consulta de B rechazadas por la API', ['A-03', 'RF-04', 'RNF-02'],
     'No existen endpoints de negocio con la autenticación del producto (ADR-004) ni permisos por ámbito/RBAC '
     '(Vinculo existe solo como modelo). El ensayo solo comprueba que identidad y rancho no se mezclan por petición.'),
    ('a06_offline', 'A-06 offline por POST /api/v1/sync/operations/ con autorización de ensayo', ['A-06', 'ADR-005'],
     'No existe el endpoint sync/operations ni la autorización offline de ADR-005 (API-028, sin integrar). El parto en '
     'línea sí se ensaya por su ruta real (comprobaciones api021_*).'),
    ('a06_acuse_rechazo', 'Acuse durable de rechazos y conflictos de negocio', ['ADR-005', 'RNF-07'],
     'El parto rechazado revierte también su Operacion, en el servicio y en la ruta del producto (API-021): un '
     'rechazo no deja acuse consultable ni consume la identidad, como pide ADR-005 («resultados de negocio '
     'conocidos, incluyendo rechazo»). Corresponde al canal de entrega sync/operations/ (API-028/API-029).'),
    ('a06_permisos_repeticion', 'Revisión de cuenta, sesión y permisos antes de repetir un acuse', ['ADR-005'],
     'La ruta del producto sí revisa cuenta y permiso vigentes antes de repetir (API-021, probado en '
     'apps/reproduction/test_parto_atomico.py con sesiones reales). El ensayo entra con su autenticación sintética, '
     'sin sesión ni vínculo que retirar a media corrida, así que no lo ejercita bajo el servidor.'),
    ('a24_combinacion', 'A-24: combinación de campos independientes o conservación de la propuesta en cliente', ['A-24', 'RF-14'],
     'update_versioned no combina cambios (ADR-005 decide no combinar en la primera implementación); la '
     'conservación de la propuesta rechazada corresponde a móvil/web y no existe aún.'),
    ('reinicio_controlado', 'Reinicio controlado de Gunicorn con peticiones en curso y reintento', ['SRS §1.3.1', 'OPS-002'],
     'No implementado en este ensayo; requiere el artefacto de despliegue de OPS-002.'),
    ('contenedor_despliegue', 'Configuración efectiva dentro del contenedor/Compose de despliegue', ['SRS §1.3.1', 'OPS-002'],
     'El Dockerfile arranca Gunicorn con --workers 2 y la clase sync por omisión (sin --worker-class gthread ni '
     '--threads 2) y compose.yaml lo sustituye por runserver; ajustar el arranque del contenedor es tarea de OPS-002.'),
    ('capacidad', 'RSS/memoria, CPU y latencias bajo carga reproducible', ['RNF-05', 'RNF-06', 'OPS-010'],
     'Fuera del alcance de este ensayo funcional; las latencias registradas son solo informativas.'),
    ('api005_sesion_producto', 'Verificación de contactos con la sesión real del producto', ['RF-01', 'API-006', 'ADR-004'],
     'El inicio de sesión (API-006) no existe: el ensayo autentica las rutas reales de verificación con la cuenta '
     'sintética de ensayo (X-Ensayo-Cuenta, solo con config.settings_ensayo). No se ensaya CSRF, cookies ni 401 '
     'del autenticador definitivo.'),
    ('api005_proveedor_real', 'Entrega de códigos por un proveedor real de SMS o correo', ['RF-01', 'Regla 2.5'],
     'No hay proveedor. La entrega de ensayo guarda el código en la base de ensayo dentro de la transacción; '
     'no se ensayan latencia, fallos ni reintentos de un proveedor con los bloqueos tomados.'),
    ('a01_completo', 'A-01 completo: registro, verificación e invitación a un rancho', ['A-01', 'RF-01', 'RF-04'],
     'No existen inicio de sesión ni invitaciones; el ensayo cubre solo registro y verificación.'),
    ('api005_ventanas_tiempo', 'Límites por hora y día agotados con el paso real del tiempo', ['Regla 2.5'],
     'Los 5 envíos por hora por cuenta y los 5/10 por destino requieren esperar el intervalo de 60 s entre '
     'envíos; el ensayo solo agota de golpe los límites que no dependen del intervalo (registro por origen y '
     '5 desafíos por origen). Las fronteras de las ventanas, la vigencia de 10 minutos y los valores exactos de '
     'Retry-After se prueban en accounts/tests.py con reloj controlado.'),
    ('api005_proxies_reales', 'Origen detrás de los proxies reales del despliegue', ['Regla 2.5', 'OPS-002'],
     'El ensayo fija TRUSTED_PROXY_COUNT=1 y escribe X-Forwarded-For desde el conductor; la topología real de '
     'proxies del despliegue aún no existe.'),
    ('api055_lectura', 'Consulta de auditoría por R/audit-events/ y A/history/ con ámbito y permiso por campo',
     ['RNF-08', 'RF-19', 'API-055'],
     'Las rutas exigen sesión (API-006) y permisos por ámbito y por campo (API-009), que no existen; no se '
     'implementaron. El ensayo lee la auditoría por su ruta propia /api/ensayo/conteos/.'),
    ('api055_servicios_dominio', 'Rastro de concesión/revocación de permisos, resoluciones y anulaciones por HTTP',
     ['A-13', 'A-14', 'A-26', 'RF-19'],
     'No existen los servicios ni las rutas de permisos, solicitudes/resoluciones ni anulación (otros issues). '
     'El rastro de cada acto se prueba en core/test_audit.py contra PostgreSQL con los modelos reales.'),
    ('api055_truncate', 'TRUNCATE de la tabla de auditoría con la cuenta de la aplicación', ['RNF-08', 'OPS'],
     'No hay disparador de TRUNCATE (lo usan TransactionTestCase y manage.py flush). Que la cuenta de base de '
     'datos del despliegue no sea dueña de la tabla ni tenga TRUNCATE es tarea de OPS.'),
]


# ------------------------------------------------------------------------- evidencia


def git(*argumentos):
    try:
        resultado = subprocess.run(['git', *argumentos], cwd=RAIZ, capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return None
    return resultado.stdout.strip() if resultado.returncode == 0 else None


def version_local(paquete):
    from importlib import metadata

    try:
        return metadata.version(paquete)
    except metadata.PackageNotFoundError:
        return None


def percentiles(valores):
    if not valores:
        return None
    ordenados = sorted(valores)
    p95 = ordenados[min(len(ordenados) - 1, int(round(0.95 * (len(ordenados) - 1))))]
    return {'n': len(valores), 'p50_ms': statistics.median(ordenados), 'p95_ms': p95, 'max_ms': ordenados[-1]}


def lineas_log_gunicorn(ruta_log):
    try:
        texto = Path(ruta_log).read_text(encoding='utf-8', errors='replace')
    except OSError:
        return []
    claves = ('Starting gunicorn', 'Listening at', 'Using worker', 'Booting worker')
    return [linea.strip() for linea in texto.splitlines() if any(c in linea for c in claves)][:20]


def armar_evidencia(modo, conf, comando, ensayo, inicio, fin, ruta_log, codigo, error=None):
    estado_git = git('status', '--porcelain')
    configs = list(ensayo.configuraciones.values()) if ensayo else []
    primera = configs[0] if configs else {}
    reparto = E.reparto(ensayo.respuestas_reparto) if ensayo else {}
    servidores = [c.get('servidor', {}) for c in configs]
    return {
        'ensayo': 'OviAPI API-004 — ensayo de concurrencia (incluye API-005, API-055, API-013 y API-021)',
        'modo': modo,
        'acredita_gthread': modo == E.MODO_GTHREAD,
        'advertencia_modo': None if modo == E.MODO_GTHREAD else (
            'MODO HILOS: un solo proceso WSGI multihilo (wsgiref). NO acredita Gunicorn gthread ni '
            'varios procesos; las comprobaciones entre procesos quedan «no ejecutadas en este modo».'
        ),
        'inicio': inicio.isoformat(timespec='seconds'),
        'fin': fin.isoformat(timespec='seconds'),
        'zona_horaria': 'America/Mexico_City',
        'codigo_salida': codigo,
        'error': error,
        'repositorio': {
            'commit': git('rev-parse', 'HEAD'),
            'rama': git('rev-parse', '--abbrev-ref', 'HEAD'),
            'cambios_sin_commit': None if estado_git is None else bool(estado_git),
            'archivos_con_cambios': None if estado_git is None else len(estado_git.splitlines()),
        },
        'sistema_conductor': {
            'sistema': platform.platform(),
            'python': platform.python_version(),
            'versiones': {p: version_local(p) for p in ('Django', 'djangorestframework', 'gunicorn', 'psycopg')},
        },
        'servidor': {
            'comando_efectivo': comando_legible(comando) if comando else None,
            'DJANGO_SETTINGS_MODULE': 'config.settings_ensayo',
            'perfil_configurado': (f'{PROCESOS} procesos × {HILOS} hilos (gthread)' if modo == E.MODO_GTHREAD
                                   else '1 proceso × un hilo por conexión (wsgiref ThreadingMixIn)'),
            'perfil_reportado_por_procesos': servidores,
            'perfil_observado': {
                'procesos_distintos': len(reparto),
                'hilos_distintos_por_proceso': {str(k): v for k, v in reparto.items()},
            },
            'registro_gunicorn': lineas_log_gunicorn(ruta_log) if modo == E.MODO_GTHREAD and ruta_log else [],
            'sistema': primera.get('sistema'),
            'python': primera.get('python'),
            'versiones': primera.get('versiones'),
            'wsgi': primera.get('wsgi'),
        },
        'base_datos': {
            'nombre': conf['base_ensayo'] if conf else None,
            'motor': (primera.get('base_datos') or {}).get('motor'),
            'postgresql': (primera.get('base_datos') or {}).get('postgresql'),
            'max_connections': (primera.get('base_datos') or {}).get('max_connections'),
            'CONN_MAX_AGE': (primera.get('base_datos') or {}).get('conn_max_age'),
            'CONN_HEALTH_CHECKS': (primera.get('base_datos') or {}).get('conn_health_checks'),
            'creada_y_borrada_por_el_conductor': True,
        },
        'base_sintetica': D.DESCRIPCION,
        'api005': {
            'configuracion_efectiva': ensayo.api005_configuracion if ensayo else None,
            'lectura_env': ('Ningún proceso del ensayo lee .env (PYTHON_DOTENV_DISABLED=1); el conductor solo toma '
                            'DB_* del entorno o, si faltan, del .env local'),
            'conexion_desde': conf.get('origen_conexion') if conf else None,
        },
        'latencias_informativas': {k: percentiles(v) for k, v in (ensayo.latencias.items() if ensayo else [])},
        'resultados': [r.como_dict() for r in (ensayo.resultados if ensayo else [])],
        'defectos': [
            {'comprobacion': r.clave, 'defecto': d}
            for r in (ensayo.resultados if ensayo else []) for d in r.defectos
        ],
        'pendientes': [
            {'clave': r.clave, 'nombre': r.nombre, 'casos': r.casos, 'motivo': r.observado}
            for r in (ensayo.resultados if ensayo else []) if r.estado == E.PENDIENTE
        ],
    }


def markdown(ev):
    lineas = [f"# Ensayo de concurrencia OviAPI — modo `{ev['modo']}`", '']
    if ev['advertencia_modo']:
        lineas += [f"> **{ev['advertencia_modo']}**", '']
    repo, srv, bd = ev['repositorio'], ev['servidor'], ev['base_datos']
    lineas += [
        f"- Fecha: {ev['inicio']} a {ev['fin']} ({ev['zona_horaria']})",
        f"- Código de salida: **{ev['codigo_salida']}**" + (f" — {ev['error']}" if ev['error'] else ''),
        f"- Commit: `{repo['commit']}` (rama `{repo['rama']}`); cambios sin commit: {repo['cambios_sin_commit']}"
        + (f" ({repo['archivos_con_cambios']} archivos)" if repo['cambios_sin_commit'] else ''),
        f"- Sistema del conductor: {ev['sistema_conductor']['sistema']}, Python {ev['sistema_conductor']['python']}",
        f"- Sistema del servidor: {srv['sistema']}, Python {srv['python']}; versiones {srv['versiones']}",
        f"- Comando efectivo: `{srv['comando_efectivo']}` con `DJANGO_SETTINGS_MODULE={srv['DJANGO_SETTINGS_MODULE']}`",
        f"- Perfil configurado: {srv['perfil_configurado']}",
        f"- Perfil reportado por cada proceso: {srv['perfil_reportado_por_procesos']}",
        f"- Perfil observado: {srv['perfil_observado']['procesos_distintos']} proceso(s); hilos por proceso "
        f"{srv['perfil_observado']['hilos_distintos_por_proceso']}",
        f"- WSGI: {srv['wsgi']}",
        f"- Base: `{bd['nombre']}` ({bd['motor']}, PostgreSQL {bd['postgresql']}, max_connections "
        f"{bd['max_connections']}); CONN_MAX_AGE = {bd['CONN_MAX_AGE']}; CONN_HEALTH_CHECKS = {bd['CONN_HEALTH_CHECKS']}; "
        'creada y borrada por el conductor',
        f"- Base sintética: {ev['base_sintetica']}",
        f"- API-005, configuración efectiva del servidor: {ev['api005']['configuracion_efectiva']}",
        f"- Entorno del ensayo: {ev['api005']['lectura_env']}; conexión tomada de: {ev['api005']['conexion_desde']}",
        '',
    ]
    if srv['registro_gunicorn']:
        lineas += ['Registro de arranque de Gunicorn:', '', '```', *srv['registro_gunicorn'], '```', '']
    lineas += ['## Resultados', '', '| Estado | Comprobación | Casos | Concurrencia | Esperado | Observado |', '|---|---|---|---|---|---|']
    for r in ev['resultados']:
        if r['estado'] == E.PENDIENTE:
            continue
        estado = r['estado'] + (' (defecto detectado)' if r['canario'] and r['estado'] == E.PASO else '')
        conc = '; '.join(f'{k}={v}' for k, v in r['concurrencia'].items())
        lineas.append('| ' + ' | '.join(
            str(x).replace('|', '\\|').replace('\n', ' ')
            for x in (estado, r['nombre'], ', '.join(r['casos']), conc, r['esperado'], r['observado'])
        ) + ' |')
    lineas += ['', '## Defectos encontrados', '']
    lineas += [f"- `{d['comprobacion']}`: {d['defecto']}" for d in ev['defectos']] or ['- Ninguno.']
    lineas += ['', '## Pendientes (no ejecutables hoy; no cuentan como aprobados)', '']
    lineas += [f"- **{p['nombre']}** ({', '.join(p['casos'])}): {p['motivo']}" for p in ev['pendientes']] or ['- Ninguno.']
    lineas += ['', '## Latencias informativas (no acreditan RNF de capacidad)', '']
    lineas += [f'- {k}: {v}' for k, v in ev['latencias_informativas'].items()] or ['- Sin datos.']
    lineas += ['', 'Sin secretos: la clave de Django del servidor es desechable y no se registra; no se registran '
               'credenciales de PostgreSQL.', '']
    return '\n'.join(lineas)


def escribir_evidencia(carpeta, ev, sello):
    carpeta.mkdir(parents=True, exist_ok=True)
    base = carpeta / f"ensayo_concurrencia_{ev['modo']}_{sello}"
    base.with_suffix('.json').write_text(json.dumps(ev, ensure_ascii=False, indent=2, default=str), encoding='utf-8')
    base.with_suffix('.md').write_text(markdown(ev), encoding='utf-8')
    return base.with_suffix('.md'), base.with_suffix('.json')


# ------------------------------------------------------------------------- principal


def ejecutar(args):
    modo = args.servidor
    inicio = datetime.now(ZONA)
    sello = inicio.strftime('%Y%m%d-%H%M%S')
    carpeta = Path(args.evidencia).resolve() if args.evidencia else RAIZ / 'build' / 'evidencia'

    verificar_modo(modo)
    conf = leer_conexion()
    print(f'Ensayo de concurrencia OviAPI — modo {modo}', flush=True)
    if modo == E.MODO_HILOS:
        print('AVISO: modo hilos = un solo proceso WSGI multihilo. NO acredita Gunicorn gthread ni varios procesos.', flush=True)
    print(f"Base de ensayo: {conf['base_ensayo']} (se crea y se borra al terminar)", flush=True)

    proceso = comando = ensayo = ruta_log = None
    codigo, error = SALIDA_FALLO, None
    base_creada = False
    try:
        recrear_base(conf)
        base_creada = True
        env = entorno_hijo(conf)
        print('Migrando y cargando la base sintética…', flush=True)
        manage(env, 'migrate', '--noinput')
        manage(env, 'cargar_ensayo', '--confirmar')

        puerto = puerto_libre()
        comando = comando_servidor(modo, puerto)
        carpeta.mkdir(parents=True, exist_ok=True)
        ruta_log = carpeta / f'servidor_{modo}_{sello}.log'
        with open(ruta_log, 'w', encoding='utf-8') as log:
            proceso = subprocess.Popen(comando, cwd=RAIZ, env=env, stdout=log, stderr=subprocess.STDOUT)
        print(f'Servidor: {comando_legible(comando)}', flush=True)
        cliente = Cliente(puerto)
        esperar_servidor(cliente, proceso, ruta_log)

        ensayo = Ensayo(modo, cliente)
        ensayo.env = env
        privilegios = ensayo.configuracion()['base_datos'].get('auditoria_privilegios')
        ensayo.api005_preparar()
        print('Comprobaciones:', flush=True)
        ensayo.registrar(E.informar_privilegios_auditoria(privilegios, {'cuenta': 'la del ensayo (DB_USER)'}))
        concurrencia = ensayo.identidad()
        ensayo.canario_identidad()
        ensayo.a06()
        ensayo.a24()
        ensayo.unicidad()
        print('Comprobaciones de API-021 (ruta real de partos):', flush=True)
        ensayo.api021()
        ensayo.canario_candado()
        ensayo.reparto(concurrencia)
        print('Comprobaciones de API-005 (rutas reales de auth/):', flush=True)
        ensayo.api005()
        print('Comprobaciones de API-013 (rutas reales de afiliación y comando de vencimiento):', flush=True)
        ensayo.api013()
        for _ in range(4):  # Intenta registrar la configuración de cada proceso.
            ensayo.configuracion()
        ensayo.pendientes()
        codigo = E.codigo_salida(ensayo.resultados)
    except EntornoNoDisponible as exc:
        codigo, error = SALIDA_ENTORNO, str(exc)
    except FalloPreparacion as exc:
        codigo, error = SALIDA_FALLO, str(exc)
    except Exception as exc:  # Error inesperado del propio ensayo: se registra y falla.
        codigo, error = SALIDA_FALLO, f'{type(exc).__name__}: {exc}'
        traceback.print_exc()
    finally:
        detener(proceso)
        if base_creada:
            try:
                borrar_base(conf)
            except Exception as exc:
                print(f"ADVERTENCIA: no se pudo borrar {conf['base_ensayo']}: {type(exc).__name__}", file=sys.stderr)

    fin = datetime.now(ZONA)
    if error:
        print(f'ERROR: {error}', file=sys.stderr, flush=True)
    if ensayo is not None or base_creada:
        evidencia = armar_evidencia(modo, conf, comando, ensayo, inicio, fin, ruta_log, codigo, error)
        md, js = escribir_evidencia(carpeta, evidencia, sello)
        print(f'Evidencia: {md}\n           {js}', flush=True)
    resumen = {}
    for r in (ensayo.resultados if ensayo else []):
        resumen[r.estado] = resumen.get(r.estado, 0) + 1
    print(f'Resumen: {resumen or "sin comprobaciones"}; código de salida {codigo}', flush=True)
    if modo == E.MODO_HILOS:
        print('Recordatorio: este resultado NO acredita Gunicorn gthread ni varios procesos.', flush=True)
    return codigo


def main(argv=None):
    args = leer_argumentos(sys.argv[1:] if argv is None else argv)
    try:
        return ejecutar(args)
    except EntornoNoDisponible as exc:
        print(f'ERROR (entorno): {exc}', file=sys.stderr)
        return SALIDA_ENTORNO
    except KeyboardInterrupt:
        print('Interrumpido.', file=sys.stderr)
        return SALIDA_FALLO


if __name__ == '__main__':
    sys.exit(main())
