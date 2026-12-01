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
from apps.core.tests import APIAssertions

from . import datos as D
from . import evaluacion as E
from .autenticacion import AutenticacionEnsayo
from .salvaguardas import verificar_entorno_ensayo

RAIZ = Path(__file__).resolve().parent.parent
RUTAS_ENSAYO = (
    '/api/ensayo/identidad/', '/api/ensayo/partos/', f'/api/ensayo/animales/{D.ANIMAL_VERSION_A}/',
    '/api/ensayo/conteos/', '/api/ensayo/configuracion/', '/api/ensayo/canario/identidad-global/',
    '/api/ensayo/canario/alta-unica/', '/api/ensayo/verificacion/', '/api/ensayo/auditoria/inmutable/',
)
CLASE_AUTH_VERIFICACION = 'ensayo.autenticacion.AutenticacionEnsayoVerificacion'
CLASE_AUTH_PARTOS = 'ensayo.autenticacion.AutenticacionEnsayoPartos'
CLASE_AUTH_AFILIACION = 'ensayo.autenticacion.AutenticacionEnsayoAfiliacion'
MIDDLEWARE_ENSAYO = 'ensayo.middleware.ProcesoEnsayoMiddleware'
ENTREGA_ENSAYO = 'ensayo.entrega.EntregaEnsayo'
RUTA_TELEFONO = '/api/v1/auth/phone-verifications/'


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
        clases = settings.REST_FRAMEWORK.get('DEFAULT_AUTHENTICATION_CLASSES', [])
        for ruta_clase in ('ensayo.autenticacion.AutenticacionEnsayo', CLASE_AUTH_VERIFICACION, CLASE_AUTH_PARTOS, CLASE_AUTH_AFILIACION):
            self.assertNotIn(ruta_clase, clases)
        self.assertFalse(any(c.startswith('ensayo.') for c in clases))
        for vista in vistas(rutas_normales):
            if vista is not None:
                for clase in getattr(vista, 'authentication_classes', []) or []:
                    self.assertFalse(issubclass(clase, AutenticacionEnsayo), vista)

    def test_ni_middleware_ni_entrega_de_ensayo_en_la_configuracion_normal(self):
        self.assertFalse(any(m.startswith('ensayo.') for m in settings.MIDDLEWARE))
        self.assertFalse(settings.VERIFICATION_DELIVERY_BACKEND.startswith('ensayo.'))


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

    def test_solo_settings_ensayo_agrega_la_autenticacion_y_el_middleware_de_api005(self):
        modulo = self.cargar({'OVIAPI_ENSAYO': '1'}, 'oviapp_ensayo')
        clases = modulo.REST_FRAMEWORK['DEFAULT_AUTHENTICATION_CLASSES']
        # La sesión sigue primero; la de ensayo se agrega al final.
        self.assertEqual(clases, [*config.settings.REST_FRAMEWORK['DEFAULT_AUTHENTICATION_CLASSES'],
                                  CLASE_AUTH_VERIFICACION, CLASE_AUTH_PARTOS, CLASE_AUTH_AFILIACION])
        self.assertEqual(modulo.MIDDLEWARE[0], MIDDLEWARE_ENSAYO)
        self.assertEqual(modulo.MIDDLEWARE[1:], list(config.settings.MIDDLEWARE))
        self.assertNotIn(CLASE_AUTH_VERIFICACION, config.settings.REST_FRAMEWORK['DEFAULT_AUTHENTICATION_CLASSES'])
        self.assertNotIn(MIDDLEWARE_ENSAYO, config.settings.MIDDLEWARE)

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


def rest_framework_de_ensayo():
    return {
        **config.settings.REST_FRAMEWORK,
        'DEFAULT_AUTHENTICATION_CLASSES': [
            *config.settings.REST_FRAMEWORK['DEFAULT_AUTHENTICATION_CLASSES'], CLASE_AUTH_VERIFICACION,
            CLASE_AUTH_AFILIACION, CLASE_AUTH_PARTOS,
        ],
    }


@override_settings(VERIFICATION_DELIVERY_BACKEND='apps.accounts.delivery.EntregaNoDisponible')
class RutasVerificacionConConfiguracionNormalTests(APIAssertions, TestCase):
    """Con config.settings, el encabezado de ensayo no autentica las rutas reales de API-005."""

    def setUp(self):
        from .sintetico import cargar_base_sintetica

        cargar_base_sintetica()

    def test_el_encabezado_de_ensayo_no_autentica(self):
        from apps.accounts.models import DesafioVerificacion

        cuerpo = {'telefono': D.CUENTAS_VERIFICACION[D.VF_INTERVALO]['telefono']}
        for activo in (False, True):
            with self.subTest(OVIAPI_ENSAYO_ACTIVO=activo), override_settings(OVIAPI_ENSAYO_ACTIVO=activo):
                respuesta = self.client.post(RUTA_TELEFONO, cuerpo, content_type='application/json',
                                             HTTP_X_ENSAYO_CUENTA=D.VF_INTERVALO)
                self.assertIn(respuesta.status_code, (401, 403))
        self.assertFalse(DesafioVerificacion.objects.exists())


@override_settings(OVIAPI_ENSAYO_ACTIVO=True, REST_FRAMEWORK=rest_framework_de_ensayo(),
                   VERIFICATION_DELIVERY_BACKEND='apps.accounts.delivery.EntregaNoDisponible')
class AutenticacionEnsayoVerificacionTests(APIAssertions, TestCase):
    """La clase que settings_ensayo agrega solo actúa en las tres rutas de verificación."""

    def setUp(self):
        from rest_framework.authentication import SessionAuthentication

        from apps.accounts.views import AuthAPIView

        from .autenticacion import AutenticacionEnsayoVerificacion
        from .sintetico import cargar_base_sintetica

        cargar_base_sintetica()
        self.factory = APIRequestFactory()
        # DRF fija authentication_classes al importar las vistas; con settings_ensayo eso ocurre
        # después de cargar su REST_FRAMEWORK. Aquí se reproduce ese resultado.
        parche = mock.patch.object(AuthAPIView, 'authentication_classes',
                                   [SessionAuthentication, AutenticacionEnsayoVerificacion])
        parche.start()
        self.addCleanup(parche.stop)

    def pedir_telefono(self, cuenta=None):
        encabezados = {'HTTP_X_ENSAYO_CUENTA': cuenta} if cuenta else {}
        return self.client.post(
            RUTA_TELEFONO, {'telefono': D.CUENTAS_VERIFICACION[D.VF_INTERVALO]['telefono']},
            content_type='application/json', **encabezados,
        )

    def test_autentica_la_cuenta_de_verificacion_en_la_ruta_real(self):
        # Sin proveedor (configuración normal de entrega) la ruta responde 503: llegó a la vista.
        self.assert_api_error(self.pedir_telefono(D.VF_INTERVALO), 503, 'SERVICE_UNAVAILABLE')
        self.assertEqual(self.pedir_telefono()['Cache-Control'], 'no-store')
        self.assertEqual(self.pedir_telefono().status_code, 403)

    def test_rechaza_cuentas_que_no_son_de_verificacion(self):
        from django.contrib.auth import get_user_model

        get_user_model().objects.create_user(username='otra-cuenta', phone='+523312000001')
        for cuenta in (D.CUENTA_A, 'otra-cuenta', 'qa-ensayo-vf-99'):
            with self.subTest(cuenta=cuenta):
                self.assertEqual(self.pedir_telefono(cuenta).status_code, 403)

    def test_no_actua_fuera_de_las_rutas_de_verificacion(self):
        from .autenticacion import AutenticacionEnsayoVerificacion

        for ruta in ('/api/v1/auth/register/', '/api/v1/health/', '/api/health/'):
            with self.subTest(ruta=ruta):
                peticion = self.factory.post(ruta, HTTP_X_ENSAYO_CUENTA=D.VF_INTERVALO)
                peticion.resolver_match = resolve(ruta)
                self.assertIsNone(AutenticacionEnsayoVerificacion().authenticate(Request(peticion)))
        sin_ruta = self.factory.post(RUTA_TELEFONO, HTTP_X_ENSAYO_CUENTA=D.VF_INTERVALO)
        self.assertIsNone(AutenticacionEnsayoVerificacion().authenticate(Request(sin_ruta)))
        con_ruta = self.factory.post(RUTA_TELEFONO, HTTP_X_ENSAYO_CUENTA=D.VF_INTERVALO)
        con_ruta.resolver_match = resolve(RUTA_TELEFONO)
        cuenta, _ = AutenticacionEnsayoVerificacion().authenticate(Request(con_ruta))
        self.assertEqual(cuenta.username, D.VF_INTERVALO)

    @override_settings(OVIAPI_ENSAYO_ACTIVO=False)
    def test_bloqueada_sin_settings_ensayo(self):
        self.assertEqual(self.pedir_telefono(D.VF_INTERVALO).status_code, 403)


