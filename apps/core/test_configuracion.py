"""Higiene de configuración: datos y secretos de ensayo fuera de producción (API-004).

Estas pruebas leen los archivos reales del repositorio (.env.example, .gitignore,
.dockerignore, config/settings.py) y cargan la configuración real en un
subproceso. No repiten la lógica de settings.py: cada una falla si se rompe la
regla que describe.
"""

import ast
import json
import os
import re
import secrets
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import skipUnless

from django.test import SimpleTestCase

RAIZ = Path(__file__).resolve().parents[2]
RAIZ = Path(__file__).resolve().parents[2]
GIT = shutil.which('git')


def leer_plantilla():
    """Devuelve {VARIABLE: valor} de .env.example, sin comentarios ni líneas vacías."""
    valores = {}
    for numero, linea in enumerate((RAIZ / '.env.example').read_text(encoding='utf-8').splitlines(), 1):
        linea = linea.strip()
        if not linea or linea.startswith('#'):
            continue
        clave, separador, valor = linea.partition('=')
        if not separador:
            raise AssertionError(f'.env.example línea {numero}: falta «=».')
        valores[clave.strip()] = valor.strip().strip('"').strip("'")
    return valores


def variables_leidas_por_settings():
    """Variables de entorno que config/settings.py lee, descubiertas con su AST.

    Cuenta os.getenv('X'), os.environ.get('X'), os.environ['X'] y las llamadas
    a funciones auxiliares del propio módulo que leen el entorno con el nombre
    que reciben (como env_list('X')).
    """
    arbol = ast.parse((RAIZ / 'config' / 'settings.py').read_text(encoding='utf-8'))

    def lee_entorno(nodo):
        if isinstance(nodo, ast.Call) and isinstance(nodo.func, ast.Attribute):
            destino = ast.unparse(nodo.func)
            return destino in {'os.getenv', 'os.environ.get', 'getenv', 'environ.get'}
        return False

    auxiliares = {
        funcion.name for funcion in ast.walk(arbol)
        if isinstance(funcion, ast.FunctionDef) and any(lee_entorno(n) for n in ast.walk(funcion))
    }
    nombres = set()
    for nodo in ast.walk(arbol):
        if isinstance(nodo, ast.Call) and nodo.args and isinstance(nodo.args[0], ast.Constant):
            directa = lee_entorno(nodo)
            auxiliar = isinstance(nodo.func, ast.Name) and nodo.func.id in auxiliares
            if (directa or auxiliar) and isinstance(nodo.args[0].value, str):
                nombres.add(nodo.args[0].value)
        if (isinstance(nodo, ast.Subscript) and ast.unparse(nodo.value) in {'os.environ', 'environ'}
                and isinstance(nodo.slice, ast.Constant)):
            nombres.add(nodo.slice.value)
    return nombres


# ---------------------------------------------------------------------------
# Git: .env fuera del repositorio y evidencia generada sin versionar
# ---------------------------------------------------------------------------

def git(*argumentos):
    return subprocess.run([GIT, *argumentos], cwd=RAIZ, capture_output=True, text=True, timeout=30)


def dentro_de_git():
    return bool(GIT) and git('rev-parse', '--is-inside-work-tree').stdout.strip() == 'true'


