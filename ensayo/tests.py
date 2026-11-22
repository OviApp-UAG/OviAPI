"""Pruebas del ensayo de concurrencia que corren con la configuración normal (`manage.py test`).

Comprueban que el ensayo queda fuera de config.settings, que settings_ensayo se niega a
cargarse fuera de una base de ensayo, la autenticación de ensayo, las rutas de ensayo sobre
los servicios reales y la lógica que decide «pasó/falló/pendiente» con defectos sembrados.
La ejecución concurrente real es tools/ensayo_concurrencia.py.
"""

import importlib.util
import os
import sys
import uuid
from pathlib import Path
from unittest import mock

import config
import config.settings
from django.conf import settings
from django.core.exceptions import ImproperlyConfigured
from django.test import SimpleTestCase, TestCase, override_settings
from django.urls import URLPattern, URLResolver, Resolver404, resolve
from rest_framework.exceptions import AuthenticationFailed
from rest_framework.request import Request
from rest_framework.test import APIClient, APIRequestFactory

from config.urls import urlpatterns as rutas_normales
from core.tests import APIAssertions

from . import datos as D
from . import evaluacion as E
from .autenticacion import AutenticacionEnsayo
from .salvaguardas import verificar_entorno_ensayo

RAIZ = Path(__file__).resolve().parent.parent
RUTAS_ENSAYO = (
    '/api/ensayo/identidad/', '/api/ensayo/partos/', f'/api/ensayo/animales/{D.ANIMAL_VERSION_A}/',
    '/api/ensayo/conteos/', '/api/ensayo/configuracion/', '/api/ensayo/canario/identidad-global/',
    '/api/ensayo/canario/alta-unica/',
)


def cargar_modulo(nombre, ruta):
    spec = importlib.util.spec_from_file_location(nombre, ruta)
    modulo = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(modulo)
    return modulo


def vistas(patrones):
    for patron in patrones:
        if isinstance(patron, URLResolver):
            yield from vistas(patron.url_patterns)
        elif isinstance(patron, URLPattern):
            yield getattr(patron.callback, 'view_class', None) or getattr(patron.callback, 'cls', None)


class ConfiguracionNormalSinEnsayoTests(SimpleTestCase):
    def test_config_settings_no_instala_la_app_ni_sus_rutas(self):
        self.assertNotIn('ensayo', settings.INSTALLED_APPS)
        self.assertEqual(settings.ROOT_URLCONF, 'config.urls')
        self.assertFalse(hasattr(settings, 'OVIAPI_ENSAYO_ACTIVO'))
        for ruta in RUTAS_ENSAYO:
            with self.subTest(ruta=ruta):
                with self.assertRaises(Resolver404):
                    resolve(ruta)
                self.assertEqual(self.client.get(ruta, HTTP_X_ENSAYO_CUENTA=D.CUENTA_A).status_code, 404)

    def test_la_autenticacion_de_ensayo_no_existe_fuera_de_settings_ensayo(self):
        ruta_clase = 'ensayo.autenticacion.AutenticacionEnsayo'
        self.assertNotIn(ruta_clase, settings.REST_FRAMEWORK.get('DEFAULT_AUTHENTICATION_CLASSES', []))
        for vista in vistas(rutas_normales):
            if vista is not None:
                self.assertNotIn(AutenticacionEnsayo, getattr(vista, 'authentication_classes', []) or [])