class EntregaEnsayoTests(APIAssertions, TestCase):
    """La entrega de ensayo se niega a funcionar fuera de config.settings_ensayo."""

    def test_no_disponible_con_la_configuracion_normal(self):
        from apps.accounts.delivery import DeliveryUnavailable

        from .entrega import EntregaEnsayo

        for activo in (False, True):  # Aun con la bandera: la app no está instalada y la base no es *_ensayo.
            with self.subTest(OVIAPI_ENSAYO_ACTIVO=activo), override_settings(OVIAPI_ENSAYO_ACTIVO=activo):
                self.assertFalse(EntregaEnsayo().available())
                with self.assertRaises(DeliveryUnavailable), self.assertLogs('ensayo.entrega', 'ERROR') as bitacora:
                    EntregaEnsayo().send(channel='PHONE', destination='+523312000001', code='123456')
                self.assertNotIn('123456', ' '.join(bitacora.output))
                self.assertNotIn('+523312000001', ' '.join(bitacora.output))

    def test_la_bandera_la_app_y_la_base_son_obligatorias(self):
        from . import entrega

        with mock.patch.object(entrega.apps, 'is_installed', return_value=True), \
                mock.patch.dict(entrega.connection.settings_dict, {'NAME': 'oviapp_ensayo'}):
            with override_settings(OVIAPI_ENSAYO_ACTIVO=True):
                self.assertTrue(entrega.entrega_de_ensayo_permitida())
            self.assertFalse(entrega.entrega_de_ensayo_permitida())
            with override_settings(OVIAPI_ENSAYO_ACTIVO=True), \
                    mock.patch.dict(entrega.connection.settings_dict, {'NAME': 'oviapp'}):
                self.assertFalse(entrega.entrega_de_ensayo_permitida())

    @override_settings(VERIFICATION_DELIVERY_BACKEND=ENTREGA_ENSAYO, OVIAPI_ENSAYO_ACTIVO=True)
    def test_configurada_por_error_en_la_ruta_real_responde_503_sin_desafio(self):
        from apps.accounts.models import DesafioVerificacion, User

        cuenta = User.objects.create_user(phone='+523312000001')
        api = APIClient()
        api.force_authenticate(cuenta)
        respuesta = api.post(RUTA_TELEFONO, {'telefono': '+523312000001'}, format='json')
        self.assert_api_error(respuesta, 503, 'SERVICE_UNAVAILABLE')
        self.assertFalse(DesafioVerificacion.objects.exists())