@skipUnless(dentro_de_git(), 'Requiere git y el repositorio clonado.')
class ReglasGitTests(SimpleTestCase):
    PLANTILLAS = {'.env.example'}

    def ignorado(self, ruta):
        resultado = git('check-ignore', '--no-index', '-q', ruta)
        self.assertIn(resultado.returncode, (0, 1), resultado.stderr)
        return resultado.returncode == 0

    def test_ningun_env_real_esta_versionado(self):
        versionados = git('ls-files', '--', '.env*', '**/.env*').stdout.split()
        reales = [ruta for ruta in versionados if Path(ruta).name not in self.PLANTILLAS]
        self.assertEqual(reales, [], 'Hay archivos .env reales versionados.')

    def test_gitignore_excluye_env_y_conserva_la_plantilla(self):
        for ruta in ('.env', '.env.local', '.env.production', 'config/.env'):
            with self.subTest(ruta=ruta):
                self.assertTrue(self.ignorado(ruta), f'{ruta} debe estar en .gitignore.')
        self.assertFalse(self.ignorado('.env.example'), '.env.example debe versionarse.')

    def test_gitignore_excluye_la_evidencia_generada(self):
        for ruta in ('build/evidencia/verificaciones.md', 'build/evidencia/ensayo.json'):
            with self.subTest(ruta=ruta):
                self.assertTrue(self.ignorado(ruta), f'{ruta} debe estar en .gitignore.')


# ---------------------------------------------------------------------------
# .env.example: plantilla completa y sin secretos reales
# ---------------------------------------------------------------------------

class PlantillaEnvTests(SimpleTestCase):
    """Qué cuenta como «valor de plantilla» aceptable en .env.example.

    - DJANGO_SECRET_KEY y DB_PASSWORD se completan solo en .env.
    - DJANGO_SECRET_KEY y DB_PASSWORD se completan solo en .env.
    - Toda variable con nombre de secreto (SECRET, PASSWORD, TOKEN, KEY,
      CREDENTIAL, PRIVATE) está vacía o contiene un marcador evidente de
      plantilla (MARCADORES).
    - Ningún valor tiene el formato de una credencial real conocida
      (FORMATOS_REALES).
    - Hosts, orígenes y base de datos apuntan solo al equipo local o al
      servicio «db» de Compose, nunca a infraestructura compartida.
    """

    NOMBRE_SECRETO = re.compile(r'SECRET|PASSWORD|PASSWD|TOKEN|KEY|CREDENTIAL|PRIVATE')
    MARCADORES = ('change', 'cambia', 'ejemplo', 'example', 'insecure', 'placeholder', 'dummy')
    FORMATOS_REALES = {
        'clave de acceso AWS': re.compile(r'\b(AKIA|ASIA)[0-9A-Z]{16}\b'),
        'token de GitHub': re.compile(r'\b(gh[pousr]_[A-Za-z0-9]{30,}|github_pat_\w{20,})'),
        'llave privada': re.compile(r'-----BEGIN [A-Z ]*PRIVATE KEY-----'),
        'token de Slack': re.compile(r'\bxox[abprs]-[A-Za-z0-9-]{10,}'),
        'clave de API sk-': re.compile(r'\bsk-[A-Za-z0-9_-]{20,}'),
        'JWT': re.compile(r'\beyJ[A-Za-z0-9_-]{10,}\.eyJ[A-Za-z0-9_-]{10,}'),
        'URL con contraseña': re.compile(r'://[^/\s:@]+:[^/\s@]+@'),
    }
    HOSTS_LOCALES = {'localhost', '127.0.0.1', '[::1]', '::1', 'db'}

    # Variables que settings.py lee y que, a propósito, no van en la plantilla.
    # Hoy no hay ninguna; si se agrega una, justificarla aquí.
    EXCEPCIONES = {}

    def test_toda_variable_de_settings_esta_documentada(self):
        leidas = variables_leidas_por_settings()
        self.assertIn('DJANGO_SECRET_KEY', leidas, 'El análisis de settings.py no encontró variables.')
        faltantes = sorted(leidas - set(leer_plantilla()) - set(self.EXCEPCIONES))
        self.assertEqual(faltantes, [], 'Variables leídas por settings.py sin documentar en .env.example.')

    def test_la_plantilla_deja_vacias_las_credenciales(self):
        valores = leer_plantilla()
        self.assertEqual(valores['DJANGO_SECRET_KEY'], '')
        self.assertEqual(valores['DB_PASSWORD'], '')
    def test_la_plantilla_deja_vacias_las_credenciales(self):
        valores = leer_plantilla()
        self.assertEqual(valores['DJANGO_SECRET_KEY'], '')
        self.assertEqual(valores['DB_PASSWORD'], '')

    def test_los_secretos_de_la_plantilla_son_marcadores(self):
        for clave, valor in leer_plantilla().items():
            if self.NOMBRE_SECRETO.search(clave) and valor:
                with self.subTest(variable=clave):
                    self.assertTrue(any(m in valor.lower() for m in self.MARCADORES),
                                    f'{clave} parece un secreto real; usa un marcador de plantilla.')

    def test_ningun_valor_tiene_formato_de_credencial_real(self):
        lineas = (RAIZ / '.env.example').read_text(encoding='utf-8').splitlines()
        for nombre, patron in self.FORMATOS_REALES.items():
            with self.subTest(formato=nombre):
                # Solo se informa la línea: el mensaje no debe repetir el posible secreto.
                encontradas = [numero for numero, linea in enumerate(lineas, 1) if patron.search(linea)]
                self.assertEqual(encontradas, [], f'.env.example contiene un(a) {nombre} en esas líneas.')

    def test_la_plantilla_solo_apunta_al_equipo_local(self):
        plantilla = leer_plantilla()
        self.assertIn(plantilla.get('DB_HOST', ''), self.HOSTS_LOCALES)
        for host in plantilla.get('DJANGO_ALLOWED_HOSTS', '').split(','):
            with self.subTest(host=host):
                self.assertIn(host.strip(), self.HOSTS_LOCALES)
        for variable in ('CORS_ALLOWED_ORIGINS', 'CSRF_TRUSTED_ORIGINS'):
            for origen in filter(None, plantilla.get(variable, '').split(',')):
                with self.subTest(variable=variable, origen=origen):
                    host = re.sub(r'^https?://', '', origen.strip()).rsplit(':', 1)[0]
                    self.assertIn(host, self.HOSTS_LOCALES)


