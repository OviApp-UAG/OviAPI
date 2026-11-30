#!/usr/bin/env python3
"""Verificaciones automáticas de OviAPI con una sola orden (API-004).

Uso, desde la raíz del repositorio:

    python tools/verificar.py [--concurrencia gthread|hilos] [--ayuda]

Solo usa la biblioteca estándar. Llama a manage.py con el mismo intérprete que
ejecuta este archivo (sys.executable), así que basta con activar o invocar el
entorno virtual del proyecto. Ejecuta, en orden:

1. Configuración (manage.py check).
2. Configuración de despliegue (manage.py check --deploy con producción simulada).
3. Migraciones sin generar (makemigrations --check --dry-run).
4. Migraciones desde cero sobre una base temporal propia, y su reversión a cero
   (este último paso es informativo).
5. Pruebas (manage.py test) con las pruebas de PostgreSQL activadas.
6. Concurrencia, solo con --concurrencia: tools/ensayo_concurrencia.py.

Códigos de salida:
    0   todo lo ejecutado pasó.
    1   alguna comprobación falló.
    2   el entorno no permitió ejecutar alguna comprobación (p. ej., sin PostgreSQL).
    64  argumentos incorrectos.

Nunca imprime valores de variables de entorno ni secretos. La evidencia de la
corrida queda en build/evidencia/verificaciones.md y verificaciones.json.
"""

import json
import os
import platform
import re
import secrets
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

RAIZ = Path(__file__).resolve().parent.parent
EVIDENCIA = RAIZ / 'build' / 'evidencia'
ENSAYO = RAIZ / 'tools' / 'ensayo_concurrencia.py'
MODOS_CONCURRENCIA = ('gthread', 'hilos')

SALIDA_OK = 0
SALIDA_FALLO = 1
SALIDA_ENTORNO = 2
SALIDA_USO = 64

PASO = 'paso'
FALLO = 'fallo'
OMITIDO = 'omitido'
NO_EJECUTADO = 'no_ejecutado'

AYUDA = """\
Uso: python tools/verificar.py [--concurrencia gthread|hilos] [--ayuda]

Ejecuta las verificaciones automáticas de OviAPI: configuración, configuración
de despliegue, migraciones sin generar, migraciones desde cero (y su reversión,
informativa) y pruebas. Requiere las dependencias de requirements.txt y un
PostgreSQL accesible con la configuración de .env o del entorno; el rol debe
poder crear bases (se usan <DB_NAME>_migraciones y test_<DB_NAME>, que se crean
y se borran; nunca se toca la base de desarrollo).

Opciones:
  --concurrencia MODO  Ejecuta además el ensayo de concurrencia
                       (tools/ensayo_concurrencia.py --servidor MODO).
                       MODO: gthread (Gunicorn 2x2, solo Linux/macOS) o
                       hilos (servidor multihilo de un proceso).
  --ayuda, -h          Muestra esta ayuda.

Códigos de salida: 0 todo lo ejecutado pasó; 1 alguna comprobación falló;
2 el entorno no permitió ejecutar; 64 argumentos incorrectos.
Sin colores si la salida no es una terminal o existe NO_COLOR.
"""