class MiddlewareEnsayoTests(SimpleTestCase):
    def test_se_niega_fuera_de_settings_ensayo(self):
        from .middleware import ProcesoEnsayoMiddleware

        with self.assertRaises(ImproperlyConfigured):
            ProcesoEnsayoMiddleware(lambda peticion: None)

    @override_settings(OVIAPI_ENSAYO_ACTIVO=True)
    def test_marca_proceso_e_hilo(self):
        from django.http import HttpResponse

        from .middleware import ProcesoEnsayoMiddleware

        respuesta = ProcesoEnsayoMiddleware(lambda peticion: HttpResponse('x'))(None)
        self.assertEqual(respuesta['X-Ensayo-Pid'], str(os.getpid()))
        self.assertTrue(respuesta['X-Ensayo-Hilo'].isdigit())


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

    def eventos(self, recurso):
        return self.pedir('get', f'/api/ensayo/conteos/?auditoria_recurso={recurso}', D.CUENTA_A).json()['data']['auditoria']

    def test_edicion_audita_una_vez_y_sin_cambio_no_audita(self):
        ruta = f'/api/ensayo/animales/{D.ANIMAL_VERSION_A}/'
        ok = self.pedir('patch', ruta, D.CUENTA_A, {'base_version': 1, 'observations': 'Primera edición'})
        self.pedir('patch', ruta, D.CUENTA_W, {'base_version': 1, 'observations': 'Perdedora'})
        self.pedir('patch', ruta, D.CUENTA_A, {'base_version': 2, 'observations': 'Primera edición'})
        eventos = self.eventos(D.ANIMAL_VERSION_A)
        self.assertEqual(len(eventos), 1)
        evento = eventos[0]
        self.assertEqual((evento['action'], evento['actor'], evento['before_version'], evento['after_version']),
                         ('UPDATE', D.CUENTA_A, 1, 2))
        self.assertEqual(evento['changes'], [{'field': 'observations', 'before': '', 'after': 'Primera edición'}])
        self.assertEqual(evento['request_id'], ok['X-Request-ID'])
        self.assertEqual((evento['scope'], evento['reason']), (f'ranch:{D.RANCHO_A}', ''))
        resultado = E.evaluar_auditoria_version(eventos, 1, '', 'Primera edición', D.CUENTA_A, 'observations')
        self.assertEqual(resultado.estado, E.PASO, resultado.defectos)

    def test_parto_audita_una_vez_y_la_ruta_de_inmutabilidad_no_cambia_nada(self):
        primera = self.pedir('post', '/api/ensayo/partos/', D.CUENTA_W, self.cuerpo()).json()['data']
        self.pedir('post', '/api/ensayo/partos/', D.CUENTA_W, self.cuerpo())
        eventos = self.eventos(primera['parto_id'])
        hecho = self.pedir(
            'get', f"/api/ensayo/conteos/?auditoria_recurso={primera['parto_id']}", D.CUENTA_A,
        ).json()['data']['parto']
        # Este cuerpo no lleva hora: debe quedar ausente en el parto y en su evento.
        self.assertEqual(hecho, {'effective_date': '2026-11-10', 'effective_time': None})
        self.assertEqual((eventos[0]['effective_date'], eventos[0]['effective_time']), ('2026-11-10', None))
        resultado = E.evaluar_auditoria_parto(
            eventos, primera['parto_id'], D.OPERACION_A06, D.CUENTA_W, self.cuerpo()['reason'],
            hecho=hecho, instante_esperado=None,
        )
        self.assertEqual(resultado.estado, E.PASO, resultado.defectos)
        respuesta = self.pedir('post', '/api/ensayo/auditoria/inmutable/', D.CUENTA_W, {'evento': eventos[0]['id']})
        self.assertEqual(respuesta.status_code, 200)
        normalizada = {'estado_http': 200, 'cuerpo': respuesta.json()}
        resultado = E.evaluar_auditoria_inmutable(normalizada, self.eventos(primera['parto_id']))
        self.assertEqual(resultado.estado, E.PASO, resultado.defectos)
        self.assertEqual(self.eventos(primera['parto_id']), eventos)
        # Otra cuenta de otro rancho no puede siquiera intentarlo sobre ese evento.
        self.assert_api_error(
            self.pedir('post', '/api/ensayo/auditoria/inmutable/', D.CUENTA_B, {'evento': eventos[0]['id']}),
            404, 'NOT_FOUND',
        )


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

    def test_auditoria_de_version(self):
        bien = {'action': 'UPDATE', 'actor_type': 'USER', 'actor': 'a', 'before_version': 1, 'after_version': 2,
                'changes': [{'field': 'observations', 'before': '', 'after': 'v1'}], 'reason': '',
                'request_id': 'r', 'scope': 'ranch:x'}

        def evaluar(eventos):
            return E.evaluar_auditoria_version(eventos, 1, '', 'v1', 'a', 'observations')

        self.assertEqual(evaluar([bien]).estado, E.PASO)
        for malos, texto in (
            ([bien, {**bien, 'before_version': 2, 'after_version': 3}], 'exactamente 1'),
            ([], 'exactamente 1'),
            ([{**bien, 'after_version': 3}], 'versiones'),
            ([{**bien, 'changes': [{'field': 'observations', 'before': '', 'after': 'v2'}]}], 'cambios'),
            ([{**bien, 'actor': 'b'}], 'actor'),
            ([{**bien, 'reason': 'Registro de edición'}], 'motivo'),
            ([{**bien, 'request_id': None}], 'request_id'),
        ):
            with self.subTest(texto=texto):
                resultado = evaluar(malos)
                self.assertEqual(resultado.estado, E.FALLO)
                self.assertTrue(any(texto in d for d in resultado.defectos), resultado.defectos)

    def test_auditoria_de_parto(self):
        instante = '2026-11-10T18:00:00Z'
        bien = {'action': 'BIRTH_CREATED', 'actor_type': 'USER', 'actor': 'w', 'resource_id': 'p',
                'before_version': None, 'after_version': 1, 'operation_id': 'o', 'reason': 'Motivo escrito',
                'effective_date': '2026-11-10', 'effective_time': instante}
        parto = {'effective_date': '2026-11-10', 'effective_time': instante}

        def evaluar(eventos, hecho=parto, esperado=instante):
            return E.evaluar_auditoria_parto(eventos, 'p', 'o', 'w', 'Motivo escrito', hecho=hecho, instante_esperado=esperado)

        self.assertEqual(evaluar([bien]).estado, E.PASO)
        for malos in ([bien, bien], [], [{**bien, 'operation_id': 'otra'}], [{**bien, 'reason': 'Registro de parto'}],
                      [{**bien, 'before_version': 1, 'after_version': 2}], [{**bien, 'actor': 'a'}]):
            with self.subTest(malos=malos):
                self.assertEqual(evaluar(malos).estado, E.FALLO)
        # Sin hora en los dos lados también es correcto: no se completa una hora desconocida.
        sin_hora = {**parto, 'effective_time': None}
        self.assertEqual(evaluar([{**bien, 'effective_time': None}], sin_hora, None).estado, E.PASO)
        casos = {
            'el evento perdió la hora del parto': ([{**bien, 'effective_time': None}], parto, instante),
            'el evento lleva una hora que el parto no tiene': ([bien], sin_hora, None),
            'otro instante': ([{**bien, 'effective_time': '2026-11-10T12:00:00Z'}], parto, instante),
            'otra fecha': ([{**bien, 'effective_date': '2026-11-11'}], parto, instante),
            'el parto no guardó la hora enviada': ([{**bien, 'effective_time': None}], sin_hora, instante),
            'evento sin el campo': ([{k: v for k, v in bien.items() if k != 'effective_time'}], sin_hora, None),
            'parto ilegible': ([bien], None, instante),
        }
        for nombre, (eventos, hecho, esperado) in casos.items():
            with self.subTest(caso=nombre):
                self.assertEqual(evaluar(eventos, hecho, esperado).estado, E.FALLO)

    def test_auditoria_inmutable(self):
        rechazo_sql = {'rechazado': True, 'sqlstate': '42501', 'disparador': True}
        intentos = {n: (rechazo_sql if n.startswith('sql_') else {'rechazado': True}) for n in E.INTENTOS_INMUTABLES}
        bien = resp(200, {'intentos': intentos, 'existe': True, 'intacta': True})
        self.assertEqual(E.evaluar_auditoria_inmutable(bien, [{}]).estado, E.PASO)
        aceptado = resp(200, {'intentos': {**intentos, 'sql_update': {'rechazado': False, 'filas': 1}},
                              'existe': True, 'intacta': False})
        self.assertEqual(E.evaluar_auditoria_inmutable(aceptado, [{}]).estado, E.FALLO)
        otro_error = resp(200, {'intentos': {**intentos, 'sql_delete': {'rechazado': True, 'sqlstate': '23503', 'disparador': False}},
                                'existe': True, 'intacta': True})
        self.assertEqual(E.evaluar_auditoria_inmutable(otro_error, [{}]).estado, E.FALLO)
        borrada = resp(200, {'intentos': intentos, 'existe': False, 'intacta': False})
        self.assertEqual(E.evaluar_auditoria_inmutable(borrada, []).estado, E.FALLO)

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

    def test_el_entorno_del_ensayo_no_depende_del_env_de_desarrollo(self):
        from apps.core.test_configuracion import variables_leidas_por_settings

        from apps.accounts.settings_checks import check_privacy_notice_version

        de_desarrollo = {
            'CONTACT_VERIFICATION_REQUIRED': 'false',
            'PRIVACY_NOTICE_VERSION': 'dev-provisional-0', 'VERIFICATION_DELIVERY_BACKEND': 'apps.accounts.delivery.EntregaConsola',
            'TRUSTED_PROXY_COUNT': '0', 'REGISTRATION_RATE_LIMIT_PER_HOUR': '99', 'DJANGO_DEBUG': 'true',
            'DB_NAME': 'oviapp', 'OVIAPI_OTRA': 'x', 'PYTHON_DOTENV_DISABLED': '0', 'OTRA_VARIABLE': 'se hereda',
        }
        conf = {'base_ensayo': 'oviapp_ensayo', 'host': 'h', 'port': '5433', 'user': 'u', 'password': 'p'}
        with mock.patch.dict(os.environ, de_desarrollo):
            entorno = self.conductor.entorno_hijo(conf)
        # Toda variable que lee config/settings.py queda fijada explícitamente por el conductor.
        faltantes = variables_leidas_por_settings() - set(self.conductor.ENTORNO_ENSAYO) - {
            'DJANGO_SECRET_KEY', 'DB_NAME', 'DB_HOST', 'DB_PORT', 'DB_USER', 'DB_PASSWORD',
        }
        self.assertEqual(faltantes, set(), 'Variables de settings.py que el ensayo heredaría del entorno.')
        for clave, valor in self.conductor.ENTORNO_ENSAYO.items():
            self.assertEqual(entorno[clave], valor, clave)
        self.assertEqual(entorno['PYTHON_DOTENV_DISABLED'], '1')
        self.assertEqual(entorno['PRIVACY_NOTICE_VERSION'], D.AVISO_ENSAYO)
        self.assertEqual(entorno['CONTACT_VERIFICATION_REQUIRED'], 'true')
        self.assertEqual(check_privacy_notice_version(entorno['PRIVACY_NOTICE_VERSION'], False), D.AVISO_ENSAYO)
        self.assertEqual(entorno['VERIFICATION_DELIVERY_BACKEND'], ENTREGA_ENSAYO)
        self.assertEqual(entorno['TRUSTED_PROXY_COUNT'], '1')
        self.assertEqual((entorno['DB_NAME'], entorno['DB_HOST'], entorno['DB_PORT'], entorno['DB_USER'], entorno['DB_PASSWORD']),
                         ('oviapp_ensayo', 'h', '5433', 'u', 'p'))
        self.assertNotIn('OVIAPI_OTRA', entorno)
        self.assertEqual(entorno['OTRA_VARIABLE'], 'se hereda')
        esperada = self.conductor.configuracion_api005_esperada()
        self.assertEqual(str(esperada['registration_rate_limit_per_hour']), entorno['REGISTRATION_RATE_LIMIT_PER_HOUR'])
        self.assertEqual(esperada['verification_delivery_backend'], entorno['VERIFICATION_DELIVERY_BACKEND'])

    def test_del_env_solo_toma_db_y_no_modifica_el_entorno(self):
        import tempfile

        with tempfile.TemporaryDirectory() as carpeta:
            Path(carpeta, '.env').write_text(
                'DB_NAME=desde_env\nDB_PASSWORD=clave-env\nPRIVACY_NOTICE_VERSION=dev-provisional-0\n'
                'VERIFICATION_DELIVERY_BACKEND=apps.accounts.delivery.EntregaConsola\n', encoding='utf-8',
            )
            limpio = {k: v for k, v in os.environ.items() if not k.startswith('DB_') and k != 'PYTHON_DOTENV_DISABLED'}
            with mock.patch.object(self.conductor, 'RAIZ', Path(carpeta)), mock.patch.dict(os.environ, limpio, clear=True):
                antes = dict(os.environ)
                self.assertEqual(self.conductor.conexion_de_env(), {'DB_NAME': 'desde_env', 'DB_PASSWORD': 'clave-env'})
                conf = self.conductor.leer_conexion()
                self.assertEqual(dict(os.environ), antes, 'leer_conexion no debe cargar el .env en el entorno.')
                self.assertEqual((conf['base_ensayo'], conf['password']), ('desde_env_ensayo', 'clave-env'))
                with mock.patch.dict(os.environ, {'DB_NAME': 'del_entorno'}):
                    self.assertEqual(self.conductor.leer_conexion()['base_ensayo'], 'del_entorno_ensayo')
                with mock.patch.dict(os.environ, {'PYTHON_DOTENV_DISABLED': '1'}):
                    self.assertEqual(self.conductor.conexion_de_env(), {})


# ------------------------------------------------------------------ API-005: lógica de decisión


def auth(estado=200, datos=None, codigo=None, rid=None, pid='1', no_store=True, retry_after=None, detalles=None):
    respuesta = resp(estado, datos, codigo, rid)
    if codigo and detalles is not None:
        respuesta['cuerpo']['error']['details'] = detalles
    respuesta['encabezados'] = {
        'cache_control': 'no-store' if no_store else None, 'pid': pid, 'hilo': '7',
        'retry_after': retry_after if retry_after is not None else ('60' if estado == 429 else None),
    }
    return respuesta