class SalvaguardasSettingsEnsayoTests(SimpleTestCase):
    ruta = Path(config.__file__).resolve().parent / 'settings_ensayo.py'

    def cargar(self, entorno, nombre_base):
        bases = {'default': {**config.settings.DATABASES['default'], 'NAME': nombre_base}}
        with mock.patch.dict(os.environ, entorno), mock.patch.object(config.settings, 'DATABASES', bases):
            if 'OVIAPI_ENSAYO' not in entorno:
                os.environ.pop('OVIAPI_ENSAYO', None)
            return cargar_modulo('settings_ensayo_prueba', self.ruta)

    def test_se_niega_sin_bandera(self):
        with self.assertRaisesMessage(ImproperlyConfigured, 'OVIAPI_ENSAYO=1'):
            self.cargar({}, 'oviapp_ensayo')
        with self.assertRaisesMessage(ImproperlyConfigured, 'OVIAPI_ENSAYO=1'):
            self.cargar({'OVIAPI_ENSAYO': 'true'}, 'oviapp_ensayo')

    def test_se_niega_si_la_base_no_termina_en_ensayo(self):
        for nombre in ('oviapp', 'oviapp_ensayo_real', '_ensayo', 'ensayo', ''):
            with self.subTest(nombre=nombre):
                with self.assertRaisesMessage(ImproperlyConfigured, '_ensayo'):
                    self.cargar({'OVIAPI_ENSAYO': '1'}, nombre)

    def test_con_bandera_y_base_de_ensayo_agrega_app_y_rutas(self):
        modulo = self.cargar({'OVIAPI_ENSAYO': '1'}, 'oviapp_ensayo')
        self.assertIn('ensayo', modulo.INSTALLED_APPS)
        self.assertEqual(modulo.ROOT_URLCONF, 'ensayo.urls_raiz')
        self.assertTrue(modulo.OVIAPI_ENSAYO_ACTIVO)
        self.assertEqual(modulo.DATABASES['default']['OPTIONS']['application_name'], 'oviapi-ensayo')
        # La configuración normal no se modifica al cargar la de ensayo.
        self.assertNotIn('ensayo', config.settings.INSTALLED_APPS)
        self.assertNotIn('application_name', config.settings.DATABASES['default'].get('OPTIONS', {}))

    def test_funcion_de_salvaguarda(self):
        verificar_entorno_ensayo({'OVIAPI_ENSAYO': '1'}, 'oviapp_ensayo')
        with self.assertRaises(ImproperlyConfigured):
            verificar_entorno_ensayo({'OVIAPI_ENSAYO': '1'}, None)


class AutenticacionEnsayoTests(TestCase):
    def setUp(self):
        from .sintetico import cargar_base_sintetica

        cargar_base_sintetica()
        self.factory = APIRequestFactory()

    def autenticar(self, **encabezados):
        return AutenticacionEnsayo().authenticate(Request(self.factory.get('/', **encabezados)))

    def test_bloqueada_sin_settings_ensayo(self):
        with self.assertRaises(AuthenticationFailed):
            self.autenticar(HTTP_X_ENSAYO_CUENTA=D.CUENTA_A)

    @override_settings(OVIAPI_ENSAYO_ACTIVO=True)
    def test_solo_acepta_cuentas_sinteticas(self):
        self.assertIsNone(self.autenticar())
        cuenta, _ = self.autenticar(HTTP_X_ENSAYO_CUENTA=D.CUENTA_B)
        self.assertEqual(cuenta.username, D.CUENTA_B)
        self.assertFalse(cuenta.has_usable_password())
        from django.contrib.auth import get_user_model

        get_user_model().objects.create_user(username='cuenta-no-sintetica')
        for nombre in ('cuenta-no-sintetica', 'admin', 'qa-ensayo-us-x'):
            with self.subTest(nombre=nombre), self.assertRaises(AuthenticationFailed):
                self.autenticar(HTTP_X_ENSAYO_CUENTA=nombre)