# Se ejecuta en un subproceso con el intérprete del proyecto para usar la
# configuración real de Django (incluida la lectura de .env) sin importarla
# aquí. Devuelve JSON; nunca incluye valores de conexión en su salida.
SONDA_BD = r'''
import json, os, sys, warnings
warnings.simplefilter('ignore')
sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')

def salir(**datos):
    print(json.dumps(datos))
    sys.exit(0)

try:
    import django
    django.setup()
except Exception as exc:
    salir(estado='config', detalle=type(exc).__name__)

from django.db import connection
from django.db.utils import Error, OperationalError

accion = sys.argv[1]
base = connection.settings_dict['NAME'] + '_migraciones'
# Sin límite, conectar a un puerto cerrado puede quedarse esperando (p. ej., en Windows).
connection.settings_dict.setdefault('OPTIONS', {}).setdefault('connect_timeout', 10)

def sqlstate(exc):
    return getattr(exc.__cause__, 'sqlstate', None) or getattr(exc, 'sqlstate', None)

try:
    with connection._nodb_cursor() as cursor:
        cursor.execute('SELECT 1')
        if accion in ('crear', 'borrar'):
            nombre = connection.ops.quote_name(base)
            cursor.execute('DROP DATABASE IF EXISTS %s WITH (FORCE)' % nombre)
            if accion == 'crear':
                cursor.execute('CREATE DATABASE %s' % nombre)
except OperationalError as exc:
    codigo = sqlstate(exc)
    texto = str(exc).lower()
    if codigo in ('28P01', '28000') or 'authentication' in texto:
        motivo = 'credenciales'
    elif codigo == '3D000':
        motivo = 'sin_base'
    elif codigo:
        motivo = 'otro'
    else:
        motivo = 'sin_servidor'
    salir(estado='sin_conexion', motivo=motivo, sqlstate=codigo)
except Error as exc:
    salir(estado='error_bd', sqlstate=sqlstate(exc), detalle=type(exc).__name__)
salir(estado='ok', base=base)
'''

MAKEMIGRATIONS_SIN_BD = r'''
import os, sys
sys.path.insert(0, os.getcwd())
os.environ.setdefault('DJANGO_SETTINGS_MODULE', 'config.settings')
from django.conf import settings
for base in settings.DATABASES.values():
    base.setdefault('OPTIONS', {}).setdefault('connect_timeout', 3)
from django.core.management import execute_from_command_line
execute_from_command_line(['manage.py', 'makemigrations', '--check', '--dry-run'])
'''

MOTIVOS_BD = {
    'sin_servidor': 'no hay un servidor PostgreSQL que responda en DB_HOST/DB_PORT',
    'credenciales': 'PostgreSQL rechazó las credenciales DB_USER/DB_PASSWORD',
    'sin_base': 'no existe la base de mantenimiento ni la base configurada en DB_NAME',
    'otro': 'PostgreSQL rechazó la conexión',
}


class Resultado:
    def __init__(self, titulo, comando, estado, duracion=0.0, nota='', informativo=False):
        self.titulo = titulo
        self.comando = comando
        self.estado = estado
        self.duracion = duracion
        self.nota = nota
        self.informativo = informativo

    def como_dict(self):
        return {
            'paso': self.titulo, 'comando': self.comando, 'resultado': self.estado,
            'duracion_s': round(self.duracion, 2), 'nota': self.nota,
            'informativo': self.informativo,
        }


class Consola:
    """Salida con o sin color y con símbolos que la terminal pueda mostrar."""

    def __init__(self):
        for flujo in (sys.stdout, sys.stderr):
            try:
                # Redirigida (CI, tuberías, archivos) la salida va en UTF-8, igual
                # que la de los subprocesos; en una terminal se respeta su codificación.
                if flujo.isatty():
                    flujo.reconfigure(errors='replace')
                else:
                    flujo.reconfigure(encoding='utf-8', errors='replace')
            except (AttributeError, ValueError):
                pass
        self.color = sys.stdout.isatty() and 'NO_COLOR' not in os.environ
        if self.color and os.name == 'nt':
            os.system('')  # Activa las secuencias ANSI en la consola de Windows.
        try:
            '✓✗─'.encode(sys.stdout.encoding or 'ascii')
            self.si, self.no, self.linea = '✓', '✗', '─'
        except (LookupError, UnicodeEncodeError):
            self.si, self.no, self.linea = 'OK', 'X', '-'

    def pintar(self, texto, codigo):
        return f'\033[{codigo}m{texto}\033[0m' if self.color else texto

    def titulo(self, texto):
        print()
        print(self.pintar(f'== {texto}', '1;36'), flush=True)

    def etiqueta(self, resultado):
        if resultado.estado == PASO:
            texto, codigo = f'{self.si} pasó', '32'
        elif resultado.estado == FALLO:
            texto, codigo = f'{self.no} falló', '31'
            if resultado.informativo:
                texto, codigo = f'{self.no} falló (informativo)', '33'
        elif resultado.estado == OMITIDO:
            texto, codigo = 'omitido', '90'
        else:
            texto, codigo = 'no ejecutado', '33'
        return texto, codigo


consola = None