def alta(i, pid='1', **cambios):
    datos = {'id': f'id-{i}', 'version': 1, 'created_at': 'x', 'updated_at': 'x', 'nombre': f'n{i}',
             'telefono': '+523312000300', 'email': 'reg-mismo@example.invalid', 'phone_verified': False,
             'email_verified': False, 'memberships': []}
    datos.update(cambios)
    return auth(201, datos, pid=pid)


DESAFIO = {'challenge_id': 'c', 'status': 'PENDING', 'expires_at': 'x'}
LIMITADO = 'RATE_LIMITED'


class EvaluacionApi005Tests(SimpleTestCase):
    def test_registro_detecta_un_201_de_mas_sobre_el_limite(self):
        bien = [alta(i) for i in range(5)] + [auth(429, codigo=LIMITADO) for _ in range(7)]
        args = ('registro_limite_origen', 'x', ['RF-01'])
        self.assertEqual(E.evaluar_registro_limite(bien, 5, 5, *args).estado, E.PASO)
        de_mas = [alta(i) for i in range(6)] + [auth(429, codigo=LIMITADO) for _ in range(6)]
        resultado = E.evaluar_registro_limite(de_mas, 5, 6, *args)
        self.assertEqual(resultado.estado, E.FALLO)
        self.assertTrue(any('6 altas confirmadas' in d for d in resultado.defectos))
        self.assertEqual(E.evaluar_registro_limite(bien, 5, 6, *args).estado, E.FALLO)
        sin_retry = [alta(i) for i in range(5)] + [auth(429, codigo=LIMITADO, retry_after='')]
        self.assertTrue(any('Retry-After' in d for d in E.evaluar_registro_limite(sin_retry, 5, 5, *args).defectos))
        repetidos = [alta(0) for _ in range(5)]
        self.assertEqual(E.evaluar_registro_limite(repetidos, 5, 5, *args).estado, E.FALLO)
        con_500 = [alta(i) for i in range(5)] + [auth(500, codigo='INTERNAL_ERROR')]
        self.assertEqual(E.evaluar_registro_limite(con_500, 5, 5, *args).estado, E.FALLO)

    def test_registro_mismo_contacto(self):
        tel, correo = '+523312000300', 'reg-mismo@example.invalid'
        bien = [alta(i) for i in range(4)]
        self.assertEqual(E.evaluar_registro_mismo_contacto(bien, tel, correo, 4).estado, E.PASO)
        for respuestas, filas in (
            ([*bien[:3], auth(400, codigo='VALIDATION_ERROR')], 4),
            ([*bien[:3], alta(9, extra=1)], 4),                       # otra forma de respuesta
            ([*bien[:3], alta(0)], 4),                                # cuenta repetida
            ([*bien[:3], alta(9, phone_verified=True)], 4),
            (bien, 3),
        ):
            with self.subTest(respuestas=[E.describir(r) for r in respuestas], filas=filas):
                self.assertEqual(E.evaluar_registro_mismo_contacto(respuestas, tel, correo, filas).estado, E.FALLO)
        revela = [*bien[:3], auth(201, {**E.datos_de(alta(9)), 'nombre': 'El contacto ya existe'})]
        self.assertTrue(any('ya existe' in d for d in E.evaluar_registro_mismo_contacto(revela, tel, correo, 4).defectos))

    def test_solicitudes_limitadas(self):
        bien = [auth(202, DESAFIO)] + [auth(429, codigo=LIMITADO) for _ in range(7)]
        self.assertEqual(E.evaluar_solicitudes_limitadas(bien, 1, 'k', 'n', []).estado, E.PASO)
        dos = [auth(202, DESAFIO), auth(202, DESAFIO)] + [auth(429, codigo=LIMITADO) for _ in range(6)]
        self.assertEqual(E.evaluar_solicitudes_limitadas(dos, 1, 'k', 'n', []).estado, E.FALLO)
        con_codigo = [auth(202, {**DESAFIO, 'code': '123456'})]
        self.assertEqual(E.evaluar_solicitudes_limitadas(con_codigo, 1, 'k', 'n', []).estado, E.FALLO)
        otro_rechazo = [auth(202, DESAFIO), auth(409, codigo='STATE_CONFLICT')]
        self.assertEqual(E.evaluar_solicitudes_limitadas(otro_rechazo, 1, 'k', 'n', []).estado, E.FALLO)
        cinco = [auth(202, DESAFIO) for _ in range(5)] + [auth(429, codigo=LIMITADO) for _ in range(3)]
        self.assertEqual(E.evaluar_solicitudes_limitadas(cinco, 5, 'k', 'n', []).estado, E.PASO)

    def test_confirmacion_detecta_dos_200(self):
        antes = {'version': 1, 'phone_verified': False, 'auditoria': {'CREATE': 1}}
        despues = {'version': 2, 'phone_verified': True, 'auditoria': {'CREATE': 1, 'PHONE_VERIFIED': 1}}
        rechazo = [{'field': 'code', 'code': 'INVALID', 'message': 'El código no es válido.'}]
        bien = [auth(200, {'status': 'VERIFIED'})] + [auth(400, codigo='VALIDATION_ERROR', detalles=rechazo) for _ in range(9)]
        args = ('phone_verified', 'PHONE_VERIFIED')
        self.assertEqual(E.evaluar_confirmacion_simultanea(bien, antes, despues, *args).estado, E.PASO)
        dos = [auth(200, {}), auth(200, {})] + bien[2:]
        dos_despues = {'version': 3, 'phone_verified': True, 'auditoria': {'PHONE_VERIFIED': 2}}
        resultado = E.evaluar_confirmacion_simultanea(dos, antes, dos_despues, *args)
        self.assertEqual(resultado.estado, E.FALLO)
        self.assertTrue(any('2 confirmaciones aceptadas' in d for d in resultado.defectos))
        self.assertTrue(any('versión 1 → 3' in d for d in resultado.defectos))
        distinto = [*bien[:-1], auth(400, codigo='VALIDATION_ERROR', detalles=[{'field': 'code', 'code': 'EXPIRED'}])]
        self.assertEqual(E.evaluar_confirmacion_simultanea(distinto, antes, despues, *args).estado, E.FALLO)
        self.assertEqual(E.evaluar_confirmacion_simultanea([*bien[:-1], auth(500, codigo='INTERNAL_ERROR')],
                                                           antes, despues, *args).estado, E.FALLO)
        self.assertEqual(E.evaluar_confirmacion_simultanea(bien, antes, {**despues, 'phone_verified': False},
                                                           *args).estado, E.FALLO)

    def test_tope_de_intentos(self):
        rechazo = lambda: auth(400, codigo='VALIDATION_ERROR', detalles=[{'field': 'code'}])  # noqa: E731
        incorrectas = [rechazo() for _ in range(12)]
        cuenta = {'email_verified': False}
        bloqueado = {'attempts': 5, 'status': 'LOCKED'}
        self.assertEqual(E.evaluar_tope_intentos(incorrectas, rechazo(), bloqueado, cuenta, 'email_verified').estado, E.PASO)
        # El código correcto tras el tope no debe aceptarse ni distinguirse.
        self.assertEqual(E.evaluar_tope_intentos(incorrectas, auth(200, {}), bloqueado, cuenta, 'email_verified').estado, E.FALLO)
        distinto = auth(400, codigo='VALIDATION_ERROR', detalles=[{'field': 'code', 'code': 'LOCKED'}])
        self.assertEqual(E.evaluar_tope_intentos(incorrectas, distinto, bloqueado, cuenta, 'email_verified').estado, E.FALLO)
        for desafio in ({'attempts': 6, 'status': 'LOCKED'}, {'attempts': 3, 'status': 'PENDING'}, None):
            with self.subTest(desafio=desafio):
                self.assertEqual(E.evaluar_tope_intentos(incorrectas, rechazo(), desafio, cuenta, 'email_verified').estado, E.FALLO)
        self.assertEqual(E.evaluar_tope_intentos(incorrectas, rechazo(), bloqueado, {'email_verified': True},
                                                 'email_verified').estado, E.FALLO)

    def test_contacto_en_disputa(self):
        def rechazo():
            return auth(400, codigo='VALIDATION_ERROR')

        def retenida(detalles=None):
            return auth(409, codigo='STATE_CONFLICT', detalles=[] if detalles is None else detalles)

        def evaluar(por_cuenta, finales):
            return E.evaluar_contacto_en_disputa(
                por_cuenta, finales, 'phone_verified', 'PHONE_VERIFIED', 'PHONE_VERIFICATION_WITHHELD',
            )

        por_cuenta = {'a': [auth(200, {}), rechazo()], 'b': [rechazo(), retenida()]}
        titular = {'version': 2, 'phone_verified': True, 'auditoria': {'CREATE': 1, 'PHONE_VERIFIED': 1}}
        otra = {'version': 1, 'phone_verified': False, 'auditoria': {'CREATE': 1, 'PHONE_VERIFICATION_WITHHELD': 1}}
        finales = {'a': titular, 'b': otra}
        self.assertEqual(evaluar(por_cuenta, finales).estado, E.PASO)

        con_500 = {'a': [auth(200, {}), auth(500, codigo='INTERNAL_ERROR')], 'b': por_cuenta['b']}
        resultado = evaluar(con_500, finales)
        self.assertEqual(resultado.estado, E.FALLO)
        self.assertTrue(any('ninguna debía fallar' in d for d in resultado.defectos))

        # El comportamiento anterior: las dos reciben 200 y la primera pierde el contacto.
        reasignado = {'a': [auth(200, {}), rechazo()], 'b': [rechazo(), auth(200, {})]}
        despojada = {'version': 3, 'phone_verified': False,
                     'auditoria': {'CREATE': 1, 'PHONE_VERIFIED': 1, 'PHONE_VERIFICATION_REVOKED': 1}}
        resultado = evaluar(reasignado, {'a': despojada, 'b': titular})
        self.assertEqual(resultado.estado, E.FALLO)
        self.assertTrue(any('PHONE_VERIFICATION_REVOKED' in d for d in resultado.defectos))

        casos = {
            'ambas verificadas': (por_cuenta, {'a': titular, 'b': dict(titular)}),
            'ninguna verificada': (por_cuenta, {'a': dict(otra), 'b': otra}),
            'verificada la que recibió 409': (por_cuenta, {'a': otra, 'b': titular}),
            'dos 409 de la misma cuenta': ({'a': por_cuenta['a'], 'b': [retenida(), retenida()]}, finales),
            'sin 409': ({'a': por_cuenta['a'], 'b': [rechazo(), rechazo()]}, finales),
            'sin 200': ({'a': [rechazo(), rechazo()], 'b': por_cuenta['b']}, finales),
            '200 y 409 de la misma cuenta': ({'a': [auth(200, {}), retenida()], 'b': [rechazo(), rechazo()]}, finales),
            '409 con detalles': ({'a': por_cuenta['a'], 'b': [rechazo(), retenida([{'field': 'telefono'}])]}, finales),
            '409 con otro código': (
                {'a': por_cuenta['a'], 'b': [rechazo(), auth(409, codigo='VERSION_CONFLICT', detalles=[])]}, finales,
            ),
            'retención sin auditoría': (por_cuenta, {'a': titular, 'b': {**otra, 'auditoria': {'CREATE': 1}}}),
            'la otra cuenta cambió de versión': (por_cuenta, {'a': titular, 'b': {**otra, 'version': 2}}),
        }
        for nombre, (respuestas, estados) in casos.items():
            with self.subTest(caso=nombre):
                self.assertEqual(evaluar(respuestas, estados).estado, E.FALLO)

    def test_transversal_detecta_5xx_cache_y_request_id(self):
        bien = [auth(201, {}), auth(429, codigo=LIMITADO), auth(400, codigo='VALIDATION_ERROR')]
        self.assertEqual(E.evaluar_auth_transversal(bien).estado, E.PASO)
        for mala in (auth(500, codigo='INTERNAL_ERROR'), auth(201, {}, no_store=False),
                     auth(429, codigo=LIMITADO, retry_after=''), {**auth(200, {}), 'x_request_id': 'otro'},
                     {'estado_http': None, 'x_request_id': None, 'cuerpo': None, 'error': 'ConnectionResetError'}):
            with self.subTest(mala=E.describir(mala)):
                self.assertEqual(E.evaluar_auth_transversal([*bien, mala]).estado, E.FALLO)

    def test_reparto_de_rafagas(self):
        self.assertEqual(E.evaluar_reparto_auth({'r': ['1', '2', '1']}, E.MODO_GTHREAD).estado, E.PASO)
        self.assertEqual(E.evaluar_reparto_auth({'r': ['1', '2'], 's': ['1', '1']}, E.MODO_GTHREAD).estado, E.FALLO)
        self.assertEqual(E.evaluar_reparto_auth({}, E.MODO_GTHREAD).estado, E.FALLO)
        self.assertEqual(E.evaluar_reparto_auth({'r': ['1']}, E.MODO_HILOS).estado, E.NO_EJECUTADA)