# ---------------------------------------------------------------------------
# Carga real de config.settings en un subproceso
# ---------------------------------------------------------------------------

# Simula el contenedor de producción, donde no hay .env (.dockerignore lo
# excluye): se desactiva load_dotenv antes de importar la configuración, para
# que solo cuente el entorno que pasa la prueba.
CARGAR_CONFIGURACION = r'''
import json, os, sys
sys.path.insert(0, os.getcwd())
import dotenv
dotenv.load_dotenv = lambda *args, **kwargs: False
os.environ['DJANGO_SETTINGS_MODULE'] = 'config.settings'
from django.core.exceptions import ImproperlyConfigured
try:
    import django
    django.setup()
except ImproperlyConfigured:
    print(json.dumps({'error': 'ImproperlyConfigured'}))
    sys.exit(3)
from django.conf import settings
from django.urls import URLPattern, URLResolver, get_resolver

rutas, vistas, urlconfs = [], [], [settings.ROOT_URLCONF]
def recorrer(patrones, prefijo=''):
    for patron in patrones:
        ruta = prefijo + str(patron.pattern)
        if isinstance(patron, URLResolver):
            nombre = patron.urlconf_name
            urlconfs.append(nombre if isinstance(nombre, str) else getattr(nombre, '__name__', repr(nombre)))
            recorrer(patron.url_patterns, ruta)
        else:
            rutas.append(ruta)
            vistas.append(patron.lookup_str)
recorrer(get_resolver().url_patterns)
modulos = sorted(m for m in sys.modules if m.split('.')[0] == 'ensayo' or 'settings_ensayo' in m)
print(json.dumps({
    'DEBUG': settings.DEBUG, 'INSTALLED_APPS': list(settings.INSTALLED_APPS),
    'MIDDLEWARE': list(settings.MIDDLEWARE), 'rutas': rutas, 'vistas': vistas,
    'AUTENTICACION': list(settings.REST_FRAMEWORK.get('DEFAULT_AUTHENTICATION_CLASSES', [])),
    'ENTREGA': [settings.VERIFICATION_DELIVERY_BACKEND],
    'urlconfs': urlconfs, 'modulos_ensayo': modulos,
}))
'''