def entorno_hijo(extra=None):
    entorno = dict(os.environ)
    entorno.update({'PYTHONIOENCODING': 'utf-8', 'PYTHONUNBUFFERED': '1'})
    entorno.update(extra or {})
    return entorno


def ejecutar(argumentos, extra=None, mostrar=True):
    """Ejecuta un comando desde la raíz, retransmite su salida y la devuelve."""
    try:
        proceso = subprocess.Popen(
            argumentos, cwd=RAIZ, env=entorno_hijo(extra), stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        )
    except OSError as exc:
        texto = f'No se pudo iniciar el comando: {type(exc).__name__}.\n'
        if mostrar:
            print(texto, end='')
        return 127, texto
    partes = []
    for crudo in proceso.stdout:
        linea = crudo.decode('utf-8', errors='replace')
        partes.append(linea)
        if mostrar:
            sys.stdout.write(linea)
            sys.stdout.flush()
    proceso.wait()
    return proceso.returncode, ''.join(partes)


def manage(*argumentos, banderas=()):
    return [sys.executable, *banderas, 'manage.py', *argumentos]


def sonda_bd(accion):
    try:
        proceso = subprocess.run(
            [sys.executable, '-c', SONDA_BD, accion], cwd=RAIZ, env=entorno_hijo(),
            stdin=subprocess.DEVNULL, capture_output=True, timeout=120,
        )
    except subprocess.TimeoutExpired:
        return {'estado': 'sin_conexion', 'motivo': 'sin_servidor'}
    except OSError:
        return {'estado': 'desconocido'}
    codigo = proceso.returncode
    salida = proceso.stdout.decode('utf-8', errors='replace')
    for linea in reversed(salida.strip().splitlines()):
        try:
            return json.loads(linea)
        except ValueError:
            continue
    return {'estado': 'desconocido', 'codigo': codigo}


def mensaje_bd(sonda):
    if sonda.get('estado') == 'sin_conexion':
        return MOTIVOS_BD.get(sonda.get('motivo'), 'no fue posible conectar con PostgreSQL')
    if sonda.get('estado') == 'config':
        return 'la configuración de Django no cargó (revisa el paso 1)'
    if sonda.get('estado') == 'error_bd':
        return f"PostgreSQL rechazó la operación (SQLSTATE {sonda.get('sqlstate') or 'desconocido'})"
    return 'no fue posible consultar PostgreSQL'


def cronometrar(funcion):
    inicio = time.monotonic()
    resultado = funcion()
    resultado.duracion = time.monotonic() - inicio
    return resultado


# ---------------------------------------------------------------------------
# Pasos
# ---------------------------------------------------------------------------

def paso_configuracion():
    titulo = '1. Configuración'
    comando = 'python manage.py check'
    consola.titulo(f'{titulo}: {comando}')
    codigo, _ = ejecutar(manage('check'))
    return Resultado(titulo, comando, PASO if codigo == 0 else FALLO,
                     nota='' if codigo == 0 else f'código {codigo}')


def paso_despliegue():
    """check --deploy con un entorno de producción simulado.

    Criterio: el paso falla si Django informa errores (código distinto de 0) y
    solo lista las advertencias. Las advertencias actuales (HSTS, redirección a
    HTTPS y cookies seguras) dependen de la entrada HTTPS del despliegue, que
    todavía no está definida (OPS-002 y la tarea de despliegue). Volverlas fatales
    dejaría el flujo en rojo de forma permanente o empujaría a ocultarlas con
    SILENCED_SYSTEM_CHECKS, que es justo lo que no se quiere. Se listan todas en
    la nota y en la evidencia para que no pasen inadvertidas.
    """
    titulo = '2. Configuración de despliegue'
    comando = 'DJANGO_DEBUG=false DJANGO_SECRET_KEY=<generada> python manage.py check --deploy'
    consola.titulo(f'{titulo}: {comando}')
    # Como en la imagen de producción, no se lee el .env de quien desarrolla
    # (python-dotenv respeta PYTHON_DOTENV_DISABLED): sus valores de desarrollo
    # no deben decidir si la configuración de despliegue es válida.
    extra = {
        'DJANGO_DEBUG': 'false',
        'DJANGO_SECRET_KEY': secrets.token_urlsafe(50),
        'PYTHON_DOTENV_DISABLED': '1',
    }
    codigo, salida = ejecutar(manage('check', '--deploy'), extra=extra)
    avisos = sorted(set(re.findall(r'\(([a-z_]+\.W\d+)\)', salida)))
    errores = sorted(set(re.findall(r'\(([a-z_]+\.E\d+)\)', salida)))
    partes = []
    if errores:
        partes.append(f"errores: {', '.join(errores)}")
    if avisos:
        partes.append(f"{len(avisos)} advertencias (no bloquean): {', '.join(avisos)}")
    if codigo != 0 and not errores:
        partes.append(f'código {codigo}')
    return Resultado(titulo, comando, PASO if codigo == 0 else FALLO, nota='; '.join(partes))