# ------------------------------------------------------------------ API-021: parto por la ruta del producto


def cuerpo_parto_producto(**extra):
    conductor = cargar_modulo('ensayo_concurrencia_api021', RAIZ / 'tools' / 'ensayo_concurrencia.py')
    return conductor.cuerpo_parto_producto(
        D.MADRE_PARTO_REINTENTOS, D.OPERACION_PARTO_REINTENTOS, [dict(c) for c in D.CRIAS_PARTO_REINTENTOS], **extra)


RAIZ_PARTOS = f'/api/v1/ranches/{D.RANCHO_PARTOS}'
RUTA_PARTOS = f'{RAIZ_PARTOS}/births/'
RUTA_RESERVA = f'{RAIZ_PARTOS}/animals/{D.MADRE_PARTO_REINTENTOS}/birth-reservations/'


class BaseSinteticaPartosTests(TestCase):
    def test_carga_repetible_con_lo_que_exige_la_ruta_real(self):
        from apps.animals.domain_models import AnimalCatalogValue
        from apps.core.models import Animal, EstanciaAnimal, Ranch, Vinculo
        from django.contrib.auth import get_user_model

        from .sintetico import cargar_base_sintetica

        def filas():
            return (get_user_model().objects.count(), Ranch.objects.count(), Vinculo.objects.count(),
                    Animal.objects.count(), EstanciaAnimal.objects.count(), AnimalCatalogValue.objects.count())

        primera = cargar_base_sintetica()
        self.assertEqual((primera['cuentas_partos'], primera['animales_partos']), (1, len(D.ANIMALES_PARTOS)))
        antes = filas()
        self.assertEqual(cargar_base_sintetica(), primera)
        self.assertEqual(filas(), antes)
        duena = get_user_model().objects.get(username=D.CUENTA_P)
        self.assertEqual(str(duena.public_id), D.CUENTAS_PARTOS[D.CUENTA_P]['public_id'])
        self.assertFalse(duena.has_usable_password())
        vinculo = Vinculo.objects.get(user=duena)
        self.assertEqual((str(vinculo.ranch_id), vinculo.profile, vinculo.status), (D.RANCHO_PARTOS, 'OWNER', 'ACTIVE'))
        self.assertIn('birth.capture', vinculo.permissions)
        # La base común de API-004 no cambia: sus vínculos siguen sin concesiones.
        vinculos_base = Vinculo.objects.filter(user__username__in=D.CUENTAS)
        self.assertEqual(set(map(tuple, vinculos_base.values_list('permissions', flat=True))), {()})
        self.assertEqual(set(AnimalCatalogValue.objects.filter(active=True).values_list('kind', 'code')), set(D.CATALOGO_PARTOS))
        self.assertEqual(EstanciaAnimal.objects.filter(ranch_id=D.RANCHO_PARTOS, status='OPEN').count(), len(D.ANIMALES_PARTOS))

    def test_el_cuerpo_del_conductor_cumple_el_contrato_de_entrada(self):
        from apps.reproduction.serializers import BirthInput

        entrada = BirthInput(data=cuerpo_parto_producto(reservation_id=D.U(9098)))
        self.assertTrue(entrada.is_valid(), entrada.errors)
        self.assertEqual(len(entrada.validated_data['crias']), 2)


class RutaPartosConConfiguracionNormalTests(APIAssertions, TestCase):
    """Con config.settings, el encabezado de ensayo no autentica la ruta real de partos."""

    def test_el_encabezado_de_ensayo_no_autentica(self):
        from apps.core.models import Parto

        from .sintetico import cargar_base_sintetica

        cargar_base_sintetica()
        for activo in (False, True):
            with self.subTest(OVIAPI_ENSAYO_ACTIVO=activo), override_settings(OVIAPI_ENSAYO_ACTIVO=activo):
                respuesta = self.client.post(RUTA_PARTOS, cuerpo_parto_producto(), content_type='application/json',
                                             HTTP_X_ENSAYO_CUENTA=D.CUENTA_P)
                self.assert_api_error(respuesta, 401, 'AUTHENTICATION_REQUIRED')
        self.assertFalse(Parto.objects.exists())