def cargar_configuracion(**variables):
    # El proceso de pruebas ya cargó el .env de quien desarrolla, así que su
    # entorno trae esos valores. Se quita toda variable que settings.py lee,
    # sea cual sea su nombre: la carga simulada solo ve lo que pasa la prueba.
    leidas = variables_leidas_por_settings()
    entorno = {
        k: v for k, v in os.environ.items()
        if k not in leidas and not k.startswith(('DJANGO_', 'DB_'))
    }
    entorno.update(variables)
    resultado = subprocess.run(
        [sys.executable, '-c', CARGAR_CONFIGURACION], cwd=RAIZ, env=entorno,
        capture_output=True, text=True, encoding='utf-8', timeout=120,
    )
    lineas = resultado.stdout.strip().splitlines()
    if not lineas:
        raise AssertionError(f'La carga no produjo salida (código {resultado.returncode}).')
    return resultado.returncode, json.loads(lineas[-1])


def clave_generada():
    return secrets.token_urlsafe(50)


class CargaConfiguracionTests(SimpleTestCase):
    def assert_rechazada(self, **variables):
        codigo, datos = cargar_configuracion(**variables)
        self.assertEqual((codigo, datos), (3, {'error': 'ImproperlyConfigured'}),
                         'La configuración arrancó con una clave que debía rechazar.')

    def test_debug_es_falso_por_omision(self):
        codigo, datos = cargar_configuracion(DJANGO_SECRET_KEY=clave_generada())
        self.assertEqual(codigo, 0, datos)
        self.assertIs(datos['DEBUG'], False)

    def test_produccion_arranca_con_una_clave_generada(self):
        codigo, datos = cargar_configuracion(DJANGO_DEBUG='false', DJANGO_SECRET_KEY=clave_generada())
        self.assertEqual(codigo, 0, datos)
        self.assertIs(datos['DEBUG'], False)

    def test_produccion_rechaza_clave_ausente_vacia_o_de_desarrollo(self):
        self.assert_rechazada(DJANGO_DEBUG='false')
        casos = {
            'vacía': '',
            'de desarrollo': 'django-insecure-' + clave_generada(),
        }
        for nombre, clave in casos.items():
            with self.subTest(clave=nombre):
                self.assert_rechazada(DJANGO_DEBUG='false', DJANGO_SECRET_KEY=clave)

    def test_rechaza_clave_vacia_tambien_en_desarrollo(self):
        self.assert_rechazada(DJANGO_DEBUG='true')

    def test_no_instala_apps_ni_rutas_de_ensayo_o_de_prueba(self):
        codigo, datos = cargar_configuracion(DJANGO_SECRET_KEY=clave_generada())
        self.assertEqual(codigo, 0, datos)
        self.assertEqual(datos['modulos_ensayo'], [], 'config.settings importa material de ensayo.')
        self.assertTrue(datos['rutas'], 'No se recorrieron rutas.')

        def sospechoso(texto):
            palabras = re.split(r'[^a-z0-9]+', texto.lower())
            return any(p.startswith(('test', 'ensayo', 'prueba')) for p in palabras)

        for grupo in ('INSTALLED_APPS', 'MIDDLEWARE', 'AUTENTICACION', 'ENTREGA', 'rutas', 'vistas', 'urlconfs'):
            for valor in datos[grupo]:
                with self.subTest(grupo=grupo, valor=valor):
                    self.assertFalse(sospechoso(valor), f'{grupo} incluye material de ensayo o prueba.')


# ---------------------------------------------------------------------------
# .dockerignore: la imagen de producción no lleva material de ensayo
# ---------------------------------------------------------------------------