def paso_migraciones_pendientes(bd_disponible):
    titulo = '3. Migraciones sin generar'
    comando = 'python manage.py makemigrations --check --dry-run'
    consola.titulo(f'{titulo}: {comando}')
    nota = ''
    if bd_disponible:
        # Si la base configurada en DB_NAME no existe, Django solo avisa que no pudo
        # revisar la consistencia del historial; el aviso trae datos de conexión y
        # se suprime (una historia inconsistente es un error, no un aviso, y sí se ve).
        codigo, salida = ejecutar(manage('makemigrations', '--check', '--dry-run',
                                         banderas=('-W', 'ignore::RuntimeWarning')))
    else:
        # Sin PostgreSQL, Django intenta conectarse para revisar la consistencia
        # del historial: sin límite de espera puede tardar minutos, y su aviso
        # incluye datos de conexión. Se ejecuta la misma orden con un límite de
        # conexión corto y sin ese aviso, y se deja constancia en la nota.
        codigo, salida = ejecutar([sys.executable, '-W', 'ignore::RuntimeWarning', '-c',
                                   MAKEMIGRATIONS_SIN_BD])
        nota = 'sin PostgreSQL no se revisó la consistencia del historial'
    if codigo != 0:
        if 'Migrations for' in salida:
            nota = 'hay cambios en modelos sin migración'
        elif 'ImproperlyConfigured' in salida:
            nota = 'la configuración de Django no cargó (revisa el paso 1)'
        else:
            nota = f'código {codigo}'
    return Resultado(titulo, comando, PASO if codigo == 0 else FALLO, nota=nota)


def etiquetas_con_migraciones(extra):
    codigo, salida = ejecutar(manage('showmigrations', '--list'), extra=extra, mostrar=False)
    if codigo != 0:
        return None, salida
    etiquetas = [linea.strip() for linea in salida.splitlines()
                 if linea.strip() and not linea.startswith((' ', '\t'))]
    return etiquetas, salida


def pasos_migraciones_desde_cero(bd_disponible, motivo_bd):
    titulo = '4. Migraciones desde cero'
    titulo_rev = '4b. Reversión de migraciones a cero'
    comando = 'migrate y migrate --check sobre <DB_NAME>_migraciones (temporal)'
    comando_rev = 'migrate <app> zero para cada app y showmigrations'
    if not bd_disponible:
        return [Resultado(titulo, comando, NO_EJECUTADO, nota=motivo_bd),
                Resultado(titulo_rev, comando_rev, NO_EJECUTADO, nota=motivo_bd, informativo=True)]

    consola.titulo(f'{titulo}: {comando}')
    inicio = time.monotonic()
    creada = sonda_bd('crear')
    if creada.get('estado') != 'ok':
        nota = f'no se pudo crear la base temporal: {mensaje_bd(creada)}'
        print(nota)
        return [Resultado(titulo, comando, NO_EJECUTADO, time.monotonic() - inicio, nota),
                Resultado(titulo_rev, comando_rev, NO_EJECUTADO, nota='requiere el paso 4',
                          informativo=True)]
    extra = {'DB_NAME': creada['base']}
    try:
        codigo, _ = ejecutar(manage('migrate', '--noinput'), extra=extra)
        if codigo == 0:
            print('-- migrate --check')
            codigo_check, _ = ejecutar(manage('migrate', '--check'), extra=extra)
            if codigo_check == 0:
                principal = Resultado(titulo, comando, PASO, nota='sin migraciones pendientes')
            else:
                principal = Resultado(titulo, comando, FALLO,
                                      nota='quedan migraciones sin aplicar tras migrate')
        else:
            principal = Resultado(titulo, comando, FALLO, nota=f'migrate terminó con código {codigo}')
        principal.duracion = time.monotonic() - inicio

        if principal.estado != PASO:
            reversion = Resultado(titulo_rev, comando_rev, OMITIDO, nota='requiere el paso 4',
                                  informativo=True)
        else:
            reversion = cronometrar(lambda: paso_reversion(titulo_rev, comando_rev, extra))
    finally:
        borrada = sonda_bd('borrar')
        if borrada.get('estado') != 'ok':
            print(f'Aviso: no se pudo borrar la base temporal <DB_NAME>_migraciones: '
                  f'{mensaje_bd(borrada)}')
    return [principal, reversion]