@override_settings(ROOT_URLCONF='ensayo.urls_raiz', OVIAPI_ENSAYO_ACTIVO=True)
class AutenticacionEnsayoPartosTests(APIAssertions, TestCase):
    """La clase que settings_ensayo agrega solo actúa en las rutas de partos y reservas."""

    def setUp(self):
        from apps.ranches.views import RanchAPIView

        from .autenticacion import AutenticacionEnsayoPartos
        from .sintetico import cargar_base_sintetica

        cargar_base_sintetica()
        self.api = APIClient()
        self.factory = APIRequestFactory()
        # La cadena real del producto (JWT primero) con la clase de ensayo al final, como la arma
        # settings_ensayo; DRF fija authentication_classes al importar las vistas.
        parche = mock.patch.object(RanchAPIView, 'authentication_classes',
                                   [*RanchAPIView.authentication_classes, AutenticacionEnsayoPartos])
        parche.start()
        self.addCleanup(parche.stop)

    def pedir(self, metodo, ruta, cuenta=None, datos=None):
        encabezados = {'HTTP_X_ENSAYO_CUENTA': cuenta} if cuenta else {}
        return getattr(self.api, metodo)(ruta, datos, format='json', **encabezados)

    def test_reserva_y_parto_por_las_rutas_reales_con_el_dispositivo_sintetico(self):
        from apps.core.models import Operacion, Parto

        reserva = self.pedir('post', RUTA_RESERVA, D.CUENTA_P, {})
        self.assertEqual(reserva.status_code, 201, reserva.content)
        cuerpo = cuerpo_parto_producto(reservation_id=reserva.json()['data']['id'])
        primera = self.pedir('post', RUTA_PARTOS, D.CUENTA_P, cuerpo)
        segunda = self.pedir('post', RUTA_PARTOS, D.CUENTA_P, cuerpo)
        self.assertEqual((primera.status_code, segunda.status_code), (201, 201), primera.content)
        self.assertEqual(primera.json()['data'], segunda.json()['data'])
        self.assertEqual(primera.json()['meta']['receipt'], segunda.json()['meta']['receipt'])
        self.assertEqual(Parto.objects.count(), 1)
        self.assertEqual(str(Operacion.objects.get().device_id), D.CUENTAS_PARTOS[D.CUENTA_P]['dispositivo'])
        # La lectura de ensayo que usa el conductor para comprobar la reserva y las revisiones.
        consulta = f"/api/ensayo/conteos/?madre={D.MADRE_PARTO_REINTENTOS}&reserva={reserva.json()['data']['id']}"
        leido = self.pedir('get', consulta, D.CUENTA_A).json()['data']
        self.assertEqual((leido['reserva_estado'], leido['partos_madre'], leido['crias_madre'], leido['revisiones_madre']),
                         ('CONSUMED', 1, 2, 0))
        normalizadas = [{'estado_http': r.status_code, 'x_request_id': r['X-Request-ID'], 'cuerpo': r.json(), 'error': None}
                        for r in (primera, segunda)]
        resultado = E.evaluar_parto_producto([normalizadas], {}, {}, D.OPERACION_PARTO_REINTENTOS)
        self.assertEqual(resultado.estado, E.PASO, resultado.defectos)

    def test_solo_acepta_la_cuenta_de_partos(self):
        from django.contrib.auth import get_user_model

        get_user_model().objects.create_user(username='otra-cuenta')
        for cuenta in (None, D.CUENTA_A, D.VF_INTERVALO, 'otra-cuenta', 'qa-ensayo-us-x'):
            with self.subTest(cuenta=cuenta):
                self.assert_api_error(self.pedir('post', RUTA_PARTOS, cuenta, cuerpo_parto_producto()),
                                      401, 'AUTHENTICATION_REQUIRED')

    def test_no_actua_fuera_de_las_rutas_de_partos(self):
        from .autenticacion import AutenticacionEnsayoPartos

        reserva = str(uuid.uuid4())
        otras = (f'{RAIZ_PARTOS}/inventory/', f'{RAIZ_PARTOS}/animals/', f'{RUTA_RESERVA}{reserva}/heartbeat/',
                 f'{RUTA_RESERVA}{reserva}/', '/api/v1/ranches/', '/api/v1/health/', '/api/ensayo/conteos/')
        for ruta in otras:
            with self.subTest(ruta=ruta):
                peticion = self.factory.get(ruta, HTTP_X_ENSAYO_CUENTA=D.CUENTA_P)
                peticion.resolver_match = resolve(ruta)
                self.assertIsNone(AutenticacionEnsayoPartos().authenticate(Request(peticion)))
        sin_ruta = self.factory.post(RUTA_PARTOS, HTTP_X_ENSAYO_CUENTA=D.CUENTA_P)
        self.assertIsNone(AutenticacionEnsayoPartos().authenticate(Request(sin_ruta)))
        for ruta in (RUTA_PARTOS, RUTA_RESERVA):
            with self.subTest(ruta=ruta):
                peticion = self.factory.post(ruta, HTTP_X_ENSAYO_CUENTA=D.CUENTA_P)
                peticion.resolver_match = resolve(ruta)
                cuenta, sesion = AutenticacionEnsayoPartos().authenticate(Request(peticion))
                self.assertEqual((cuenta.username, str(sesion.device_id)),
                                 (D.CUENTA_P, D.CUENTAS_PARTOS[D.CUENTA_P]['dispositivo']))
        # Por HTTP, las demás rutas del rancho siguen exigiendo la sesión del producto.
        self.assert_api_error(self.pedir('get', f'{RAIZ_PARTOS}/inventory/', D.CUENTA_P), 401, 'AUTHENTICATION_REQUIRED')

    @override_settings(OVIAPI_ENSAYO_ACTIVO=False)
    def test_bloqueada_sin_settings_ensayo(self):
        self.assert_api_error(self.pedir('post', RUTA_PARTOS, D.CUENTA_P, cuerpo_parto_producto()),
                              401, 'AUTHENTICATION_REQUIRED')


def acuse(operacion='o1', estado='EVIDENCE_PENDING', recurso='p1', version=1, **cambios):
    return {'operation_id': operacion, 'status': estado, 'received_at': '2026-11-30T18:00:00.123456Z',
            'resource_id': recurso, 'resource_version': version, **cambios}


def entrega(estado=201, datos=None, recibo=None, codigo=None):
    respuesta = resp(estado, datos, codigo)
    if recibo is not None:
        respuesta['cuerpo']['meta']['receipt'] = recibo
    return respuesta


