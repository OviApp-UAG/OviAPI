#!/usr/bin/env python
"""Ensayo de concurrencia de OviAPI (API-004, SRS §1.3.1).

Uso:
    python tools/ensayo_concurrencia.py --servidor gthread|hilos [--evidencia CARPETA] [--ayuda]

Crea una base propia ``<DB_NAME>_ensayo`` (y la borra al terminar), migra, carga la base
sintética A/B, arranca el servidor, ejecuta peticiones solapadas contra rutas de ensayo que
ejercitan controles reales de ``core`` y escribe evidencia en Markdown y JSON.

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


def leer_conexion():
    try:
        from dotenv import load_dotenv
    except ImportError:
        load_dotenv = None
    if load_dotenv is not None:
        load_dotenv(RAIZ / '.env')  # No sobrescribe variables ya definidas.
    nombre = os.environ.get('DB_NAME', 'oviapp')
    base = f'{nombre}_ensayo'
    if not base.endswith('_ensayo') or not re.fullmatch(r'[A-Za-z0-9_]{1,63}', base):
        raise EntornoNoDisponible('El nombre de la base de ensayo no es válido (letras, números y guion bajo).')
    return {
        'host': os.environ.get('DB_HOST', '127.0.0.1'),
        'port': os.environ.get('DB_PORT', '5432'),
        'user': os.environ.get('DB_USER', 'oviapp'),
        'password': os.environ.get('DB_PASSWORD', ''),
        'base_ensayo': base,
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


def entorno_hijo(conf):
    env = dict(os.environ)
    env.update({
        'DB_NAME': conf['base_ensayo'],
        'OVIAPI_ENSAYO': '1',
        'DJANGO_SETTINGS_MODULE': 'config.settings_ensayo',
        # Clave desechable propia del ensayo: nunca la del entorno de desarrollo o producción.
        'DJANGO_SECRET_KEY': 'ensayo-' + secrets.token_urlsafe(48),
        'DJANGO_DEBUG': 'false',
        'PYTHONUNBUFFERED': '1',
        'PYTHONIOENCODING': 'utf-8',
    })
    return env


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

    def pedir(self, metodo, ruta, cuenta=None, cuerpo=None, timeout=90):
        conexion = http.client.HTTPConnection('127.0.0.1', self.puerto, timeout=timeout)
        encabezados = {'Accept': 'application/json'}
        if cuenta:
            encabezados['X-Ensayo-Cuenta'] = cuenta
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
                'cuerpo': cuerpo_respuesta,
                'error': None,
                'duracion_ms': round((time.monotonic() - inicio) * 1000, 1),
            }
        except (OSError, http.client.HTTPException) as exc:
            return {
                'estado_http': None, 'x_request_id': None, 'cuerpo': None,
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


def cuerpo_parto(madre, rancho, operacion, crias, dispositivo=D.DISPOSITIVO_A06):
    return {
        'operation_id': operacion,
        'device_id': dispositivo,
        'mother_id': madre,
        'ranch_id': rancho,
        'effective_date': '2026-11-10',
        'effective_time': '2026-11-10T18:00:00Z',
        'registration_kind': 'HISTORICAL',
        'pregnancy_id': None,
        'evidence_pending': True,
        'reason': 'Gestación previa no documentada en el ensayo',
        'offspring': [
            {'breed_code': 'PELIBUEY', 'color_code': 'BLANCO', 'birth_condition': 'LIVE', **cria}
            for cria in crias
        ],
    }


class Ensayo:
    def __init__(self, modo, cliente):
        self.modo = modo
        self.cliente = cliente
        self.resultados = []
        self.configuraciones = {}
        self.respuestas_reparto = []
        self.latencias = {}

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

    # --- pendientes

    def pendientes(self):
        for args in PENDIENTES:
            self.registrar(E.pendiente(*args))


PENDIENTES = [
    ('a03_completo', 'A-03 completo: elevación propia y consulta de B rechazadas por la API', ['A-03', 'RF-04', 'RNF-02'],
     'No existen endpoints de negocio con la autenticación del producto (ADR-004) ni permisos por ámbito/RBAC '
     '(Vinculo existe solo como modelo). El ensayo solo comprueba que identidad y rancho no se mezclan por petición.'),
    ('a06_ruta_producto', 'A-06 por la ruta del producto con reserva vigente', ['A-06', '§11.4.7 D4-PARTO'],
     'No existe endpoint de partos del producto ni la ruta de reservas que D4-PARTO exige en línea; el ensayo '
     'usa la ruta de ensayo /api/ensayo/partos/ sobre create_birth_atomic con su propia traducción de errores.'),
    ('a06_offline', 'A-06 offline por POST /api/v1/sync/operations/ con autorización de ensayo', ['A-06', 'ADR-005'],
     'No existe el endpoint sync/operations ni la autorización offline de ADR-005.'),
    ('a06_acuse_rechazo', 'Acuse durable de rechazos y conflictos de negocio', ['ADR-005', 'RNF-07'],
     'create_birth_atomic revierte también la Operacion cuando el parto se rechaza; no se conserva un acuse de '
     'rechazo consultable como pide ADR-005 («resultados de negocio conocidos, incluyendo rechazo»).'),
    ('a06_permisos_repeticion', 'Revisión de cuenta, sesión y permisos antes de repetir un acuse', ['ADR-005'],
     'No hay sesión ni permisos del producto que revisar; el reenvío solo depende de cuenta y operation_id.'),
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
        'ensayo': 'OviAPI API-004 — ensayo de concurrencia',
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
        ensayo.configuracion()
        print('Comprobaciones:', flush=True)
        concurrencia = ensayo.identidad()
        ensayo.canario_identidad()
        ensayo.a06()
        ensayo.a24()
        ensayo.unicidad()
        ensayo.canario_candado()
        ensayo.reparto(concurrencia)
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