def paso_reversion(titulo, comando, extra):
    consola.titulo(f'{titulo} (informativo): {comando}')
    etiquetas, _ = etiquetas_con_migraciones(extra)
    if not etiquetas:
        return Resultado(titulo, comando, FALLO, nota='no se pudo listar las migraciones',
                         informativo=True)
    fallidas = []
    for etiqueta in reversed(etiquetas):
        print(f'-- migrate {etiqueta} zero')
        codigo, salida = ejecutar(manage('migrate', etiqueta, 'zero', '--noinput'), extra=extra)
        if codigo != 0:
            causa = 'IrreversibleError' if 'IrreversibleError' in salida else f'código {codigo}'
            fallidas.append(f'{etiqueta} ({causa})')
    _, salida = ejecutar(manage('showmigrations', '--list'), extra=extra, mostrar=False)
    aplicadas = salida.count('[X]')
    if fallidas or aplicadas:
        partes = []
        if fallidas:
            partes.append(f"no revierten: {', '.join(fallidas)}")
        if aplicadas:
            partes.append(f'{aplicadas} migraciones siguen aplicadas')
        return Resultado(titulo, comando, FALLO, nota='; '.join(partes), informativo=True)
    return Resultado(titulo, comando, PASO, nota=f'{len(etiquetas)} apps revertidas a cero',
                     informativo=True)


def paso_pruebas(bd_disponible, motivo_bd):
    titulo = '5. Pruebas'
    comando = 'OVIAPI_RUN_POSTGRES_VERSION_TESTS=1 python manage.py test --noinput'
    if not bd_disponible:
        return Resultado(titulo, comando, NO_EJECUTADO, nota=motivo_bd)
    consola.titulo(f'{titulo}: {comando}')
    codigo, salida = ejecutar(manage('test', '--noinput'),
                              extra={'OVIAPI_RUN_POSTGRES_VERSION_TESTS': '1'})
    corridas = re.search(r'^Ran (\d+) tests?', salida, re.MULTILINE)
    omitidas = re.search(r'skipped=(\d+)', salida)
    fallas = re.search(r'failures=(\d+)', salida)
    errores = re.search(r'errors=(\d+)', salida)
    if corridas:
        total = int(corridas.group(1))
        saltadas = int(omitidas.group(1)) if omitidas else 0
        partes = [f'{total - saltadas} ejecutadas', f'{saltadas} omitidas']
        if fallas:
            partes.append(f'{fallas.group(1)} fallas')
        if errores:
            partes.append(f'{errores.group(1)} errores')
        nota = ', '.join(partes)
    else:
        nota = f'el ejecutor de pruebas no llegó a correr (código {codigo})'
    return Resultado(titulo, comando, PASO if codigo == 0 else FALLO, nota=nota)