class EvaluacionApi021Tests(SimpleTestCase):
    parto = {'id': 'p1', 'version': 1, 'nacidos_vivos': 2, 'mortinatos': 0,
             'crias': [{'id': 'c1'}, {'id': 'c2'}],
             'client_refs': [{'client_ref': 'r1', 'animal_id': 'c1'}, {'client_ref': 'r2', 'animal_id': 'c2'}]}
    conteos = {'partos_madre': 1, 'crias_madre': 2, 'reserva_estado': 'CONSUMED'}

    def evaluar(self, respuestas, conteos=None):
        return E.evaluar_parto_producto([respuestas], conteos or self.conteos, self.conteos, 'o1')

    def test_reintentos_iguales_pasan(self):
        resultado = self.evaluar([entrega(201, dict(self.parto), acuse()) for _ in range(4)])
        self.assertEqual(resultado.estado, E.PASO, resultado.defectos)

    def test_reintentos_detectan_cada_defecto(self):
        def bien():
            return [entrega(201, dict(self.parto), acuse()) for _ in range(3)]
        casos = {
            'otro parto en un reintento': [*bien(), entrega(201, {**self.parto, 'id': 'p2'}, acuse())],
            'otro acuse en un reintento': [*bien(), entrega(201, dict(self.parto), acuse(received_at='2026-11-30T18:00:01Z'))],
            'un reintento respondió 200': [*bien(), entrega(200, dict(self.parto), acuse())],
            'un reintento falló': [*bien(), entrega(500, codigo='INTERNAL_ERROR')],
            'sin acuse': [entrega(201, dict(self.parto))],
            'acuse de otra operación': [entrega(201, dict(self.parto), acuse('o2'))],
            'acuse confirmado sin evidencia': [entrega(201, dict(self.parto), acuse(estado='CONFIRMED'))],
            'acuse que apunta a otro recurso': [entrega(201, dict(self.parto), acuse(recurso='p9'))],
            'acuse con otra versión': [entrega(201, dict(self.parto), acuse(version=2))],
            'acuse con hora sin zona': [entrega(201, dict(self.parto), acuse(received_at='2026-11-30T18:00:00'))],
            'acuse con el expediente': [entrega(201, dict(self.parto), acuse(crias=[]))],
            'una sola cría': [entrega(201, {**self.parto, 'crias': [{'id': 'c1'}]}, acuse())],
            'la misma identidad dos veces': [entrega(201, {**self.parto, 'crias': [{'id': 'c1'}, {'id': 'c1'}]}, acuse())],
            'client_refs en otro orden': [entrega(201, {**self.parto, 'client_refs': self.parto['client_refs'][::-1]}, acuse())],
            'conteo contradictorio': [entrega(201, {**self.parto, 'nacidos_vivos': 3}, acuse())],
            'mortinato inesperado': [entrega(201, {**self.parto, 'nacidos_vivos': 1, 'mortinatos': 1}, acuse())],
        }
        for nombre, respuestas in casos.items():
            with self.subTest(caso=nombre):
                self.assertEqual(self.evaluar(respuestas).estado, E.FALLO)
        for nombre, conteos in {'dos partos': {**self.conteos, 'partos_madre': 2},
                                'cuatro crías': {**self.conteos, 'crias_madre': 4},
                                'reserva sin consumir': {**self.conteos, 'reserva_estado': 'ACTIVE'}}.items():
            with self.subTest(caso=nombre):
                self.assertEqual(self.evaluar(bien(), conteos).estado, E.FALLO)
        repetido = entrega(201, dict(self.parto), acuse())
        self.assertEqual(self.evaluar([repetido, dict(repetido)]).estado, E.FALLO)  # mismo request_id

    def test_otro_contenido(self):
        primera = entrega(201, dict(self.parto), acuse())
        reenvio = entrega(201, dict(self.parto), acuse())
        conflictos = [resp(409, codigo='IDEMPOTENCY_CONFLICT') for _ in range(3)]

        def evaluar(conflictos=conflictos, antes={'a': 1}, despues={'a': 1}, primera=primera, reenvio=reenvio):
            return E.evaluar_parto_producto_otro_contenido(conflictos, antes, despues, primera, reenvio).estado
        self.assertEqual(evaluar(), E.PASO)
        self.assertEqual(evaluar(despues={'a': 2}), E.FALLO)
        self.assertEqual(evaluar(conflictos=[*conflictos, entrega(201, dict(self.parto), acuse())]), E.FALLO)
        self.assertEqual(evaluar(conflictos=[entrega(409, recibo=acuse(), codigo='IDEMPOTENCY_CONFLICT')]), E.FALLO)
        self.assertEqual(evaluar(conflictos=[resp(409, codigo='VERSION_CONFLICT')]), E.FALLO)
        self.assertEqual(evaluar(reenvio=resp(409, codigo='IDEMPOTENCY_CONFLICT')), E.FALLO)
        self.assertEqual(evaluar(reenvio=entrega(201, {**self.parto, 'id': 'p2'}, acuse())), E.FALLO)
        self.assertEqual(evaluar(reenvio=entrega(201, dict(self.parto), acuse(estado='CONFIRMED'))), E.FALLO)
        self.assertEqual(evaluar(primera={'cuerpo': None}, reenvio=entrega(201, None, None)), E.FALLO)

    def test_rollback(self):
        cero = {'operaciones_con_id': 0, 'partos_madre': 0, 'crias_madre': 0, 'revisiones_madre': 0}

        def rechazos():
            return [resp(404, codigo='NOT_FOUND') for _ in range(3)]

        def evaluar(respuestas=None, antes={'a': 1}, despues={'a': 1}, operacion=cero):
            return E.evaluar_parto_producto_rollback(respuestas or rechazos(), antes, despues, operacion).estado
        self.assertEqual(evaluar(), E.PASO)
        self.assertEqual(evaluar(despues={'a': 2}), E.FALLO)
        for campo in cero:
            with self.subTest(campo=campo):
                self.assertEqual(evaluar(operacion={**cero, campo: 1}), E.FALLO)
        self.assertEqual(evaluar([*rechazos(), entrega(201, dict(self.parto), acuse())]), E.FALLO)
        self.assertEqual(evaluar([resp(500, codigo='INTERNAL_ERROR')]), E.FALLO)
        self.assertEqual(evaluar([resp(400, codigo='VALIDATION_ERROR')]), E.FALLO)
        self.assertEqual(evaluar([entrega(404, recibo=acuse(estado='REJECTED'), codigo='NOT_FOUND')]), E.FALLO)

    def test_capturas_distintas_del_mismo_parto(self):
        conteos = {'partos_madre': 1, 'crias_madre': 1, 'revisiones_madre': 2, 'nuevas_animales': 1, 'nuevas_operaciones': 3}

        def revision(operacion, recurso, **cambios):
            return operacion, entrega(202, {'id': recurso, 'version': 1, 'status': 'UNDER_REVIEW', **cambios},
                                      acuse(operacion, 'UNDER_REVIEW', recurso))

        def confirmada(operacion='o1', recurso='p1'):
            return operacion, entrega(201, {'id': recurso, 'version': 1}, acuse(operacion, recurso=recurso))

        def bien():
            return [confirmada(), revision('o2', 'r2'), revision('o3', 'r3')]
        resultado = E.evaluar_parto_producto_duplicado(bien(), conteos)
        self.assertEqual(resultado.estado, E.PASO, resultado.defectos)
        casos = {
            'dos confirmadas': ([confirmada(), confirmada('o2', 'p2'), revision('o3', 'r3')], conteos),
            'ninguna confirmada': ([revision('o1', 'r1'), revision('o2', 'r2'), revision('o3', 'r3')], conteos),
            'una falló': ([confirmada(), revision('o2', 'r2'), ('o3', resp(500, codigo='INTERNAL_ERROR'))], conteos),
            'revisión con animales': ([confirmada(), revision('o2', 'r2'), revision('o3', 'r3', crias=[{'id': 'c9'}])], conteos),
            'revisión con acuse confirmado': ([confirmada(), revision('o2', 'r2'), ('o3', entrega(
                202, {'id': 'r3', 'version': 1, 'status': 'UNDER_REVIEW'}, acuse('o3', 'CONFIRMED', 'r3')))], conteos),
            'acuse de otra operación': ([confirmada(), revision('o2', 'r2'), ('o3', revision('o2', 'r3')[1])], conteos),
            'dos animales': (bien(), {**conteos, 'nuevas_animales': 2, 'crias_madre': 2}),
            'dos partos': (bien(), {**conteos, 'partos_madre': 2}),
            'una captura sin guardar': (bien(), {**conteos, 'revisiones_madre': 1, 'nuevas_operaciones': 2}),
        }
        for nombre, (pares, observados) in casos.items():
            with self.subTest(caso=nombre):
                self.assertEqual(E.evaluar_parto_producto_duplicado(pares, observados).estado, E.FALLO)
# --- API-013: autenticación de ensayo, base sintética y evaluadores --------------------------


@override_settings(OVIAPI_ENSAYO_ACTIVO=True, REST_FRAMEWORK=rest_framework_de_ensayo(),
                   AFFILIATION_TERMS_VERSION=D.TERMINOS_AFILIACION)