@override_settings(ROOT_URLCONF='ensayo.urls_raiz', OVIAPI_ENSAYO_ACTIVO=True)
class RutasEnsayoTests(APIAssertions, TestCase):
    """Las rutas de ensayo en un solo hilo; la concurrencia la ejerce el conductor."""

    def setUp(self):
        from .sintetico import cargar_base_sintetica

        cargar_base_sintetica()
        self.api = APIClient()

    def pedir(self, metodo, ruta, cuenta, datos=None):
        return getattr(self.api, metodo)(ruta, datos, format='json', HTTP_X_ENSAYO_CUENTA=cuenta)

    def test_identidad_por_peticion_y_sin_cuenta_401(self):
        respuesta = self.api.get('/api/ensayo/identidad/', {'rancho': D.RANCHO_B, 'marca': 'm1'},
                                 HTTP_X_ENSAYO_CUENTA=D.CUENTA_A)
        self.assertEqual(respuesta.status_code, 200)
        datos = respuesta.json()['data']
        self.assertEqual((datos['cuenta_inicio'], datos['cuenta_final'], datos['cuenta_bd']), (D.CUENTA_A,) * 3)
        self.assertEqual(datos['rancho_inicio'], D.RANCHO_B)
        self.assertIs(datos['rancho_vinculado'], False)
        self.assertEqual(datos['request_id_inicio'], respuesta['X-Request-ID'])
        self.assert_api_error(self.api.get('/api/ensayo/identidad/'), 401, 'AUTHENTICATION_REQUIRED')
        self.assert_api_error(
            self.api.get('/api/ensayo/identidad/', {'pausa_ms': 5000}, HTTP_X_ENSAYO_CUENTA=D.CUENTA_A),
            400, 'VALIDATION_ERROR',
        )

    def cuerpo(self, madre=D.MADRE_IDEMPOTENCIA_A, rancho=D.RANCHO_A, peso='3.50'):
        return {
            'operation_id': D.OPERACION_A06, 'device_id': D.DISPOSITIVO_A06, 'mother_id': madre,
            'ranch_id': rancho, 'effective_date': '2026-11-10', 'registration_kind': 'HISTORICAL',
            'reason': 'Gestación previa no documentada en el ensayo',
            'offspring': [
                {**D.CRIAS_A06[0], 'birth_weight': peso, 'breed_code': 'PELIBUEY', 'birth_condition': 'LIVE'},
                {**D.CRIAS_A06[1], 'breed_code': 'PELIBUEY', 'birth_condition': 'LIVE'},
            ],
        }

    def test_parto_reenviado_y_con_otro_contenido(self):
        primera = self.pedir('post', '/api/ensayo/partos/', D.CUENTA_W, self.cuerpo())
        segunda = self.pedir('post', '/api/ensayo/partos/', D.CUENTA_W, self.cuerpo())
        self.assertEqual((primera.status_code, segunda.status_code), (200, 200))
        self.assertEqual(primera.json()['data'], segunda.json()['data'])
        self.assertEqual(len(primera.json()['data']['crias']), 2)
        self.assertNotEqual(primera['X-Request-ID'], segunda['X-Request-ID'])
        self.assert_api_error(
            self.pedir('post', '/api/ensayo/partos/', D.CUENTA_W, self.cuerpo(peso='3.60')),
            409, 'IDEMPOTENCY_CONFLICT',
        )

    def test_madre_de_otro_rancho_es_404(self):
        self.assert_api_error(
            self.pedir('post', '/api/ensayo/partos/', D.CUENTA_A, self.cuerpo(D.MADRE_IDEMPOTENCIA_B, D.RANCHO_B)),
            404, 'NOT_FOUND',
        )
        self.assert_api_error(
            self.pedir('get', f'/api/ensayo/animales/{D.ANIMAL_VERSION_A}/', D.CUENTA_B), 404, 'NOT_FOUND',
        )

    def test_edicion_con_version_vieja_es_409(self):
        ruta = f'/api/ensayo/animales/{D.ANIMAL_VERSION_A}/'
        ok = self.pedir('patch', ruta, D.CUENTA_A, {'base_version': 1, 'observations': 'Primera edición'})
        self.assertEqual(ok.json()['data']['version'], 2)
        self.assert_api_error(
            self.pedir('patch', ruta, D.CUENTA_W, {'base_version': 1, 'color_code': 'NEGRO'}),
            409, 'VERSION_CONFLICT',
        )
        self.assertEqual(self.pedir('get', ruta, D.CUENTA_W).json()['data']['color_code'], 'BLANCO')