def patron_docker_a_regex(patron):
    """Traduce un patrón de .dockerignore a una expresión regular.

    Sigue la sintaxis documentada por Docker: «*» y «?» no cruzan «/», «**»
    cruza cualquier número de directorios y «[...]» es una clase de caracteres.
    """
    regex, i = '', 0
    while i < len(patron):
        c = patron[i]
        if patron.startswith('**/', i):
            regex, i = regex + '(?:.*/)?', i + 3
        elif patron.startswith('**', i):
            regex, i = regex + '.*', i + 2
        elif c == '*':
            regex, i = regex + '[^/]*', i + 1
        elif c == '?':
            regex, i = regex + '[^/]', i + 1
        elif c == '[':
            fin = patron.index(']', i + 1)
            regex, i = regex + patron[i:fin + 1], fin + 1
        else:
            regex, i = regex + re.escape(c), i + 1
    return re.compile(regex)


def reglas_dockerignore():
    reglas = []
    for linea in (RAIZ / '.dockerignore').read_text(encoding='utf-8').splitlines():
        linea = linea.strip()
        if not linea or linea.startswith('#'):
            continue
        negada = linea.startswith('!')
        patron = linea[1:] if negada else linea
        patron = patron.strip().lstrip('/').rstrip('/')
        reglas.append((negada, patron_docker_a_regex(patron)))
    return reglas


def excluido_de_la_imagen(ruta):
    """Gana la última regla que coincide con la ruta o con uno de sus directorios."""
    partes = ruta.split('/')
    candidatos = ['/'.join(partes[:n]) for n in range(1, len(partes) + 1)]
    excluido = False
    for negada, regex in reglas_dockerignore():
        if any(regex.fullmatch(candidato) for candidato in candidatos):
            excluido = not negada
    return excluido


class DockerignoreTests(SimpleTestCase):
    FUERA_DE_LA_IMAGEN = (
        '.env', '.env.local', '.git/HEAD', '.venv/pyvenv.cfg',
        'build/evidencia/verificaciones.json', '.github/workflows/verificaciones.yml',
        'tools/verificar.py', 'tools/ensayo_concurrencia.py',
        'ensayo/__init__.py', 'ensayo/views.py', 'config/settings_ensayo.py',
        'apps/core/management/commands/load_d4_parto.py', 'apps/storage/almacen_memoria.py',
        'apps/storage/test_evidencias.py',
        'apps/core/tests.py', 'apps/core/test_models.py', 'apps/core/test_configuracion.py',
        'apps/accounts/tests.py', 'apps/core/tests/test_algo.py',
    )
    DENTRO_DE_LA_IMAGEN = (
        'manage.py', 'requirements.txt', 'config/settings.py', 'config/urls.py',
        'config/wsgi.py', 'apps/core/models.py', 'apps/core/views.py', 'apps/reproduction/services.py',
        'apps/core/migrations/0001_initial.py', 'apps/accounts/models.py',
        'apps/accounts/migrations/0001_initial.py', 'apps/core/management/__init__.py',
        'config/wsgi.py', 'apps/core/models.py', 'apps/core/views.py', 'apps/reproduction/services.py',
        'apps/core/migrations/0001_initial.py', 'apps/accounts/models.py',
        'apps/accounts/migrations/0001_initial.py', 'apps/core/management/__init__.py',
        'apps/storage/services.py', 'apps/storage/backends.py', 'apps/storage/images.py',
    )

    def test_el_material_de_ensayo_queda_fuera_de_la_imagen(self):
        for ruta in self.FUERA_DE_LA_IMAGEN:
            with self.subTest(ruta=ruta):
                self.assertTrue(excluido_de_la_imagen(ruta), f'{ruta} entraría en la imagen.')

    def test_el_codigo_de_la_api_si_entra_en_la_imagen(self):
        for ruta in self.DENTRO_DE_LA_IMAGEN:
            with self.subTest(ruta=ruta):
                self.assertFalse(excluido_de_la_imagen(ruta), f'{ruta} quedaría fuera de la imagen.')