class AutenticacionEnsayoAfiliacionTests(APIAssertions, TestCase):
    """La clase que settings_ensayo agrega solo actúa en las rutas de afiliación de API-013."""

    def setUp(self):
        from apps.accounts.authentication import OviJWTAuthentication
        from apps.associations.views import VistaAfiliacion

        from .autenticacion import AutenticacionEnsayoAfiliacion
        from .sintetico import cargar_base_sintetica

        cargar_base_sintetica()
        # Como en settings_ensayo: el autenticador JWT del producto va primero y la clase de
        # ensayo al final, así que una cuenta no admitida recibe el 401 del contrato.
        parche = mock.patch.object(VistaAfiliacion, 'authentication_classes',
                                   [OviJWTAuthentication, AutenticacionEnsayoAfiliacion])
        parche.start()
        self.addCleanup(parche.stop)
        self.ruta = f'/api/v1/associations/{D.ASOCIACION_1}/affiliation-requests/'

    def test_autentica_al_administrador_de_ensayo_en_la_ruta_real(self):
        respuesta = self.client.get(self.ruta, HTTP_X_ENSAYO_CUENTA=D.ADMIN_1)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        self.assertEqual(respuesta.json()['meta']['pagination']['total_items'], 2 * (len(D.RANCHOS_VENCIDOS) + 1))
        # El otro administrador no ve la asociación ajena: 404 sin datos.
        self.assert_api_error(self.client.get(self.ruta, HTTP_X_ENSAYO_CUENTA=D.ADMIN_2), 404, 'NOT_FOUND')

    def test_rechaza_cuentas_que_no_son_de_afiliacion(self):
        for cuenta in (D.CUENTA_A, D.VF_INTERVALO, 'qa-ensayo-as-9'):
            with self.subTest(cuenta=cuenta):
                self.assertEqual(self.client.get(self.ruta, HTTP_X_ENSAYO_CUENTA=cuenta).status_code, 401)
        with override_settings(OVIAPI_ENSAYO_ACTIVO=False):
            self.assertEqual(self.client.get(self.ruta, HTTP_X_ENSAYO_CUENTA=D.ADMIN_1).status_code, 401)

    def test_no_actua_fuera_de_las_rutas_de_afiliacion(self):
        from .autenticacion import AutenticacionEnsayoAfiliacion

        factory = APIRequestFactory()
        for ruta in ('/api/v1/auth/phone-verifications/', '/api/v1/health/'):
            with self.subTest(ruta=ruta):
                peticion = factory.get(ruta, HTTP_X_ENSAYO_CUENTA=D.ADMIN_1)
                peticion.resolver_match = resolve(ruta)
                self.assertIsNone(AutenticacionEnsayoAfiliacion().authenticate(Request(peticion)))

    def test_las_rutas_autenticables_son_las_de_afiliacion(self):
        from apps.associations.routes import RUTAS_AFILIACION
        from apps.associations.urls import urlpatterns

        self.assertTrue(RUTAS_AFILIACION <= {p.name for p in urlpatterns})
        self.assertTrue(RUTAS_AFILIACION.isdisjoint({
            'association-members', 'institutional-invitations',
            'institutional-assignments', 'institutional-revoke',
        }))
        from .autenticacion import AutenticacionEnsayoAfiliacion
        factory = APIRequestFactory()
        for pattern in urlpatterns:
            if pattern.name in RUTAS_AFILIACION:
                continue
            # Adding member management never broadens the affiliation authenticator.
            request = factory.get('/api/v1/associations/')
            from types import SimpleNamespace
            request.resolver_match = SimpleNamespace(namespace='v1', url_name=pattern.name)
            self.assertIsNone(AutenticacionEnsayoAfiliacion().authenticate(Request(request)))


class BaseSinteticaApi013Tests(TestCase):
    def test_las_bajas_preparadas_son_coherentes_con_el_servicio(self):
        from apps.associations.services import vencer_bajas_pendientes
        from apps.core.models import Afiliacion, ArchivoAfiliacion, Auditoria

        from .sintetico import cargar_base_sintetica

        cargar_base_sintetica()
        cargar_base_sintetica()  # Repetible: no duplica.
        self.assertEqual(Afiliacion.objects.filter(status='WITHDRAWAL_PENDING').count(), len(D.RANCHOS_VENCIDOS) + 1)
        self.assertEqual(vencer_bajas_pendientes(), {'revisadas': len(D.RANCHOS_VENCIDOS),
                                                     'terminadas': len(D.RANCHOS_VENCIDOS)})
        self.assertEqual(ArchivoAfiliacion.objects.count(), len(D.RANCHOS_VENCIDOS))
        self.assertEqual(Auditoria.objects.filter(action='CLOSE', system_rule='vencimiento_baja_afiliacion').count(),
                         len(D.RANCHOS_VENCIDOS))
        self.assertEqual(Afiliacion.objects.get(pk=D.AFILIACION_VIGENTE).status, 'WITHDRAWAL_PENDING')


def fila_afiliacion(status, asociacion=D.ASOCIACION_1, eventos=(), solicitudes=(), **extra):
    return {'id': str(uuid.uuid4()), 'association_id': asociacion, 'status': status,
            'eventos': [{'action': a, 'actor_type': t, 'system_rule': r} for a, t, r in eventos],
            'solicitudes': list(solicitudes), **extra}


def solicitud_fila(kind, status, eventos=(), regla=''):
    return {'kind': kind, 'status': status, 'resolved_by_rule': regla,
            'eventos': [{'action': a, 'actor_type': t, 'system_rule': r} for a, t, r in eventos]}


class EvaluacionApi013Tests(SimpleTestCase):
    def caso_aprobacion(self, estados=(200, 409), perdedora='REJECTED', eventos_perdedora=None):
        usuario, sistema = 'USER', 'SYSTEM'
        regla = 'afiliacion_aprobada_en_otra_asociacion'
        ganadora = fila_afiliacion('ACTIVE', eventos=[('CREATE', usuario, ''), ('RESOLVE', usuario, '')], solicitudes=[
            solicitud_fila('AFFILIATION', 'APPROVED', [('CREATE', usuario, ''), ('RESOLVE', usuario, '')])])
        otra = fila_afiliacion(perdedora, D.ASOCIACION_2,
                               eventos=eventos_perdedora or [('CREATE', usuario, ''), ('CANCEL', sistema, regla)],
                               solicitudes=[solicitud_fila('AFFILIATION', 'CANCELLED',
                                                           [('CREATE', usuario, ''), ('CANCEL', sistema, regla)], regla)])
        respuestas = [resp(e, {}) if e == 200 else resp(e, codigo='STATE_CONFLICT') for e in estados]
        return [{'rancho': D.RANCHOS_APROBACION[0], 'respuestas': respuestas, 'afiliaciones': [ganadora, otra]}]

    def test_aprobaciones_simultaneas(self):
        self.assertEqual(E.evaluar_aprobaciones_simultaneas(self.caso_aprobacion()).estado, E.PASO)
        for caso in (self.caso_aprobacion((200, 200)), self.caso_aprobacion((409, 409)),
                     self.caso_aprobacion(perdedora='ACTIVE'),
                     self.caso_aprobacion(eventos_perdedora=[('CREATE', 'USER', ''), ('RESOLVE', 'USER', '')])):
            with self.subTest(caso=caso):
                self.assertEqual(E.evaluar_aprobaciones_simultaneas(caso).estado, E.FALLO)
        con_500 = self.caso_aprobacion()
        con_500[0]['respuestas'][1] = resp(500, codigo='INTERNAL_ERROR')
        self.assertEqual(E.evaluar_aprobaciones_simultaneas(con_500).estado, E.FALLO)

    def vencida(self, cierres=1, archivos=1, ended_at='2026-11-26T05:00:00Z'):
        return fila_afiliacion(
            'ENDED', ended_at=ended_at, withdrawal_due_at='2026-11-26T05:00:00Z', archivos=archivos,
            archivo_snapshot_at=ended_at, eventos_archivo=[{'action': 'CREATE'}],
            eventos=[('CLOSE', 'SYSTEM', 'vencimiento_baja_afiliacion')] * cierres,
            solicitudes=[solicitud_fila('AFFILIATION', 'APPROVED'),
                         solicitud_fila('WITHDRAWAL', 'APPROVED', [('RESOLVE', 'SYSTEM', 'vencimiento_baja_afiliacion')])],
        )

    def test_salida_simultanea(self):
        vigente = fila_afiliacion('ENDED', archivos=1, eventos=[('CLOSE', 'USER', '')])
        conflictos = [resp(409, codigo='STATE_CONFLICT') for _ in range(3)]
        comandos = [{'codigo': 0, 'terminadas': 1}, {'codigo': 0, 'terminadas': 0}]
        bien = E.evaluar_salida_simultanea([self.vencida(), self.vencida()], vigente, conflictos, resp(200, {}), comandos)
        self.assertEqual(bien.estado, E.PASO, bien.defectos)
        malos = (
            ([self.vencida(cierres=2)], vigente, conflictos, resp(200, {}), comandos),
            ([self.vencida(archivos=2)], vigente, conflictos, resp(200, {}), comandos),
            ([self.vencida(ended_at='2026-11-26T06:00:00Z')], vigente, conflictos, resp(200, {}), comandos),
            ([self.vencida()], vigente, [resp(200, {})], resp(200, {}), comandos),
            ([self.vencida()], vigente, conflictos, resp(409, codigo='STATE_CONFLICT'), comandos),
            ([self.vencida()], vigente, conflictos, resp(200, {}), [{'codigo': 1, 'terminadas': None}]),
            ([self.vencida()], vigente, conflictos, resp(200, {}), [{'codigo': 0, 'terminadas': 2}]),
        )
        for argumentos in malos:
            with self.subTest(argumentos=argumentos[0][0].get('ended_at')):
                self.assertEqual(E.evaluar_salida_simultanea(*argumentos).estado, E.FALLO)