# ------------------------------------------------------------------ lógica de decisión


def resp(estado=200, datos=None, codigo=None, rid=None, meta_rid=None):
    rid = rid or str(uuid.uuid4())
    if codigo:
        cuerpo = {'success': False, 'error': {'code': codigo, 'message': 'x', 'details': []},
                  'meta': {'request_id': meta_rid or rid}}
    else:
        cuerpo = {'success': True, 'data': datos, 'meta': {'request_id': meta_rid or rid}}
    return {'estado_http': estado, 'x_request_id': rid, 'cuerpo': cuerpo, 'error': None}


def identidad(solicitud, rid=None, **cambios):
    rid = rid or str(uuid.uuid4())
    datos = {
        'marca': solicitud['marca'], 'cuenta_inicio': solicitud['cuenta'], 'cuenta_final': solicitud['cuenta'],
        'cuenta_bd': solicitud['cuenta'], 'rancho_inicio': solicitud['rancho'], 'rancho_final': solicitud['rancho'],
        'rancho_vinculado': solicitud['vinculado'], 'request_id_inicio': rid, 'request_id_final': rid,
        'pid': 10, 'hilo': 1, 'backend_pid_inicio': 500, 'backend_pid_final': 500, 't_inicio': 0.0, 't_fin': 1.0,
    }
    datos.update(cambios)
    return resp(200, datos, rid=rid)


SOL_A = {'cuenta': D.CUENTA_A, 'rancho': D.RANCHO_A, 'vinculado': True, 'marca': 'a'}
SOL_B = {'cuenta': D.CUENTA_B, 'rancho': D.RANCHO_B, 'vinculado': True, 'marca': 'b'}


class EvaluacionIdentidadTests(SimpleTestCase):
    def limpio(self):
        return [
            (SOL_A, identidad(SOL_A, backend_pid_inicio=1, backend_pid_final=1, hilo=1)),
            (SOL_B, identidad(SOL_B, backend_pid_inicio=2, backend_pid_final=2, hilo=2)),
        ]

    def test_sin_mezclas_pasa(self):
        self.assertEqual(E.evaluar_identidad(self.limpio()).estado, E.PASO)

    def test_detecta_cuenta_rancho_y_marca_de_otra_peticion(self):
        for cambios, texto in (
            ({'cuenta_final': D.CUENTA_B}, 'mezcla de cuenta'),
            ({'cuenta_bd': D.CUENTA_B}, 'mezcla de cuenta'),
            ({'rancho_final': D.RANCHO_B}, 'mezcla de rancho'),
            ({'marca': 'b'}, 'de otra petición'),
            ({'rancho_vinculado': False}, 'rancho_vinculado'),
            ({'backend_pid_final': 999}, 'cambió a mitad'),
        ):
            with self.subTest(cambios=cambios):
                pares = self.limpio()
                pares[0] = (SOL_A, identidad(SOL_A, **{'backend_pid_inicio': 1, 'backend_pid_final': 1, **cambios}))
                resultado = E.evaluar_identidad(pares)
                self.assertEqual(resultado.estado, E.FALLO)
                self.assertTrue(any(texto in d for d in resultado.defectos), resultado.defectos)

    def test_detecta_request_id_repetido_o_distinto_del_encabezado(self):
        repetido = [(SOL_A, identidad(SOL_A, rid='r1', hilo=1)), (SOL_B, identidad(SOL_B, rid='r1', hilo=2, backend_pid_inicio=7, backend_pid_final=7))]
        self.assertTrue(any('repetido' in d for d in E.evaluar_identidad(repetido).defectos))
        respuesta = identidad(SOL_A)
        respuesta['x_request_id'] = 'otro'
        self.assertEqual(E.evaluar_identidad([(SOL_A, respuesta)]).estado, E.FALLO)

    def test_detecta_conexion_compartida_solo_si_se_solapa(self):
        base = {'pid': 1, 'backend_pid_inicio': 77}
        solapadas = [{**base, 'hilo': 1, 't_inicio': 0.0, 't_fin': 1.0}, {**base, 'hilo': 2, 't_inicio': 0.5, 't_fin': 1.5}]
        sucesivas = [{**base, 'hilo': 1, 't_inicio': 0.0, 't_fin': 1.0}, {**base, 'hilo': 2, 't_inicio': 1.1, 't_fin': 2.0}]
        self.assertEqual(len(E.defectos_conexion_compartida(solapadas)), 1)
        self.assertEqual(E.defectos_conexion_compartida(sucesivas), [])

    def test_reparto(self):
        dos_por_dos = [{'pid': p, 'hilo': h} for p in (1, 2) for h in (1, 2)]
        un_proceso = [{'pid': 1, 'hilo': h} for h in (1, 2, 3)]
        self.assertEqual(E.evaluar_reparto(dos_por_dos, E.MODO_GTHREAD).estado, E.PASO)
        self.assertEqual(E.evaluar_reparto(un_proceso, E.MODO_GTHREAD).estado, E.FALLO)
        self.assertEqual(E.evaluar_reparto([{'pid': 1, 'hilo': 1}, {'pid': 2, 'hilo': 1}], E.MODO_GTHREAD).estado, E.FALLO)
        self.assertEqual(E.evaluar_reparto(dos_por_dos, E.MODO_HILOS).estado, E.NO_EJECUTADA)

    def test_conexiones(self):
        self.assertEqual(E.evaluar_conexiones([2, 4], 1, 4, 1).estado, E.PASO)
        self.assertEqual(E.evaluar_conexiones([2, 5], 1, 4, 1).estado, E.FALLO)
        self.assertEqual(E.evaluar_conexiones([2], 3, 4, 1).estado, E.FALLO)
        self.assertEqual(E.evaluar_conexiones([], 1, 4, 1).estado, E.FALLO)