def paso_concurrencia(modo, anteriores_ok):
    titulo = '6. Concurrencia'
    comando = (f'python tools/ensayo_concurrencia.py --servidor {modo or "<modo>"} '
               f'--evidencia build/evidencia')
    if not modo:
        return Resultado(titulo, comando, OMITIDO, nota='no se pidió --concurrencia')
    if not anteriores_ok:
        return Resultado(titulo, comando, OMITIDO,
                         nota='se omite porque un paso anterior falló o no se ejecutó')
    if not ENSAYO.is_file():
        print()
        print('No existe tools/ensayo_concurrencia.py; el ensayo de concurrencia no se ejecutó.')
        return Resultado(titulo, comando, NO_EJECUTADO, nota='falta tools/ensayo_concurrencia.py')
    consola.titulo(f'{titulo}: {comando}')
    codigo, _ = ejecutar([sys.executable, str(ENSAYO), '--servidor', modo,
                          '--evidencia', str(EVIDENCIA)])
    if codigo == 0:
        return Resultado(titulo, comando, PASO, nota=f'modo {modo}')
    if codigo == 2:
        return Resultado(titulo, comando, NO_EJECUTADO,
                         nota=f'el entorno no permitió el modo {modo}')
    if codigo == 64:
        return Resultado(titulo, comando, FALLO, nota='el ensayo rechazó los argumentos (64)')
    return Resultado(titulo, comando, FALLO, nota=f'el ensayo falló (código {codigo})')


# ---------------------------------------------------------------------------
# Resumen y evidencia
# ---------------------------------------------------------------------------

def formato_duracion(segundos):
    return f'{segundos:.1f} s'


def imprimir_tabla(resultados):
    filas = [('Paso', 'Resultado', 'Duración', 'Nota')]
    codigos = [None]
    for resultado in resultados:
        texto, codigo = consola.etiqueta(resultado)
        sin_tiempo = resultado.estado == OMITIDO or (
            resultado.estado == NO_EJECUTADO and resultado.duracion < 0.05)
        duracion = '-' if sin_tiempo else formato_duracion(resultado.duracion)
        filas.append((resultado.titulo, texto, duracion, resultado.nota))
        codigos.append(codigo)
    anchos = [max(len(fila[i]) for fila in filas) for i in range(3)]
    print()
    print(consola.pintar('Resumen de verificaciones', '1'))
    for indice, fila in enumerate(filas):
        celda = fila[1].ljust(anchos[1])
        if codigos[indice]:
            celda = consola.pintar(celda, codigos[indice])
        print(f'{fila[0].ljust(anchos[0])}  {celda}  {fila[2].rjust(anchos[2])}  {fila[3]}'.rstrip())
        if indice == 0:
            print(consola.linea * (sum(anchos) + 6 + 4))


def codigo_salida(resultados):
    principales = [r for r in resultados if not r.informativo]
    if any(r.estado == FALLO for r in principales):
        return SALIDA_FALLO
    if any(r.estado == NO_EJECUTADO for r in principales):
        return SALIDA_ENTORNO
    return SALIDA_OK