class EvaluacionIntegridadTests(SimpleTestCase):
    acuse = {'parto_id': 'p1', 'parto_version': 1, 'operation_id': 'o', 'operacion_estado': 'CONFIRMED',
             'crias': [{'animal_id': 'c1'}, {'animal_id': 'c2'}]}
    conteos = {'partos_madre': 1, 'crias_madre': 2}

    def test_idempotencia(self):
        bien = [[resp(200, dict(self.acuse)) for _ in range(3)]]
        self.assertEqual(E.evaluar_idempotencia(bien, self.conteos, self.conteos).estado, E.PASO)
        otro_parto = [[resp(200, dict(self.acuse)), resp(200, {**self.acuse, 'parto_id': 'p2'})]]
        self.assertEqual(E.evaluar_idempotencia(otro_parto, self.conteos, self.conteos).estado, E.FALLO)
        duplicado = E.evaluar_idempotencia(bien, {'partos_madre': 2, 'crias_madre': 4}, self.conteos)
        self.assertEqual(duplicado.estado, E.FALLO)
        con_error = [[resp(200, dict(self.acuse)), resp(500, codigo='INTERNAL_ERROR')]]
        self.assertEqual(E.evaluar_idempotencia(con_error, self.conteos, self.conteos).estado, E.FALLO)
        una_cria = [[resp(200, {**self.acuse, 'crias': [{'animal_id': 'c1'}]})]]
        self.assertEqual(E.evaluar_idempotencia(una_cria, self.conteos, self.conteos).estado, E.FALLO)

    def test_conflicto_y_rollback(self):
        conflictos = [resp(409, codigo='IDEMPOTENCY_CONFLICT') for _ in range(3)]
        self.assertEqual(E.evaluar_conflicto_idempotencia(conflictos, {'a': 1}, {'a': 1}).estado, E.PASO)
        self.assertEqual(E.evaluar_conflicto_idempotencia(conflictos, {'a': 1}, {'a': 2}).estado, E.FALLO)
        self.assertEqual(E.evaluar_conflicto_idempotencia([resp(200, {})], {}, {}).estado, E.FALLO)
        cero = {'operaciones_con_id': 0, 'partos_madre': 0, 'crias_madre': 0}
        rechazos = [resp(400, codigo='VALIDATION_ERROR')]
        self.assertEqual(E.evaluar_rollback(rechazos, {'a': 1}, {'a': 1}, cero).estado, E.PASO)
        self.assertEqual(E.evaluar_rollback(rechazos, {'a': 1}, {'a': 2}, cero).estado, E.FALLO)
        self.assertEqual(E.evaluar_rollback(rechazos, {}, {}, {**cero, 'partos_madre': 1}).estado, E.FALLO)

    def test_version(self):
        valores = ['v0', 'v1', 'v2']
        una = [resp(409, codigo='VERSION_CONFLICT'), resp(200, {}), resp(409, codigo='VERSION_CONFLICT')]
        self.assertEqual(E.evaluar_version(una, valores, 1, {'version': 2, 'observations': 'v1'}).estado, E.PASO)
        self.assertEqual(E.evaluar_version(una, valores, 1, {'version': 2, 'observations': 'v2'}).estado, E.FALLO)
        dos = [resp(200, {}), resp(200, {}), resp(409, codigo='VERSION_CONFLICT')]
        self.assertEqual(E.evaluar_version(dos, valores, 1, {'version': 3, 'observations': 'v1'}).estado, E.FALLO)
        mal_codigo = [resp(200, {}), resp(409, codigo='CONFLICT'), resp(409, codigo='VERSION_CONFLICT')]
        self.assertEqual(E.evaluar_version(mal_codigo, valores, 1, {'version': 2, 'observations': 'v0'}).estado, E.FALLO)

    def test_unicidad(self):
        una = [resp(200, {}), resp(409, codigo='ANIMAL_FOLIO_CONFLICT')]
        self.assertEqual(E.evaluar_unicidad(una, 1).estado, E.PASO)
        self.assertEqual(E.evaluar_unicidad(una, 2).estado, E.FALLO)
        self.assertEqual(E.evaluar_unicidad([resp(200, {}), resp(200, {})], 2).estado, E.FALLO)
        self.assertEqual(E.evaluar_unicidad([resp(200, {}), resp(500, codigo='INTERNAL_ERROR')], 1).estado, E.FALLO)


class EvaluacionCanariosYSalidaTests(SimpleTestCase):
    def test_canario_identidad_debe_mostrar_su_defecto(self):
        sin_mezcla = [(SOL_A, resp(200, {'cuenta': D.CUENTA_A})), (SOL_B, resp(200, {'cuenta': D.CUENTA_B}))]
        perdido = E.evaluar_canario_identidad(sin_mezcla)
        self.assertEqual(perdido.estado, E.FALLO)
        self.assertIn('perdió capacidad de detección', perdido.defectos[0])
        self.assertEqual(E.codigo_salida([perdido]), 1)
        con_mezcla = [(SOL_A, resp(200, {'cuenta': D.CUENTA_B})), (SOL_B, resp(200, {'cuenta': D.CUENTA_B}))]
        self.assertEqual(E.evaluar_canario_identidad(con_mezcla).estado, E.PASO)

    def test_canario_candado_exige_duplicado_entre_procesos(self):
        self.assertEqual(E.evaluar_canario_candado({'k': (1, [1])}, E.MODO_GTHREAD).estado, E.FALLO)
        self.assertEqual(E.evaluar_canario_candado({'k': (2, [1, 1])}, E.MODO_GTHREAD).estado, E.FALLO)
        self.assertEqual(E.evaluar_canario_candado({'k': (2, [1, 2])}, E.MODO_GTHREAD).estado, E.PASO)
        self.assertEqual(E.evaluar_canario_candado({'k': (1, [1])}, E.MODO_HILOS).estado, E.NO_EJECUTADA)
        # Un duplicado dentro de un solo proceso significa que el propio canario está roto.
        self.assertEqual(E.evaluar_canario_candado({'k': (2, [1])}, E.MODO_HILOS).estado, E.FALLO)

    def test_codigo_de_salida(self):
        pendiente = E.pendiente('x', 'X', ['A-03'], 'falta endpoint')
        no_ejecutada = E.evaluar_reparto([], E.MODO_HILOS)
        self.assertEqual(E.codigo_salida([pendiente, no_ejecutada]), 0)
        self.assertEqual(pendiente.estado, E.PENDIENTE)
        self.assertEqual(E.codigo_salida([pendiente, E.evaluar_unicidad([], 0)]), 1)