def commit_actual():
    try:
        salida = subprocess.run(['git', 'rev-parse', '--short', 'HEAD'], cwd=RAIZ,
                                capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return None
    return salida.stdout.strip() if salida.returncode == 0 else None


def fecha_local():
    try:
        from zoneinfo import ZoneInfo
        return datetime.now(ZoneInfo('America/Mexico_City')).isoformat(timespec='seconds')
    except Exception:  # Sin base de zonas horarias: se informa en UTC.
        return datetime.now(timezone.utc).isoformat(timespec='seconds')


def guardar_evidencia(resultados, codigo, modo):
    datos = {
        'fecha': fecha_local(),
        'commit': commit_actual(),
        'python': platform.python_version(),
        'sistema': platform.system(),
        'concurrencia': modo,
        'codigo_salida': codigo,
        'pasos': [r.como_dict() for r in resultados],
    }
    try:
        EVIDENCIA.mkdir(parents=True, exist_ok=True)
        (EVIDENCIA / 'verificaciones.json').write_text(
            json.dumps(datos, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
        lineas = [
            '# Verificaciones de OviAPI', '',
            f"- Fecha: {datos['fecha']}",
            f"- Commit: {datos['commit'] or 'desconocido'}",
            f"- Python: {datos['python']} ({datos['sistema']})",
            f"- Concurrencia: {modo or 'no solicitada'}",
            f'- Código de salida: {codigo}', '',
            '| Paso | Resultado | Duración | Comando | Nota |',
            '|---|---|---|---|---|',
        ]
        for r in resultados:
            estado = r.estado.replace('_', ' ') + (' (informativo)' if r.informativo else '')
            nota = r.nota.replace('|', '\\|')
            duracion = '-' if r.estado == OMITIDO else formato_duracion(r.duracion)
            lineas.append(f'| {r.titulo} | {estado} | {duracion} | '
                          f'`{r.comando}` | {nota} |')
        (EVIDENCIA / 'verificaciones.md').write_text('\n'.join(lineas) + '\n', encoding='utf-8')
    except OSError as exc:
        print(f'Aviso: no se pudo escribir la evidencia en build/evidencia ({type(exc).__name__}).')


# ---------------------------------------------------------------------------
# Entrada
# ---------------------------------------------------------------------------

class ErrorDeUso(Exception):
    pass


def leer_argumentos(argumentos):
    modo = None
    pendientes = list(argumentos)
    while pendientes:
        actual = pendientes.pop(0)
        if actual in ('--ayuda', '-h', '--help'):
            return 'ayuda'
        if actual == '--concurrencia' or actual.startswith('--concurrencia='):
            if modo is not None:
                raise ErrorDeUso('--concurrencia se indicó más de una vez.')
            if '=' in actual:
                valor = actual.split('=', 1)[1]
            elif pendientes:
                valor = pendientes.pop(0)
            else:
                raise ErrorDeUso('--concurrencia requiere un modo: gthread o hilos.')
            if valor not in MODOS_CONCURRENCIA:
                raise ErrorDeUso(f'modo de concurrencia no válido: «{valor}». '
                                 'Usa gthread o hilos.')
            modo = valor
            continue
        raise ErrorDeUso(f'argumento no reconocido: «{actual}».')
    return modo


def main(argumentos=None):
    global consola
    consola = Consola()
    try:
        modo = leer_argumentos(sys.argv[1:] if argumentos is None else argumentos)
    except ErrorDeUso as exc:
        print(f'verificar.py: {exc}', file=sys.stderr)
        print('Consulta: python tools/verificar.py --ayuda', file=sys.stderr)
        return SALIDA_USO
    if modo == 'ayuda':
        print(AYUDA, end='')
        return SALIDA_OK

    print(f'OviAPI: verificaciones con Python {platform.python_version()} ({sys.executable})')
    resultados = [cronometrar(paso_configuracion), cronometrar(paso_despliegue)]

    print()
    print('-- Comprobando la conexión con PostgreSQL...', flush=True)
    sonda = sonda_bd('probar')
    bd_disponible = sonda.get('estado') == 'ok'
    motivo_bd = '' if bd_disponible else mensaje_bd(sonda)
    if bd_disponible:
        print('PostgreSQL responde.')
    else:
        print(f'PostgreSQL no disponible: {motivo_bd}.')
        print('Los pasos que requieren base de datos se marcan como «no ejecutado». '
              'Revisa .env o las variables DB_* del entorno.')

    resultados.append(cronometrar(lambda: paso_migraciones_pendientes(bd_disponible)))
    resultados.extend(pasos_migraciones_desde_cero(bd_disponible, motivo_bd))
    resultados.append(cronometrar(lambda: paso_pruebas(bd_disponible, motivo_bd)))

    anteriores_ok = all(r.estado == PASO for r in resultados if not r.informativo)
    resultados.append(cronometrar(lambda: paso_concurrencia(modo, anteriores_ok)))

    codigo = codigo_salida(resultados)
    imprimir_tabla(resultados)
    guardar_evidencia(resultados, codigo, modo)
    print()
    mensajes = {
        SALIDA_OK: 'Resultado: todo lo ejecutado pasó.',
        SALIDA_FALLO: 'Resultado: al menos una comprobación falló.',
        SALIDA_ENTORNO: 'Resultado: el entorno no permitió ejecutar todas las comprobaciones.',
    }
    print(f'{mensajes[codigo]} Código de salida {codigo}. '
          'Evidencia: build/evidencia/verificaciones.md')
    return codigo


if __name__ == '__main__':
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        print('\nInterrumpido.', file=sys.stderr)
        sys.exit(130)