class ConductorTests(SimpleTestCase):
    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.conductor = cargar_modulo('ensayo_concurrencia_prueba', RAIZ / 'tools' / 'ensayo_concurrencia.py')

    def test_argumentos_incorrectos_salen_con_64(self):
        for argv in ([], ['--servidor', 'sync'], ['--otro'], ['--servidor']):
            with self.subTest(argv=argv), mock.patch.object(sys, 'stderr'):
                with self.assertRaises(SystemExit) as salida:
                    self.conductor.leer_argumentos(argv)
                self.assertEqual(salida.exception.code, 64)

    def test_gthread_en_windows_sale_con_2_sin_tocar_la_base(self):
        with mock.patch.object(self.conductor, 'es_windows', return_value=True), \
                mock.patch.object(self.conductor, 'recrear_base') as recrear, \
                mock.patch.object(sys, 'stderr'):
            self.assertEqual(self.conductor.main(['--servidor', 'gthread']), 2)
        recrear.assert_not_called()

    def test_solo_opera_sobre_bases_de_ensayo(self):
        with self.assertRaises(self.conductor.EntornoNoDisponible):
            self.conductor._exigir_base_ensayo('oviapp')
        with mock.patch.dict(os.environ, {'DB_NAME': 'oviapp'}):
            self.assertEqual(self.conductor.leer_conexion()['base_ensayo'], 'oviapp_ensayo')
        with mock.patch.dict(os.environ, {'DB_NAME': 'ovi; DROP'}), self.assertRaises(self.conductor.EntornoNoDisponible):
            self.conductor.leer_conexion()

    def test_comando_gthread_es_el_perfil_2x2(self):
        comando = self.conductor.comando_servidor('gthread', 8123)
        texto = ' '.join(comando)
        for parte in ('config.wsgi:application', '--worker-class gthread', '--workers 2', '--threads 2', '--bind 127.0.0.1:8123'):
            self.assertIn(parte, texto)

    def test_la_evidencia_no_contiene_secretos(self):
        entorno = self.conductor.entorno_hijo({'base_ensayo': 'oviapp_ensayo'})
        self.assertTrue(entorno['DJANGO_SECRET_KEY'].startswith('ensayo-'))
        self.assertEqual(entorno['DJANGO_SETTINGS_MODULE'], 'config.settings_ensayo')
        ensayo = self.conductor.Ensayo('hilos', cliente=None)
        ensayo.resultados.append(E.pendiente('a03', 'A-03', ['A-03'], 'falta endpoint'))
        from datetime import datetime

        ahora = datetime.now(self.conductor.ZONA)
        conf = {'base_ensayo': 'oviapp_ensayo', 'password': 'secreto-que-no-debe-aparecer', 'user': 'u'}
        evidencia = self.conductor.armar_evidencia('hilos', conf, ['python', '-m', 'x'], ensayo, ahora, ahora, None, 0)
        texto = self.conductor.markdown(evidencia) + repr(evidencia)
        self.assertNotIn('secreto-que-no-debe-aparecer', texto)
        self.assertNotIn(entorno['DJANGO_SECRET_KEY'], texto)
        self.assertIn('NO acredita Gunicorn gthread', texto)
        self.assertEqual(evidencia['pendientes'][0]['clave'], 'a03')
