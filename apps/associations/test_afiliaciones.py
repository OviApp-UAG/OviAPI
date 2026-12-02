"""Pruebas de API-013: afiliación, compartición y baja institucional (RF-02, RF-03; A-02, A-03, A-15).

Sin API-011 (crear ranchos) los ranchos, asociaciones y vínculos se crean por ORM; sin API-006
las peticiones se autentican con ``force_authenticate``. Todo lo demás pasa por las rutas reales.
"""

import uuid
from datetime import date, datetime, timedelta, timezone as dt_timezone
from io import StringIO
from unittest import mock
from zoneinfo import ZoneInfo

from django.core.exceptions import ImproperlyConfigured
from django.core.management import call_command
from django.db import DatabaseError, IntegrityError, connection, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models import F
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.credentials import ProfessionalAccreditation
from apps.accounts.models import User
from apps.animals.models import Animal, EstanciaAnimal, FolioEstancia
from apps.auditing.models import Auditoria
from apps.auditing.services import ambito_rancho, registrar_auditoria
from apps.ranches.models import Ranch, Vinculo
from apps.reproduction.models import Parto
from apps.reproduction.services import create_birth_atomic
from apps.synchronization.models import Operacion

from . import services as A
from .models import Afiliacion, ArchivoAfiliacion, ArchivoInmutable, Association, Solicitud
from .settings_checks import check_affiliation_terms_version, parse_non_working_days

MX = ZoneInfo('America/Mexico_City')
TERMINOS = '1.0'
MOTIVO = 'Motivo suficiente para la decisión de prueba'


def local(anio, mes, dia, hora=0, minuto=0):
    return datetime(anio, mes, dia, hora, minuto, tzinfo=MX)


# --- Plazo de cinco días hábiles ------------------------------------------------------------


class DiasHabilesTests(SimpleTestCase):
    def test_solicitud_en_lunes_vence_al_iniciar_el_dia_siguiente_al_quinto_habil(self):
        # Martes 24 a lunes 30 = 5 días hábiles; vence el martes 1 de diciembre a las 00:00.
        self.assertEqual(A.fecha_limite_baja(local(2026, 11, 23, 10), ()), local(2026, 12, 1))

    def test_fines_de_semana_no_cuentan(self):
        # Jueves 26: viernes 27, lunes 30, martes 1, miércoles 2, jueves 3 → vence el viernes 4.
        self.assertEqual(A.fecha_limite_baja(local(2026, 11, 26, 9), ()), local(2026, 12, 4))

    def test_solicitud_el_viernes_por_la_noche_empieza_a_contar_el_lunes(self):
        self.assertEqual(A.fecha_limite_baja(local(2026, 11, 27, 23, 30), ()), local(2026, 12, 5))

    def test_solicitud_en_sabado_empieza_a_contar_el_lunes(self):
        self.assertEqual(A.fecha_limite_baja(local(2026, 11, 28, 12), ()), local(2026, 12, 5))
        self.assertEqual(A.fecha_limite_baja(local(2026, 11, 29, 8), ()), local(2026, 12, 5))

    def test_la_fecha_local_decide_y_no_la_de_utc(self):
        # 2026-11-28T05:30Z es viernes 27 a las 23:30 en America/Mexico_City.
        solicitada = datetime(2026, 11, 28, 5, 30, tzinfo=dt_timezone.utc)
        self.assertEqual(A.fecha_limite_baja(solicitada, ()), datetime(2026, 12, 5, 6, 0, tzinfo=dt_timezone.utc))

    def test_dias_inhabiles_configurados_no_cuentan(self):
        # Sin el martes 1: lunes 30, miércoles 2, jueves 3, viernes 4 y lunes 7 → martes 8.
        self.assertEqual(A.fecha_limite_baja(local(2026, 11, 27, 23, 30), {date(2026, 12, 1)}), local(2026, 12, 8))

    @override_settings(AFFILIATION_NON_WORKING_DAYS=(date(2026, 12, 1), date(2026, 12, 2)))
    def test_por_omision_usa_la_lista_de_la_configuracion(self):
        self.assertEqual(A.fecha_limite_baja(local(2026, 11, 27, 12)), local(2026, 12, 9))

    def test_un_dia_inhabil_en_fin_de_semana_no_cambia_nada(self):
        self.assertEqual(A.fecha_limite_baja(local(2026, 11, 27, 12), {date(2026, 11, 29)}), local(2026, 12, 5))

    def test_instante_sin_zona_es_un_error(self):
        with self.assertRaises(ValueError):
            A.fecha_limite_baja(datetime(2026, 11, 27, 12), ())

    def test_configuracion_de_dias_inhabiles(self):
        self.assertEqual(parse_non_working_days(''), ())
        self.assertEqual(parse_non_working_days('2026-12-25, 2026-12-01,2026-12-25'), (date(2026, 12, 1), date(2026, 12, 25)))
        for invalido in ('2026-13-01', 'mañana', '2026-1-5'):
            with self.subTest(invalido=invalido), self.assertRaises(ImproperlyConfigured):
                parse_non_working_days(invalido)

    def test_configuracion_de_la_version_de_condiciones(self):
        self.assertEqual(check_affiliation_terms_version('', False), '')
        self.assertEqual(check_affiliation_terms_version('dev-provisional-0', True), 'dev-provisional-0')
        with self.assertRaises(ImproperlyConfigured):
            check_affiliation_terms_version('dev-provisional-0', False)
        # DOC-002 §1.6.2.B: VersionCatalogo de 1–32 caracteres.
        self.assertEqual(check_affiliation_terms_version('x' * 32, True), 'x' * 32)
        with self.assertRaises(ImproperlyConfigured):
            check_affiliation_terms_version('x' * 33, True)


# --- Base de las pruebas de API -------------------------------------------------------------


@override_settings(AFFILIATION_TERMS_VERSION=TERMINOS, AFFILIATION_NON_WORKING_DAYS=())
class BaseAfiliacion(TestCase):
    def setUp(self):
        self.client = APIClient()
        self.desde = timezone.now() - timedelta(days=30)
        self.dueno_a = self.usuario('Dueña QA A')
        self.codueno_a = self.usuario('Codueño QA A')
        self.trabajador_a = self.usuario('Trabajadora QA A')
        self.dueno_b = self.usuario('Dueño QA B')
        self.admin_s1 = self.usuario('Administradora QA S1')
        self.admin_s2 = self.usuario('Administrador QA S2')
        self.tecnico_s1 = self.usuario('Técnico QA S1')
        self.vet_s1 = self.usuario('Veterinaria QA S1')
        self.rancho_a = self.rancho('Rancho QA A', self.dueno_a)
        self.rancho_b = self.rancho('Rancho QA B', self.dueno_b)
        self.s1 = Association.objects.create(name='Asociación QA 1', created_by=self.admin_s1)
        self.s2 = Association.objects.create(name='Asociación QA 2', created_by=self.admin_s2)
        self.vincular(self.dueno_a, rancho=self.rancho_a, perfil='OWNER')
        self.vincular(self.codueno_a, rancho=self.rancho_a, perfil='OWNER')
        self.vincular(self.trabajador_a, rancho=self.rancho_a, perfil='WORKER')
        self.vincular(self.dueno_b, rancho=self.rancho_b, perfil='OWNER')
        self.vincular(self.admin_s1, asociacion=self.s1, perfil='ASSOCIATION_ADMIN')
        self.vincular(self.admin_s2, asociacion=self.s2, perfil='ASSOCIATION_ADMIN')
        self.vincular(self.tecnico_s1, asociacion=self.s1, perfil='EVALUATOR_TECH')
        self.vincular(self.vet_s1, asociacion=self.s1, perfil='ASSOCIATION_VET')

    # Preparación por ORM (las rutas de API-011 aún no se usan aquí).

    def usuario(self, nombre):
        return User.objects.create_user(username=f'qa-{uuid.uuid4().hex[:10]}', nombre=nombre)

    def rancho(self, nombre, dueno):
        return Ranch.objects.create(
            name=nombre, country='México', state='Jalisco', municipality='Municipio QA', locality='Localidad QA',
            descriptive_location='Instalación ficticia', timezone='America/Mexico_City', official_owner=dueno,
            address='Domicilio privado de prueba', latitude='20.123456', longitude='-103.123456',
            created_by=dueno, created_by_type='USER', updated_by=dueno,
        )

    def vincular(self, usuario, *, rancho=None, asociacion=None, perfil, **extra):
        # Por omisión se concede todo el techo del perfil en el catálogo de API-009; las pruebas de
        # permisos pasan ``permissions`` para conceder menos.
        if 'permissions' not in extra:
            techo = PROFILE_CATALOG['1.0'].get(perfil)
            extra['permissions'] = sorted(p.value for p in techo.max_permissions) if techo else []
        return Vinculo.objects.create(
            user=usuario, scope_type='RANCH' if rancho else 'ASSOCIATION', ranch=rancho, association=asociacion,
            profile=perfil, valid_from=extra.pop('valid_from', self.desde), created_by=usuario, updated_by=usuario,
            **extra,
        )

    # Peticiones.

    def como(self, usuario):
        self.client.force_authenticate(usuario)
        return self.client

    def post(self, usuario, url, cuerpo):
        return self.como(usuario).post(url, cuerpo, format='json')

    def get(self, usuario, url, **parametros):
        return self.como(usuario).get(url, parametros)

    @staticmethod
    def url_afiliaciones(rancho):
        return f'/api/v1/ranches/{rancho.pk}/affiliations/'

    @staticmethod
    def url_baja(rancho, afiliacion_id):
        return f'/api/v1/ranches/{rancho.pk}/affiliations/{afiliacion_id}/withdraw/'

    @staticmethod
    def url_solicitudes(asociacion):
        return f'/api/v1/associations/{asociacion.pk}/affiliation-requests/'

    def url_resolver(self, asociacion, solicitud_id):
        return f'{self.url_solicitudes(asociacion)}{solicitud_id}/resolve/'

    def url_confirmar(self, asociacion, solicitud_id):
        return f'{self.url_solicitudes(asociacion)}{solicitud_id}/confirm-withdrawal/'

    @staticmethod
    def url_ranchos(asociacion):
        return f'/api/v1/associations/{asociacion.pk}/ranches/'

    @staticmethod
    def url_archivo(asociacion, afiliacion_id):
        return f'/api/v1/associations/{asociacion.pk}/archives/{afiliacion_id}/'

    def cuerpo_alta(self, asociacion, **cambios):
        return {
            'operation_id': str(uuid.uuid4()), 'association_id': str(asociacion.pk),
            'shared_sections': ['IDENTIFICATION', 'INVENTORY', 'BIRTHS'], 'terms_version': TERMINOS,
            'terms_accepted': True, **cambios,
        }

    def solicitar(self, rancho=None, asociacion=None, dueno=None, **cambios):
        respuesta = self.post(dueno or self.dueno_a, self.url_afiliaciones(rancho or self.rancho_a),
                              self.cuerpo_alta(asociacion or self.s1, **cambios))
        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        return respuesta.json()['data']

    def resolver(self, solicitud, decision='APPROVE', admin=None, asociacion=None, **cambios):
        asociacion = asociacion or self.s1
        version = Solicitud.objects.get(pk=solicitud['id']).version
        return self.post(admin or self.admin_s1, self.url_resolver(asociacion, solicitud['id']), {
            'operation_id': str(uuid.uuid4()), 'base_version': version, 'decision': decision, 'motivo': MOTIVO,
            **cambios,
        })

    def afiliar(self, rancho=None, asociacion=None, dueno=None, admin=None, secciones=None):
        cambios = {'shared_sections': secciones} if secciones is not None else {}
        solicitud = self.solicitar(rancho, asociacion, dueno, **cambios)
        respuesta = self.resolver(solicitud, admin=admin, asociacion=asociacion)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        return Afiliacion.objects.get(pk=solicitud['resource_id'])

    def pedir_baja(self, afiliacion, dueno=None, rancho=None, **cambios):
        afiliacion.refresh_from_db()
        return self.post(dueno or self.dueno_a, self.url_baja(rancho or self.rancho_a, afiliacion.pk), {
            'operation_id': str(uuid.uuid4()), 'base_version': afiliacion.version, 'motivo': MOTIVO, **cambios,
        })

    def confirmar(self, solicitud_id, admin=None, asociacion=None, **cambios):
        version = Solicitud.objects.get(pk=solicitud_id).version
        return self.post(admin or self.admin_s1, self.url_confirmar(asociacion or self.s1, solicitud_id), {
            'operation_id': str(uuid.uuid4()), 'base_version': version, 'motivo': MOTIVO, **cambios,
        })

    def vencer(self, afiliacion, hace=timedelta(hours=1)):
        """Simula que el plazo ya se cumplió (no se puede esperar cinco días hábiles)."""
        limite = timezone.now() - hace
        Afiliacion.objects.filter(pk=afiliacion.pk).update(
            withdrawal_requested_at=limite - timedelta(days=7), withdrawal_due_at=limite,
        )
        afiliacion.refresh_from_db()
        return limite

    def assert_error(self, respuesta, estado, codigo):
        self.assertEqual(respuesta.status_code, estado, respuesta.content)
        cuerpo = respuesta.json()
        self.assertIs(cuerpo['success'], False)
        self.assertNotIn('data', cuerpo)
        self.assertEqual(cuerpo['error']['code'], codigo)
        self.assertEqual(cuerpo['meta']['request_id'], respuesta['X-Request-ID'])
        return cuerpo['error']

    def eventos(self, registro):
        return list(Auditoria.objects.filter(resource_id=registro.pk).order_by('recorded_at', 'id'))


# --- Alta ---------------------------------------------------------------------------------


class AltaAfiliacionTests(BaseAfiliacion):
    def test_el_dueno_solicita_y_recibe_una_solicitud_pendiente(self):
        cuerpo = self.cuerpo_alta(self.s1, shared_sections=['HEALTH'])
        respuesta = self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo)
        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        datos = respuesta.json()
        self.assertEqual(datos['meta']['request_id'], respuesta['X-Request-ID'])
        self.assertEqual(datos['meta']['receipt']['operation_id'], cuerpo['operation_id'])
        self.assertEqual(datos['meta']['receipt']['status'], 'CONFIRMED')
        solicitud = datos['data']
        self.assertEqual((solicitud['kind'], solicitud['status']), ('AFFILIATION', 'PENDING'))
        self.assertEqual(solicitud['requested_by'], {'id': str(self.dueno_a.public_id), 'nombre': 'Dueña QA A'})
        self.assertIsNone(solicitud['resolved_by'])
        afiliacion = Afiliacion.objects.get(pk=solicitud['resource_id'])
        self.assertEqual(afiliacion.status, 'PENDING')
        # Las institucionales siempre; la opcional pedida se conserva.
        self.assertEqual(afiliacion.shared_sections,
                         ['IDENTIFICATION', 'INVENTORY', 'BIRTHS', 'FILIATION', 'PROCEDURES', 'HEALTH'])
        self.assertEqual(afiliacion.terms_version, TERMINOS)
        self.assertEqual([e.action for e in self.eventos(afiliacion)], ['CREATE'])
        self.assertEqual([e.action for e in self.eventos(Solicitud.objects.get(pk=solicitud['id']))], ['CREATE'])

    def test_a02_el_rancho_opera_con_solicitud_pendiente_o_rechazada(self):
        antes = Ranch.objects.filter(pk=self.rancho_a.pk).values().get()
        vinculos = set(Vinculo.objects.values_list('pk', 'status', 'profile'))
        madre = Animal.objects.create(sex='FEMALE', breed_code='PELIBUEY', color_code='BLANCO',
                                      registered_at=self.desde, created_by=self.dueno_a)
        EstanciaAnimal.objects.create(animal=madre, ranch=self.rancho_a, entry_date=date(2026, 1, 1),
                                      entry_reason='COMPRA', custodian=self.dueno_a, created_by=self.dueno_a)

        def parto(folio):
            create_birth_atomic(author=self.dueno_a, device_id=uuid.uuid4(), ranch=self.rancho_a, mother=madre,
                                operation_id=uuid.uuid4(), payload={
                                    'effective_date': '2026-11-10', 'offspring': [{
                                        'client_ref': str(uuid.uuid4()), 'folio': folio, 'sex': 'FEMALE',
                                        'birth_condition': 'LIVE', 'birth_weight': '3.10'}]})

        solicitud = self.solicitar()
        parto('QA-A02-1')  # Con la solicitud pendiente el rancho sigue operando.
        self.assertEqual(self.resolver(solicitud, 'REJECT').status_code, 200)
        parto('QA-A02-2')  # Y también con la solicitud rechazada.
        self.assertEqual(Ranch.objects.filter(pk=self.rancho_a.pk).values().get(), antes)
        self.assertEqual(set(Vinculo.objects.values_list('pk', 'status', 'profile')), vinculos)
        self.assertEqual(Parto.objects.filter(ranch=self.rancho_a).count(), 2)

    def test_a02_la_afiliacion_no_da_acceso_al_veterinario_de_la_asociacion(self):
        vinculos = Vinculo.objects.count()
        afiliacion = self.afiliar()
        self.assertEqual(Vinculo.objects.count(), vinculos)
        self.assertFalse(Vinculo.objects.filter(user=self.vet_s1, scope_type='RANCH').exists())
        self.assert_error(self.get(self.vet_s1, self.url_afiliaciones(self.rancho_a)), 404, 'NOT_FOUND')
        self.assert_error(self.get(self.vet_s1, self.url_ranchos(self.s1)), 403, 'PERMISSION_DENIED')
        self.assertEqual(afiliacion.status, 'ACTIVE')

    def test_a03_trabajador_del_rancho_no_puede_solicitar(self):
        respuesta = self.post(self.trabajador_a, self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s1))
        self.assert_error(respuesta, 403, 'PERMISSION_DENIED')
        self.assertFalse(Afiliacion.objects.exists())
        self.assertFalse(Operacion.objects.exists())

    def test_a03_dueno_de_otro_rancho_recibe_404_sin_datos(self):
        for url in (self.url_afiliaciones(self.rancho_a), f'/api/v1/ranches/{uuid.uuid4()}/affiliations/'):
            with self.subTest(url=url):
                error = self.assert_error(self.post(self.dueno_b, url, self.cuerpo_alta(self.s1)), 404, 'NOT_FOUND')
                self.assertEqual(error['details'], [])
                self.assert_error(self.get(self.dueno_b, url), 404, 'NOT_FOUND')
        self.assertFalse(Afiliacion.objects.exists())

    def test_uuid_mal_formado_o_no_v4_en_la_ruta_es_404(self):
        for rancho in ('123', 'no-es-uuid', str(uuid.uuid1()), str(self.rancho_a.pk).replace('-', '')):
            with self.subTest(rancho=rancho):
                self.assert_error(self.get(self.dueno_a, f'/api/v1/ranches/{rancho}/affiliations/'), 404, 'NOT_FOUND')
        mayusculas = str(self.rancho_a.pk).upper()
        self.assertEqual(self.get(self.dueno_a, f'/api/v1/ranches/{mayusculas}/affiliations/').status_code, 200)

    def test_dueno_oficial_sin_vinculo_vigente_no_basta(self):
        Vinculo.objects.filter(user=self.dueno_a).update(status='REVOKED')
        self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s1)),
                          404, 'NOT_FOUND')

    def test_vinculo_vencido_o_futuro_no_autoriza(self):
        ahora = timezone.now()
        for valid_from, valid_until in ((ahora - timedelta(days=9), ahora - timedelta(days=1)),
                                        (ahora + timedelta(days=1), None)):
            with self.subTest(valid_from=valid_from):
                Vinculo.objects.filter(user=self.codueno_a).update(valid_from=valid_from, valid_until=valid_until)
                self.assert_error(self.post(self.codueno_a, self.url_afiliaciones(self.rancho_a),
                                            self.cuerpo_alta(self.s1)), 404, 'NOT_FOUND')

    def test_cuenta_suspendida_o_sin_sesion_no_autoriza(self):
        User.objects.filter(pk=self.dueno_a.pk).update(status='SUSPENDED')
        self.dueno_a.refresh_from_db()
        self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s1)),
                          401, 'AUTHENTICATION_REQUIRED')
        # Con el autenticador JWT de API-006 la respuesta ya es el 401 del contrato.
        anonimo = APIClient()
        respuesta = anonimo.post(self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s1), format='json')
        self.assert_error(respuesta, 401, 'AUTHENTICATION_REQUIRED')

    def test_terminos_no_aceptados_o_con_tipo_incorrecto(self):
        for valor, codigo in ((False, 'INVALID_VALUE'), ('true', 'INVALID_FORMAT'), (1, 'INVALID_FORMAT')):
            with self.subTest(valor=valor):
                respuesta = self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a),
                                      self.cuerpo_alta(self.s1, terms_accepted=valor))
                error = self.assert_error(respuesta, 400, 'VALIDATION_ERROR')
                self.assertEqual(error['details'], [{'field': 'terms_accepted', 'code': codigo,
                                                     'message': error['details'][0]['message']}])
        self.assertFalse(Afiliacion.objects.exists())

    def test_version_de_condiciones_distinta_de_la_vigente(self):
        cuerpo = self.cuerpo_alta(self.s1, terms_version='0.9')
        respuesta = self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo)
        error = self.assert_error(respuesta, 400, 'VALIDATION_ERROR')
        self.assertEqual([(d['field'], d['code']) for d in error['details']], [('terms_version', 'INVALID_VALUE')])
        # Rechazo de negocio con acuse durable, como «asociación inexistente».
        self.assertEqual(respuesta.json()['meta']['receipt']['status'], 'REJECTED')
        self.assertEqual(Operacion.objects.get(operation_id=cuerpo['operation_id']).status, 'REJECTED')

    def test_version_de_condiciones_de_mas_de_32_caracteres(self):
        cuerpo = self.cuerpo_alta(self.s1, terms_version='x' * 33)
        error = self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo),
                                  400, 'VALIDATION_ERROR')
        self.assertEqual([(d['field'], d['code']) for d in error['details']], [('terms_version', 'OUT_OF_RANGE')])
        self.assertFalse(Operacion.objects.exists())

    def test_version_de_condiciones_de_32_caracteres_cabe_en_el_tipo(self):
        # DOC-002 §1.6.2.B: VersionCatalogo de 1–32. Una versión de ese largo que no es la vigente
        # es un rechazo de negocio con acuse, no un error de forma.
        cuerpo = self.cuerpo_alta(self.s1, terms_version='x' * 32)
        respuesta = self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo)
        error = self.assert_error(respuesta, 400, 'VALIDATION_ERROR')
        self.assertEqual([(d['field'], d['code']) for d in error['details']], [('terms_version', 'INVALID_VALUE')])
        self.assertEqual(respuesta.json()['meta']['receipt']['status'], 'REJECTED')
        with override_settings(AFFILIATION_TERMS_VERSION='v' * 32):
            aceptada = self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a),
                                 self.cuerpo_alta(self.s1, terms_version='v' * 32))
        self.assertEqual(aceptada.status_code, 201, aceptada.content)
        self.assertEqual(Afiliacion.objects.get().terms_version, 'v' * 32)

    @override_settings(AFFILIATION_TERMS_VERSION='')
    def test_sin_condiciones_publicadas_responde_503(self):
        self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s1)),
                          503, 'SERVICE_UNAVAILABLE')
        self.assertFalse(Afiliacion.objects.exists())

    def test_secciones_desconocidas_repetidas_o_mal_tipadas(self):
        casos = (
            (['IDENTIFICATION', 'CLINICA'], [('shared_sections[1]', 'INVALID_VALUE')]),
            (['HEALTH', 'HEALTH'], [('shared_sections[1]', 'INVALID_VALUE')]),
            (['identification'], [('shared_sections[0]', 'INVALID_VALUE')]),
            ([7], [('shared_sections[0]', 'INVALID_FORMAT')]),
            ('HEALTH', [('shared_sections', 'INVALID_FORMAT')]),
        )
        for secciones, esperado in casos:
            with self.subTest(secciones=secciones):
                error = self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a),
                                                    self.cuerpo_alta(self.s1, shared_sections=secciones)),
                                          400, 'VALIDATION_ERROR')
                self.assertEqual([(d['field'], d['code']) for d in error['details']], esperado)

    def test_lista_vacia_de_secciones_conserva_el_expediente_institucional(self):
        solicitud = self.solicitar(shared_sections=[])
        self.assertEqual(Afiliacion.objects.get(pk=solicitud['resource_id']).shared_sections,
                         list(A.SECCIONES_INSTITUCIONALES))

    def test_campos_no_enumerados_o_faltantes(self):
        error = self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a),
                                            self.cuerpo_alta(self.s1, status='ACTIVE')), 400, 'VALIDATION_ERROR')
        self.assertIn('status', [d['field'] for d in error['details']])
        cuerpo = self.cuerpo_alta(self.s1)
        del cuerpo['operation_id']
        error = self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo),
                                  400, 'VALIDATION_ERROR')
        self.assertEqual([(d['field'], d['code']) for d in error['details']], [('operation_id', 'REQUIRED')])
        for operacion in (str(uuid.uuid1()), 'abc', 5):
            with self.subTest(operacion=operacion):
                error = self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a),
                                                    self.cuerpo_alta(self.s1, operation_id=operacion)),
                                          400, 'VALIDATION_ERROR')
                self.assertEqual([(d['field'], d['code']) for d in error['details']], [('operation_id', 'INVALID_FORMAT')])

    def test_asociacion_inexistente_o_no_activa(self):
        error = self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a),
                                            self.cuerpo_alta(self.s1, association_id=str(uuid.uuid4()))),
                                  400, 'VALIDATION_ERROR')
        self.assertEqual([(d['field'], d['code']) for d in error['details']], [('association_id', 'INVALID_VALUE')])
        Association.objects.filter(pk=self.s2.pk).update(status='SUSPENDED')
        self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s2)),
                          409, 'STATE_CONFLICT')
        self.assertFalse(Afiliacion.objects.exists())

    def test_segunda_afiliacion_con_una_activa_es_409(self):
        self.afiliar()
        self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s2)),
                          409, 'STATE_CONFLICT')
        self.assertEqual(Afiliacion.objects.filter(ranch=self.rancho_a).count(), 1)

    def test_otra_solicitud_pendiente_con_la_misma_asociacion_es_409(self):
        self.solicitar()
        self.assert_error(self.post(self.codueno_a, self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s1)),
                          409, 'STATE_CONFLICT')
        # Con otra asociación sí puede quedar pendiente.
        self.solicitar(asociacion=self.s2)

    def test_repetir_la_operacion_devuelve_el_mismo_resultado(self):
        cuerpo = self.cuerpo_alta(self.s1)
        primera = self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo)
        segunda = self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo)
        self.assertEqual((primera.status_code, segunda.status_code), (201, 201))
        self.assertEqual(primera.json()['data']['id'], segunda.json()['data']['id'])
        self.assertNotEqual(primera['X-Request-ID'], segunda['X-Request-ID'])
        self.assertEqual(Afiliacion.objects.count(), 1)
        self.assertEqual(Auditoria.objects.filter(action='CREATE').count(), 2)
        otra = self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), {**cuerpo, 'shared_sections': ['HEALTH']})
        self.assert_error(otra, 409, 'IDEMPOTENCY_CONFLICT')
        self.assertEqual(Afiliacion.objects.count(), 1)

    def test_un_conflicto_queda_como_resultado_durable_de_la_operacion(self):
        self.afiliar()
        cuerpo = self.cuerpo_alta(self.s2)
        self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo), 409, 'STATE_CONFLICT')
        operacion = Operacion.objects.get(operation_id=cuerpo['operation_id'])
        self.assertEqual((operacion.status, operacion.safe_error['code']), ('CONFLICT', 'STATE_CONFLICT'))
        self.assertIsNone(operacion.device_id)
        self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo), 409, 'STATE_CONFLICT')

    def test_la_restriccion_de_la_base_se_traduce_a_409_con_acuse(self):
        """Último resguardo: si los bloqueos no lo hubieran evitado, la restricción única responde 409."""
        self.solicitar()
        cuerpo = self.cuerpo_alta(self.s1)
        nombres = []
        original = A._nombre_restriccion

        def espiar(exc):
            nombres.append(original(exc))
            return nombres[-1]

        # Sin el estado bloqueado, la acción no ve la petición pendiente y llega a la base.
        with mock.patch.object(A, '_bloquear', return_value=({}, {})), \
                mock.patch.object(A, '_nombre_restriccion', side_effect=espiar):
            respuesta = self.post(self.codueno_a, self.url_afiliaciones(self.rancho_a), cuerpo)
        self.assert_error(respuesta, 409, 'STATE_CONFLICT')
        self.assertEqual(nombres, ['uniq_pending_afiliacion_ranch_association'])
        self.assertEqual(respuesta.json()['meta']['receipt']['status'], 'CONFLICT')
        self.assertEqual(Afiliacion.objects.filter(ranch=self.rancho_a, association=self.s1).count(), 1)
        self.assertEqual(Operacion.objects.get(operation_id=cuerpo['operation_id']).status, 'CONFLICT')


# --- Política de API-009: catálogo de perfiles y permisos concedidos en el vínculo ------------


class PoliticaApi009Tests(BaseAfiliacion):
    """Cada ruta exige su permiso en el techo del perfil y concedido en ``Vinculo.permissions``."""

    def conceder(self, usuario, permisos, **filtro):
        actualizados = Vinculo.objects.filter(user=usuario, **filtro).update(permissions=sorted(permisos))
        self.assertEqual(actualizados, 1)

    def techo(self, perfil):
        return {permiso.value for permiso in PROFILE_CATALOG['1.0'][perfil].max_permissions}

    def test_el_dueno_necesita_affiliation_request_concedido_para_pedir_el_alta(self):
        self.conceder(self.dueno_a, self.techo('OWNER') - {'affiliation.request'})
        self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s1)),
                          403, 'PERMISSION_DENIED')
        self.assertFalse(Afiliacion.objects.exists())
        self.conceder(self.dueno_a, {'affiliation.request'})
        self.solicitar()

    def test_un_perfil_sin_permisos_concedidos_no_autoriza_nada(self):
        self.conceder(self.dueno_a, [])
        self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s1)),
                          403, 'PERMISSION_DENIED')
        self.assert_error(self.get(self.dueno_a, self.url_afiliaciones(self.rancho_a)), 403, 'PERMISSION_DENIED')

    def test_un_permiso_concedido_fuera_del_techo_del_perfil_no_vale(self):
        self.conceder(self.trabajador_a, self.techo('WORKER') | {'affiliation.request', 'affiliation.request_withdrawal'})
        self.assert_error(self.post(self.trabajador_a, self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s1)),
                          403, 'PERMISSION_DENIED')

    def test_la_baja_exige_affiliation_request_withdrawal_y_no_basta_el_permiso_de_alta(self):
        afiliacion = self.afiliar()
        self.conceder(self.codueno_a, self.techo('OWNER') - {'affiliation.request_withdrawal'})
        self.assert_error(self.pedir_baja(afiliacion, dueno=self.codueno_a), 403, 'PERMISSION_DENIED')
        self.assertFalse(Solicitud.objects.filter(kind='WITHDRAWAL').exists())
        self.assertEqual(self.pedir_baja(afiliacion).status_code, 202)

    def test_el_historial_del_dueno_exige_ranch_read(self):
        self.solicitar()
        self.conceder(self.dueno_a, self.techo('OWNER') - {'ranch.read'})
        self.assert_error(self.get(self.dueno_a, self.url_afiliaciones(self.rancho_a)), 403, 'PERMISSION_DENIED')
        self.assertEqual(self.get(self.codueno_a, self.url_afiliaciones(self.rancho_a)).status_code, 200)

    def test_cada_ruta_de_la_asociacion_exige_su_propio_permiso(self):
        afiliacion = self.afiliar()
        pendiente = self.solicitar(rancho=self.rancho_b, dueno=self.dueno_b)
        rutas = {
            'affiliation.resolve': self.url_solicitudes(self.s1),
            'affiliation.read_shared': self.url_ranchos(self.s1),
        }
        for permiso, url in rutas.items():
            with self.subTest(sin=permiso):
                self.conceder(self.admin_s1, self.techo('ASSOCIATION_ADMIN') - {permiso})
                self.assert_error(self.get(self.admin_s1, url), 403, 'PERMISSION_DENIED')
                for otro, otra_url in rutas.items():
                    if otro != permiso:
                        self.assertEqual(self.get(self.admin_s1, otra_url).status_code, 200)
        self.conceder(self.admin_s1, self.techo('ASSOCIATION_ADMIN') - {'affiliation.resolve'})
        self.assert_error(self.resolver(pendiente), 403, 'PERMISSION_DENIED')
        self.assertEqual(Solicitud.objects.get(pk=pendiente['id']).status, 'PENDING')
        # Sin affiliation.resolve tampoco alcanza el historial vivo del rancho por la vía institucional.
        self.assert_error(self.get(self.admin_s1, self.url_afiliaciones(self.rancho_a)), 404, 'NOT_FOUND')
        self.assertEqual(Afiliacion.objects.get(pk=afiliacion.pk).status, 'ACTIVE')

    def test_el_expediente_congelado_exige_affiliation_read_frozen_archive(self):
        afiliacion = self.afiliar()
        baja = self.pedir_baja(afiliacion).json()['data']
        self.assertEqual(self.confirmar(baja['withdrawal_request_id']).status_code, 200)
        self.conceder(self.admin_s1, self.techo('ASSOCIATION_ADMIN') - {'affiliation.read_frozen_archive'})
        self.assert_error(self.get(self.admin_s1, self.url_archivo(self.s1, afiliacion.pk)), 403, 'PERMISSION_DENIED')
        self.conceder(self.admin_s1, {'affiliation.read_frozen_archive'})
        self.assertEqual(self.get(self.admin_s1, self.url_archivo(self.s1, afiliacion.pk)).status_code, 200)

    def test_tecnico_y_veterinaria_con_el_permiso_concedido_siguen_en_403_sin_acreditacion(self):
        self.afiliar()
        for usuario, perfil in ((self.tecnico_s1, 'EVALUATOR_TECH'), (self.vet_s1, 'ASSOCIATION_VET')):
            with self.subTest(perfil=perfil):
                self.assertIn('affiliation.read_shared', Vinculo.objects.get(user=usuario).permissions)
                self.assert_error(self.get(usuario, self.url_ranchos(self.s1)), 403, 'PERMISSION_DENIED')
                self.assert_error(self.get(usuario, self.url_solicitudes(self.s1)), 403, 'PERMISSION_DENIED')

    def test_un_perfil_que_no_esta_en_el_catalogo_no_autoriza(self):
        # Códigos de DOC-002 §1.6.2 que el catálogo de API-009 no reconoce.
        for perfil in ('EVALUATOR', 'ASSOCIATION_VETERINARIAN', 'PERFIL_INVENTADO'):
            with self.subTest(perfil=perfil):
                Vinculo.objects.filter(user=self.admin_s1).update(profile=perfil)
                self.assert_error(self.get(self.admin_s1, self.url_solicitudes(self.s1)), 403, 'PERMISSION_DENIED')

    def retirando_permisos(self, usuario):
        """Simula que el permiso se retira después de la comprobación de la vista y antes de guardar."""
        original = A._bloquear

        def bloquear(rancho_id):
            Vinculo.objects.filter(user=usuario).update(permissions=[])
            return original(rancho_id)

        return mock.patch.object(A, '_bloquear', bloquear)

    def test_la_autorizacion_se_repite_dentro_de_la_transaccion(self):
        """ADR-004: «las comprobaciones de una transición sensible se repiten al guardar»."""
        afiliacion = self.afiliar()
        pendiente = self.solicitar(rancho=self.rancho_b, dueno=self.dueno_b)
        version_pendiente = Solicitud.objects.get(pk=pendiente['id']).version

        def cuerpo(**campos):
            return {'operation_id': str(uuid.uuid4()), 'motivo': MOTIVO, **campos}

        casos = (
            ('alta', self.dueno_b, 'OWNER', self.url_afiliaciones(self.rancho_b), self.cuerpo_alta(self.s2)),
            ('baja', self.dueno_a, 'OWNER', self.url_baja(self.rancho_a, afiliacion.pk),
             cuerpo(base_version=afiliacion.version)),
            ('resolver', self.admin_s1, 'ASSOCIATION_ADMIN', self.url_resolver(self.s1, pendiente['id']),
             cuerpo(base_version=version_pendiente, decision='APPROVE')),
        )
        for nombre, usuario, perfil, url, entrada in casos:
            with self.subTest(accion=nombre):
                antes = (Afiliacion.objects.count(), Solicitud.objects.count(), Auditoria.objects.count())
                with self.retirando_permisos(usuario):
                    self.assert_error(self.post(usuario, url, entrada), 403, 'PERMISSION_DENIED')
                # Una denegación no deja acuse ni cambio.
                self.assertFalse(Operacion.objects.filter(operation_id=entrada['operation_id']).exists())
                self.assertEqual((Afiliacion.objects.count(), Solicitud.objects.count(), Auditoria.objects.count()), antes)
                self.conceder(usuario, self.techo(perfil))
        afiliacion.refresh_from_db()
        self.assertEqual(afiliacion.status, 'ACTIVE')
        self.assertEqual(Solicitud.objects.get(pk=pendiente['id']).status, 'PENDING')
        # Confirmación de la baja: el revisor pierde el permiso entre la vista y el guardado.
        baja = self.pedir_baja(afiliacion).json()['data']
        entrada = cuerpo(base_version=Solicitud.objects.get(pk=baja['withdrawal_request_id']).version)
        with self.retirando_permisos(self.admin_s1):
            self.assert_error(self.post(self.admin_s1, self.url_confirmar(self.s1, baja['withdrawal_request_id']), entrada),
                              403, 'PERMISSION_DENIED')
        self.assertFalse(Operacion.objects.filter(operation_id=entrada['operation_id']).exists())
        afiliacion.refresh_from_db()
        self.assertEqual(afiliacion.status, 'WITHDRAWAL_PENDING')
        self.assertFalse(ArchivoAfiliacion.objects.exists())

    def test_la_politica_nunca_usa_staff_ni_superusuario(self):
        intruso = self.usuario('Personal QA sin vínculo')
        User.objects.filter(pk=intruso.pk).update(is_staff=True, is_superuser=True)
        intruso.refresh_from_db()
        self.assert_error(self.get(intruso, self.url_afiliaciones(self.rancho_a)), 404, 'NOT_FOUND')
        self.assert_error(self.get(intruso, self.url_solicitudes(self.s1)), 404, 'NOT_FOUND')
        self.assert_error(self.post(intruso, self.url_afiliaciones(self.rancho_a), self.cuerpo_alta(self.s1)),
                          404, 'NOT_FOUND')

    def test_cuenta_suspendida_recibe_lo_mismo_exista_o_no_el_recurso(self):
        User.objects.filter(pk=self.admin_s1.pk).update(status='SUSPENDED')
        self.admin_s1.refresh_from_db()
        for url in (self.url_solicitudes(self.s1), self.url_solicitudes(self.s2),
                    self.url_afiliaciones(self.rancho_a), self.url_ranchos(self.s1)):
            with self.subTest(url=url):
                # 401 del contrato, que el autenticador JWT de API-006 ya entrega como tal.
                self.assert_error(self.get(self.admin_s1, url), 401, 'AUTHENTICATION_REQUIRED')


# --- Acuses de ADR-005 ------------------------------------------------------------------------


class AcuseTests(BaseAfiliacion):
    def enviar_dos_veces(self, usuario, url, cuerpo):
        return self.post(usuario, url, cuerpo), self.post(usuario, url, cuerpo)

    def assert_mismo_error_y_acuse(self, primera, segunda, estado, codigo, estado_acuse, operation_id):
        for respuesta in (primera, segunda):
            self.assert_error(respuesta, estado, codigo)
        cuerpo_1, cuerpo_2 = primera.json(), segunda.json()
        self.assertEqual(cuerpo_1['error'], cuerpo_2['error'])
        self.assertEqual(cuerpo_1['meta']['receipt'], cuerpo_2['meta']['receipt'])
        self.assertNotEqual(cuerpo_1['meta']['request_id'], cuerpo_2['meta']['request_id'])
        acuse = cuerpo_1['meta']['receipt']
        self.assertEqual((acuse['operation_id'], acuse['status'], acuse['resource_id']),
                         (operation_id, estado_acuse, None))
        self.assertTrue(acuse['received_at'].endswith('Z'))
        return acuse

    def test_conflicto_409_lleva_acuse_conflict_y_la_repeticion_devuelve_lo_mismo(self):
        self.afiliar()
        cuerpo = self.cuerpo_alta(self.s2)
        primera, segunda = self.enviar_dos_veces(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo)
        self.assert_mismo_error_y_acuse(primera, segunda, 409, 'STATE_CONFLICT', 'CONFLICT', cuerpo['operation_id'])
        self.assertEqual(Operacion.objects.filter(operation_id=cuerpo['operation_id']).count(), 1)

    def test_rechazo_400_lleva_acuse_rejected_y_la_repeticion_devuelve_lo_mismo(self):
        cuerpo = self.cuerpo_alta(self.s1, association_id=str(uuid.uuid4()))
        primera, segunda = self.enviar_dos_veces(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo)
        self.assert_mismo_error_y_acuse(primera, segunda, 400, 'VALIDATION_ERROR', 'REJECTED', cuerpo['operation_id'])
        self.assertEqual(primera.json()['error']['details'][0]['field'], 'association_id')
        self.assertFalse(Afiliacion.objects.exists())

    def test_conflicto_de_version_en_la_baja_lleva_acuse(self):
        afiliacion = self.afiliar()
        cuerpo = {'operation_id': str(uuid.uuid4()), 'base_version': 1, 'motivo': MOTIVO}
        primera, segunda = self.enviar_dos_veces(self.dueno_a, self.url_baja(self.rancho_a, afiliacion.pk), cuerpo)
        self.assert_mismo_error_y_acuse(primera, segunda, 409, 'VERSION_CONFLICT', 'CONFLICT', cuerpo['operation_id'])

    def test_conflicto_de_idempotencia_no_es_un_resultado_de_negocio_y_no_lleva_acuse(self):
        cuerpo = self.cuerpo_alta(self.s1)
        self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo)
        respuesta = self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), {**cuerpo, 'shared_sections': ['HEALTH']})
        self.assert_error(respuesta, 409, 'IDEMPOTENCY_CONFLICT')
        self.assertNotIn('receipt', respuesta.json()['meta'])

    def test_la_baja_responde_202_con_acuse_under_review_y_la_confirmacion_con_confirmed(self):
        afiliacion = self.afiliar()
        cuerpo = {'operation_id': str(uuid.uuid4()), 'base_version': afiliacion.version, 'motivo': MOTIVO}
        primera, segunda = self.enviar_dos_veces(self.dueno_a, self.url_baja(self.rancho_a, afiliacion.pk), cuerpo)
        self.assertEqual((primera.status_code, segunda.status_code), (202, 202), primera.content)
        acuse = primera.json()['meta']['receipt']
        self.assertEqual(acuse, segunda.json()['meta']['receipt'])
        self.assertEqual(primera.json()['data'], segunda.json()['data'])
        self.assertEqual((acuse['status'], acuse['resource_id']),
                         ('UNDER_REVIEW', primera.json()['data']['withdrawal_request_id']))
        self.assertEqual(Operacion.objects.get(operation_id=cuerpo['operation_id']).status, 'UNDER_REVIEW')
        self.assertEqual(Solicitud.objects.filter(kind='WITHDRAWAL').count(), 1)
        confirmada = self.confirmar(primera.json()['data']['withdrawal_request_id'])
        self.assertEqual(confirmada.status_code, 200, confirmada.content)
        self.assertEqual(confirmada.json()['meta']['receipt']['status'], 'CONFIRMED')

    def baja_recibida(self):
        afiliacion = self.afiliar()
        cuerpo = {'operation_id': str(uuid.uuid4()), 'base_version': afiliacion.version, 'motivo': MOTIVO}
        url = self.url_baja(self.rancho_a, afiliacion.pk)
        primera = self.post(self.dueno_a, url, cuerpo)
        self.assertEqual((primera.status_code, primera.json()['meta']['receipt']['status']), (202, 'UNDER_REVIEW'))
        return afiliacion, url, cuerpo, primera

    def assert_baja_repetida_ya_efectiva(self, url, cuerpo, primera):
        """ADR-005: si el resultado cambia, la repetición devuelve el acuse actualizado y su estado HTTP."""
        repetida = self.post(self.dueno_a, url, cuerpo)
        self.assertEqual(repetida.status_code, 200, repetida.content)
        solicitud = Solicitud.objects.get(pk=primera.json()['data']['withdrawal_request_id'])
        operacion = Operacion.objects.get(operation_id=cuerpo['operation_id'])
        self.assertEqual((operacion.status, operacion.resource_id, operacion.resource_version),
                         ('CONFIRMED', solicitud.pk, solicitud.version))
        acuse = repetida.json()['meta']['receipt']
        self.assertEqual(acuse, {**primera.json()['meta']['receipt'], 'status': 'CONFIRMED',
                                 'resource_version': solicitud.version})
        datos = repetida.json()['data']
        self.assertEqual((datos['withdrawal_request_id'], datos['request']['status'], datos['resource']['status']),
                         (str(solicitud.pk), 'APPROVED', 'ENDED'))
        self.assertEqual(Solicitud.objects.filter(kind='WITHDRAWAL').count(), 1)
        self.assertEqual(ArchivoAfiliacion.objects.count(), 1)
        # El historial del acuse se conserva en la bitácora, una sola vez.
        return Auditoria.objects.get(resource_id=operacion.pk)

    def test_el_acuse_de_la_baja_pasa_a_confirmed_al_confirmarse_la_salida(self):
        _, url, cuerpo, primera = self.baja_recibida()
        self.assertEqual(self.confirmar(primera.json()['data']['withdrawal_request_id']).status_code, 200)
        evento = self.assert_baja_repetida_ya_efectiva(url, cuerpo, primera)
        self.assertEqual((evento.action, evento.actor_type, evento.actor_id, evento.before_version, evento.after_version),
                         ('UPDATE', 'USER', self.admin_s1.pk, 1, 2))
        cambio = next(c for c in evento.changes if c['field'] == 'status')
        self.assertEqual((cambio['before'], cambio['after']), ('UNDER_REVIEW', 'CONFIRMED'))

    def test_el_acuse_de_la_baja_pasa_a_confirmed_al_vencer_el_plazo(self):
        afiliacion, url, cuerpo, primera = self.baja_recibida()
        self.vencer(afiliacion)
        call_command('vencer_bajas_afiliacion', stdout=StringIO())
        evento = self.assert_baja_repetida_ya_efectiva(url, cuerpo, primera)
        self.assertEqual((evento.action, evento.actor_type, evento.actor_id, evento.system_rule),
                         ('UPDATE', 'SYSTEM', None, A.REGLA_VENCIMIENTO))

    def test_repetir_la_baja_tras_el_plazo_registra_el_termino_y_devuelve_el_acuse_actualizado(self):
        afiliacion, url, cuerpo, primera = self.baja_recibida()
        limite = self.vencer(afiliacion)
        self.assert_baja_repetida_ya_efectiva(url, cuerpo, primera)
        afiliacion.refresh_from_db()
        self.assertEqual((afiliacion.status, afiliacion.ended_at), ('ENDED', limite))

    def test_alta_y_resolucion_aplicadas_llevan_acuse_confirmed(self):
        cuerpo = self.cuerpo_alta(self.s1)
        alta = self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo)
        self.assertEqual((alta.status_code, alta.json()['meta']['receipt']['status']), (201, 'CONFIRMED'))
        resolucion = self.resolver(alta.json()['data'])
        self.assertEqual((resolucion.status_code, resolucion.json()['meta']['receipt']['status']), (200, 'CONFIRMED'))


# --- Operacion en línea: sin dispositivo y con resultado (restricción de API-011) -------------


class OperacionEnLineaTests(BaseAfiliacion):
    def operacion(self, kind, device_id=None, response_data=None):
        return Operacion.objects.create(
            operation_id=uuid.uuid4(), author=self.dueno_a, device_id=device_id, response_data=response_data,
            ranch=self.rancho_a, kind=kind, normalized_fingerprint='f' * 64, status='RECEIVED',
            received_at=timezone.now(),
        )

    def test_sin_dispositivo_ni_resultado_en_linea_falla_en_la_base(self):
        for kind in ('BIRTH_CREATE', *A.TIPOS_OPERACION.values()):
            with self.subTest(kind=kind), self.assertRaises(IntegrityError) as contexto, transaction.atomic():
                self.operacion(kind)
            self.assertIn('operation_device_or_online_result', str(contexto.exception))
        self.assertEqual(self.operacion('BIRTH_CREATE', uuid.uuid4()).kind, 'BIRTH_CREATE')

    def test_la_operacion_aplicada_guarda_el_tramite_y_la_afiliacion_como_resultado_en_linea(self):
        cuerpo = self.cuerpo_alta(self.s1)
        respuesta = self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo)
        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        operacion = Operacion.objects.get(operation_id=cuerpo['operation_id'])
        afiliacion = Afiliacion.objects.get()
        self.assertIsNone(operacion.device_id)
        self.assertEqual(operacion.response_data,
                         {'request_id': respuesta.json()['data']['id'], 'affiliation_id': str(afiliacion.pk)})

    def test_el_rechazo_guarda_su_error_como_resultado_en_linea(self):
        self.afiliar()
        cuerpo = self.cuerpo_alta(self.s2)
        self.assert_error(self.post(self.dueno_a, self.url_afiliaciones(self.rancho_a), cuerpo), 409, 'STATE_CONFLICT')
        operacion = Operacion.objects.get(operation_id=cuerpo['operation_id'])
        self.assertIsNone(operacion.device_id)
        self.assertEqual(operacion.response_data, {'error': operacion.safe_error})
        self.assertEqual(operacion.safe_error['code'], 'STATE_CONFLICT')

    def test_ninguna_operacion_de_afiliacion_queda_con_el_resultado_en_curso(self):
        afiliacion = self.afiliar()
        self.pedir_baja(afiliacion)
        operaciones = Operacion.objects.filter(kind__in=A.TIPOS_OPERACION.values())
        self.assertEqual(operaciones.count(), 3)
        for operacion in operaciones:
            with self.subTest(kind=operacion.kind):
                self.assertTrue(operacion.response_data)


class ReversionMigracionTests(TransactionTestCase):
    """La reversión de 0013 conserva las operaciones de afiliación ya guardadas."""

    anterior = [('core', '0012_transferproposal_transferproposalmember')]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def test_revertir_no_borra_operaciones_ni_les_inventa_dispositivo(self):
        dueno = User.objects.create_user(username='qa-migracion-afiliacion')
        rancho = Ranch.objects.create(
            name='Rancho QA migración', country='México', state='Jalisco', municipality='Municipio QA',
            locality='Localidad QA', descriptive_location='Instalación ficticia', official_owner=dueno,
        )
        operacion = Operacion.objects.create(
            operation_id=uuid.uuid4(), author=dueno, device_id=None, ranch=rancho, kind='AFFILIATION_WITHDRAW',
            normalized_fingerprint='f' * 64, status='UNDER_REVIEW', received_at=timezone.now(),
            response_data={'request_id': str(uuid.uuid4()), 'affiliation_id': str(uuid.uuid4())},
        )
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(self.anterior)
        with connection.cursor() as cursor:
            cursor.execute('SELECT device_id, status, response_data IS NOT NULL FROM core_operacion WHERE id = %s',
                           [operacion.pk])
            self.assertEqual(cursor.fetchone(), (None, 'UNDER_REVIEW', True))
            tablas = connection.introspection.table_names(cursor)
        self.assertNotIn('core_solicitud', tablas)
        self.assertNotIn('core_archivoafiliacion', tablas)


# --- Resolución --------------------------------------------------------------------------


class ResolucionTests(BaseAfiliacion):
    def test_el_administrador_aprueba_y_queda_una_afiliacion_activa(self):
        solicitud = self.solicitar()
        respuesta = self.resolver(solicitud)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        datos = respuesta.json()['data']
        self.assertEqual(datos['request']['status'], 'APPROVED')
        self.assertEqual(datos['request']['decision'], 'APPROVE')
        self.assertEqual(datos['request']['resolution_reason'], MOTIVO)
        self.assertEqual(datos['request']['resolved_by']['id'], str(self.admin_s1.public_id))
        self.assertEqual(datos['resource']['status'], 'ACTIVE')
        self.assertIsNotNone(datos['resource']['active_from'])
        afiliacion = Afiliacion.objects.get(pk=solicitud['resource_id'])
        self.assertEqual((afiliacion.status, afiliacion.version), ('ACTIVE', 2))
        eventos = self.eventos(afiliacion)
        self.assertEqual([e.action for e in eventos], ['CREATE', 'RESOLVE'])
        resolucion = eventos[1]
        self.assertEqual((resolucion.actor_id, resolucion.reason, resolucion.before_version, resolucion.after_version),
                         (self.admin_s1.pk, MOTIVO, 1, 2))
        self.assertEqual(resolucion.scope, f'association:{self.s1.pk}')
        self.assertEqual(str(resolucion.resolution_id), solicitud['id'])

    def test_rechazo_y_nueva_solicitud_posterior(self):
        solicitud = self.solicitar()
        self.assertEqual(self.resolver(solicitud, 'REJECT').status_code, 200)
        afiliacion = Afiliacion.objects.get(pk=solicitud['resource_id'])
        self.assertEqual(afiliacion.status, 'REJECTED')
        self.assertEqual(Solicitud.objects.get(pk=solicitud['id']).status, 'REJECTED')
        nueva = self.solicitar()
        self.assertNotEqual(nueva['resource_id'], solicitud['resource_id'])

    def test_autoaprobacion_prohibida_aunque_tenga_ambos_vinculos(self):
        self.vincular(self.dueno_a, asociacion=self.s1, perfil='ASSOCIATION_ADMIN')
        solicitud = self.solicitar()
        self.assert_error(self.resolver(solicitud, admin=self.dueno_a), 403, 'PERMISSION_DENIED')
        # Otro dueño del rancho tampoco es revisor independiente.
        self.vincular(self.codueno_a, asociacion=self.s1, perfil='ASSOCIATION_ADMIN')
        self.assert_error(self.resolver(solicitud, admin=self.codueno_a), 403, 'PERMISSION_DENIED')
        self.assertEqual(Solicitud.objects.get(pk=solicitud['id']).status, 'PENDING')

    def test_a03_administrador_de_otra_asociacion_no_resuelve_ni_ve(self):
        solicitud = self.solicitar()
        self.assert_error(self.resolver(solicitud, admin=self.admin_s2), 404, 'NOT_FOUND')
        self.assert_error(self.resolver(solicitud, admin=self.admin_s2, asociacion=self.s2), 404, 'NOT_FOUND')
        self.assert_error(self.get(self.admin_s2, self.url_solicitudes(self.s1)), 404, 'NOT_FOUND')
        self.assertEqual(self.get(self.admin_s2, self.url_solicitudes(self.s2)).json()['data'], [])
        self.assertEqual(Solicitud.objects.get(pk=solicitud['id']).status, 'PENDING')

    def test_tecnico_y_veterinario_de_la_asociacion_no_resuelven(self):
        solicitud = self.solicitar()
        for usuario in (self.tecnico_s1, self.vet_s1):
            with self.subTest(usuario=usuario.nombre):
                self.assert_error(self.resolver(solicitud, admin=usuario), 403, 'PERMISSION_DENIED')
                self.assert_error(self.get(usuario, self.url_solicitudes(self.s1)), 403, 'PERMISSION_DENIED')

    def test_motivo_corto_largo_o_solo_espacios(self):
        solicitud = self.solicitar()
        casos = (('corto', 'OUT_OF_RANGE'), (' ' * 30, 'REQUIRED'), ('a' * 1001, 'OUT_OF_RANGE'),
                 ('   nueve 9  ', 'OUT_OF_RANGE'), (None, 'INVALID_FORMAT'), (10, 'INVALID_FORMAT'))
        for motivo, codigo in casos:
            with self.subTest(motivo=motivo):
                error = self.assert_error(self.resolver(solicitud, motivo=motivo), 400, 'VALIDATION_ERROR')
                self.assertEqual([(d['field'], d['code']) for d in error['details']], [('motivo', codigo)])
        self.assertEqual(Solicitud.objects.get(pk=solicitud['id']).status, 'PENDING')

    def test_el_motivo_cuenta_caracteres_y_se_recorta(self):
        solicitud = self.solicitar()
        motivo = 'ñ' * 1000  # 1,000 caracteres y 2,000 bytes.
        respuesta = self.resolver(solicitud, motivo=f'  {motivo}  ')
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        self.assertEqual(Solicitud.objects.get(pk=solicitud['id']).resolution_reason, motivo)

    def test_decision_desconocida(self):
        solicitud = self.solicitar()
        error = self.assert_error(self.resolver(solicitud, decision='APPROVED'), 400, 'VALIDATION_ERROR')
        self.assertEqual([(d['field'], d['code']) for d in error['details']], [('decision', 'INVALID_VALUE')])

    def test_version_obsoleta_es_409(self):
        solicitud = self.solicitar()
        self.assert_error(self.resolver(solicitud, base_version=7), 409, 'VERSION_CONFLICT')
        for version, codigo in ((0, 'OUT_OF_RANGE'), (True, 'INVALID_FORMAT'), ('1', 'INVALID_FORMAT'),
                                (2_147_483_648, 'OUT_OF_RANGE')):
            with self.subTest(version=version):
                error = self.assert_error(self.resolver(solicitud, base_version=version), 400, 'VALIDATION_ERROR')
                self.assertEqual([(d['field'], d['code']) for d in error['details']], [('base_version', codigo)])

    def test_resolver_una_solicitud_ya_resuelta_es_409(self):
        solicitud = self.solicitar()
        self.assertEqual(self.resolver(solicitud).status_code, 200)
        self.assert_error(self.resolver(solicitud, 'REJECT'), 409, 'STATE_CONFLICT')

    def test_aprobar_cancela_las_otras_pendientes_del_rancho(self):
        en_s1 = self.solicitar()
        en_s2 = self.solicitar(asociacion=self.s2)
        self.assertEqual(self.resolver(en_s1).status_code, 200)
        cancelada = Solicitud.objects.get(pk=en_s2['id'])
        self.assertEqual((cancelada.status, cancelada.resolved_by_rule), ('CANCELLED', A.REGLA_OTRA_APROBADA))
        self.assertEqual(Afiliacion.objects.get(pk=en_s2['resource_id']).status, 'REJECTED')
        evento = self.eventos(cancelada)[-1]
        self.assertEqual((evento.action, evento.actor_type, evento.system_rule),
                         ('CANCEL', 'SYSTEM', A.REGLA_OTRA_APROBADA))
        # La asociación perdedora ve un texto neutral: no se le revela que el rancho se afilió a otra.
        vista = next(s for s in self.get(self.admin_s2, self.url_solicitudes(self.s2)).json()['data']
                     if s['id'] == en_s2['id'])
        self.assertEqual((vista['status'], vista['resolution_reason']), ('CANCELLED', 'Cancelada por el sistema.'))
        self.assertNotIn('otra asociación', str(vista))
        self.assertNotIn(str(self.s1.pk), str(vista))
        # La otra asociación ya no puede aprobarla: solo una afiliación activa.
        self.assert_error(self.resolver(en_s2, admin=self.admin_s2, asociacion=self.s2), 409, 'STATE_CONFLICT')
        self.assertEqual(Afiliacion.objects.filter(ranch=self.rancho_a, status='ACTIVE').count(), 1)

    def test_version_objetivo_cambiada_es_409_sin_aplicar(self):
        solicitud = self.solicitar()
        Afiliacion.objects.filter(pk=solicitud['resource_id']).update(version=F('version') + 1)
        respuesta = self.resolver(solicitud)
        self.assert_error(respuesta, 409, 'VERSION_CONFLICT')
        self.assertEqual(respuesta.json()['meta']['receipt']['status'], 'CONFLICT')
        self.assertEqual(Afiliacion.objects.get(pk=solicitud['resource_id']).status, 'PENDING')
        self.assertEqual(Solicitud.objects.get(pk=solicitud['id']).status, 'PENDING')
        self.assertFalse(Auditoria.objects.filter(action='RESOLVE').exists())

    def test_asociacion_suspendida_no_aprueba_pero_puede_rechazar(self):
        solicitud = self.solicitar()
        Association.objects.filter(pk=self.s1.pk).update(status='SUSPENDED')
        self.assert_error(self.resolver(solicitud), 409, 'STATE_CONFLICT')
        self.assertEqual(self.resolver(solicitud, 'REJECT').status_code, 200)

    def test_tecnico_revisa_solo_tramites_asignados_en_asociacion_suspendida(self):
        asignada = self.solicitar()
        otra = self.solicitar(rancho=self.rancho_b, dueno=self.dueno_b)
        tecnico = Vinculo.objects.get(user=self.tecnico_s1, association=self.s1)
        tecnico.profile_version = '1.1'
        tecnico.permissions = ['affiliation.resolve', 'affiliation.read_shared']
        tecnico.save(update_fields=['profile_version', 'permissions'])
        tecnico.delegated_ranches.add(self.rancho_a)
        ProfessionalAccreditation.objects.create(
            user=self.tecnico_s1, ranch=self.rancho_a, reference='Acreditación sintética QA',
            verified_by=self.admin_s1, valid_from=self.desde,
        )
        Association.objects.filter(pk=self.s1.pk).update(status='SUSPENDED')

        respuesta = self.get(self.tecnico_s1, self.url_solicitudes(self.s1), status='PENDING')
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        self.assertEqual([item['id'] for item in respuesta.json()['data']], [asignada['id']])
        self.assert_error(self.resolver(otra, 'REJECT', admin=self.tecnico_s1), 404, 'NOT_FOUND')
        self.assert_error(self.resolver(asignada, admin=self.tecnico_s1), 409, 'STATE_CONFLICT')
        self.assertEqual(self.resolver(asignada, 'REJECT', admin=self.tecnico_s1).status_code, 200)
        self.assert_error(self.get(self.tecnico_s1, self.url_ranchos(self.s1)), 404, 'NOT_FOUND')

    def test_repetir_la_resolucion_no_la_aplica_dos_veces(self):
        solicitud = self.solicitar()
        cuerpo = {'operation_id': str(uuid.uuid4()), 'base_version': 1, 'decision': 'APPROVE', 'motivo': MOTIVO}
        url = self.url_resolver(self.s1, solicitud['id'])
        primera, segunda = self.post(self.admin_s1, url, cuerpo), self.post(self.admin_s1, url, cuerpo)
        self.assertEqual((primera.status_code, segunda.status_code), (200, 200))
        self.assertEqual(primera.json()['data'], segunda.json()['data'])
        self.assertEqual(Auditoria.objects.filter(action='RESOLVE').count(), 2)  # solicitud y afiliación, una vez

    def test_lista_de_solicitudes_con_filtros_y_paginacion(self):
        en_a = self.solicitar()
        en_b = self.solicitar(rancho=self.rancho_b, dueno=self.dueno_b)
        self.resolver(en_b, 'REJECT')
        respuesta = self.get(self.admin_s1, self.url_solicitudes(self.s1))
        self.assertEqual(respuesta.status_code, 200)
        cuerpo = respuesta.json()
        self.assertEqual([s['id'] for s in cuerpo['data']], [en_b['id'], en_a['id']])
        self.assertEqual([s['ranch_name'] for s in cuerpo['data']], [self.rancho_b.name, self.rancho_a.name])
        self.assertEqual(cuerpo['meta']['pagination']['total_items'], 2)
        self.assertEqual([s['id'] for s in self.get(self.admin_s1, self.url_solicitudes(self.s1),
                                                     status='PENDING').json()['data']], [en_a['id']])
        self.assertEqual([s['id'] for s in self.get(self.admin_s1, self.url_solicitudes(self.s1),
                                                     ranch_id=str(self.rancho_b.pk)).json()['data']], [en_b['id']])
        self.assertEqual(self.get(self.admin_s1, self.url_solicitudes(self.s1), page_size=1, page=2)
                         .json()['data'][0]['id'], en_a['id'])
        for parametros, campo in (({'status': 'ACTIVE'}, 'status'), ({'ranch_id': '12'}, 'ranch_id'),
                                  ({'kind': 'WITHDRAWAL'}, 'kind'), ({'ordering': 'created_at'}, 'ordering')):
            with self.subTest(parametros=parametros):
                error = self.assert_error(self.get(self.admin_s1, self.url_solicitudes(self.s1), **parametros),
                                          400, 'VALIDATION_ERROR')
                self.assertEqual([d['field'] for d in error['details']], [campo])
        self.assert_error(self.get(self.admin_s1, self.url_solicitudes(self.s1), page=3), 404, 'NOT_FOUND')


# --- Expediente compartido vivo (S/ranches/) ----------------------------------------------


class RanchosCompartidosTests(BaseAfiliacion):
    def test_directorio_solo_identifica_asociaciones_activas(self):
        self.afiliar()
        Association.objects.filter(pk=self.s2.pk).update(status='SUSPENDED')
        respuesta = self.get(self.trabajador_a, '/api/v1/associations/', nombre='  QA ')
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(respuesta.json()['data'], [{'id': str(self.s1.pk), 'nombre': self.s1.name}])

    def test_lista_el_expediente_compartido_sin_datos_privados(self):
        afiliacion = self.afiliar()
        self.solicitar(rancho=self.rancho_b, dueno=self.dueno_b)  # Pendiente: no se comparte aún.
        respuesta = self.get(self.admin_s1, self.url_ranchos(self.s1))
        self.assertEqual(respuesta.status_code, 200)
        datos = respuesta.json()['data']
        self.assertEqual(len(datos), 1)
        rancho = datos[0]
        self.assertEqual(rancho['id'], str(self.rancho_a.pk))
        self.assertEqual(set(rancho), {
            'id', 'version', 'created_at', 'updated_at', 'nombre', 'pais', 'estado', 'municipio', 'localidad',
            'ubicacion_descriptiva', 'timezone', 'upp', 'affiliation',
        })
        self.assertEqual(rancho['affiliation'], {'id': str(afiliacion.pk), 'association_id': str(self.s1.pk),
                                                 'status': 'ACTIVE'})
        self.assertIsNone(rancho['upp'])
        self.assertNotIn('Domicilio', respuesta.content.decode())

    def test_filtros_orden_y_paginacion(self):
        # Relojes de resolución gruesa pueden asignar el mismo instante a ambos ranchos.
        Ranch.objects.filter(pk=self.rancho_a.pk).update(created_at=self.desde)
        self.afiliar()
        self.afiliar(rancho=self.rancho_b, dueno=self.dueno_b)
        url = self.url_ranchos(self.s1)
        self.assertEqual([r['nombre'] for r in self.get(self.admin_s1, url).json()['data']],
                         ['Rancho QA B', 'Rancho QA A'])
        self.assertEqual([r['nombre'] for r in self.get(self.admin_s1, url, nombre='qa b').json()['data']],
                         ['Rancho QA B'])
        self.assertEqual(self.get(self.admin_s1, url, affiliation_status='ENDED').json()['data'], [])
        self.assertEqual(len(self.get(self.admin_s1, url, affiliation_status='ACTIVE').json()['data']), 2)
        self.assertEqual(len(self.get(self.admin_s1, url, ordering='-created_at').json()['data']), 2)
        # DOC-002 §1.6.2.B: ``nombre`` es texto de 2–120 caracteres recortado.
        self.assertEqual([r['nombre'] for r in self.get(self.admin_s1, url, nombre='  qa b ').json()['data']],
                         ['Rancho QA B'])
        self.assertEqual(len(self.get(self.admin_s1, url, nombre='qa').json()['data']), 2)
        for parametros in ({'affiliation_status': 'activa'}, {'nombre': 'x' * 121}, {'nombre': 'a'},
                           {'nombre': ' a '}, {'nombre': '   '}, {'ordering': 'nombre'},
                           {'page_size': 101}, {'sexo': 'FEMALE'}):
            with self.subTest(parametros=parametros):
                self.assert_error(self.get(self.admin_s1, url, **parametros), 400, 'VALIDATION_ERROR')
        self.assert_error(self.get(self.admin_s1, url, page=2), 404, 'NOT_FOUND')

    def test_a03_consultar_una_asociacion_no_abre_otra_ni_otro_rancho(self):
        self.afiliar()
        self.assert_error(self.get(self.admin_s2, self.url_ranchos(self.s1)), 404, 'NOT_FOUND')
        self.assertEqual(self.get(self.admin_s2, self.url_ranchos(self.s2)).json()['data'], [])
        self.assert_error(self.get(self.admin_s1, self.url_afiliaciones(self.rancho_b)), 404, 'NOT_FOUND')
        self.assert_error(self.get(self.dueno_b, self.url_ranchos(self.s1)), 404, 'NOT_FOUND')
        self.assert_error(self.get(self.tecnico_s1, self.url_ranchos(self.s1)), 403, 'PERMISSION_DENIED')

    def test_historial_del_rancho_para_dueno_administrador_y_trabajador(self):
        rechazada = self.solicitar(asociacion=self.s2)
        self.resolver(rechazada, 'REJECT', admin=self.admin_s2, asociacion=self.s2)
        activa = self.afiliar()
        propia = self.get(self.dueno_a, self.url_afiliaciones(self.rancho_a)).json()['data']
        self.assertEqual([a['id'] for a in propia], [str(activa.pk), rechazada['resource_id']])
        institucional = self.get(self.admin_s1, self.url_afiliaciones(self.rancho_a)).json()['data']
        self.assertEqual([a['id'] for a in institucional], [str(activa.pk)])
        self.assertEqual([a['id'] for a in self.get(self.dueno_a, self.url_afiliaciones(self.rancho_a),
                                                     status='REJECTED').json()['data']], [rechazada['resource_id']])
        self.assert_error(self.get(self.admin_s2, self.url_afiliaciones(self.rancho_a)), 404, 'NOT_FOUND')
        self.assert_error(self.get(self.trabajador_a, self.url_afiliaciones(self.rancho_a)), 403, 'PERMISSION_DENIED')
        self.assert_error(self.get(self.dueno_a, self.url_afiliaciones(self.rancho_a), status='OTRO'),
                          400, 'VALIDATION_ERROR')

    def test_trabajador_del_rancho_y_administrador_de_la_asociacion_tiene_el_alcance_institucional(self):
        self.vincular(self.trabajador_a, asociacion=self.s1, perfil='ASSOCIATION_ADMIN')
        # Sin trámite ni vínculo en curso con su asociación, su vínculo de trabajador no basta: 403.
        self.assert_error(self.get(self.trabajador_a, self.url_afiliaciones(self.rancho_a)), 403, 'PERMISSION_DENIED')
        rechazada = self.solicitar(asociacion=self.s2)
        self.resolver(rechazada, 'REJECT', admin=self.admin_s2, asociacion=self.s2)
        activa = self.afiliar()
        visibles = self.get(self.trabajador_a, self.url_afiliaciones(self.rancho_a)).json()['data']
        # Solo lo de su asociación, no el historial completo del dueño.
        self.assertEqual([a['id'] for a in visibles], [str(activa.pk)])


# --- Baja ---------------------------------------------------------------------------------


class BajaTests(BaseAfiliacion):
    def test_cualquier_dueno_pide_la_baja_y_se_detiene_lo_opcional(self):
        afiliacion = self.afiliar(secciones=['HEALTH', 'FINANCE'])
        respuesta = self.pedir_baja(afiliacion, dueno=self.codueno_a)
        self.assertEqual(respuesta.status_code, 202, respuesta.content)
        cuerpo = respuesta.json()
        datos = cuerpo['data']
        self.assertNotEqual(datos['withdrawal_request_id'], cuerpo['meta']['request_id'])
        self.assertEqual(datos['withdrawal_request_id'], datos['request']['id'])
        self.assertEqual((datos['request']['kind'], datos['request']['status']), ('WITHDRAWAL', 'PENDING'))
        self.assertEqual(datos['request']['motivo'], MOTIVO)
        afiliacion.refresh_from_db()
        self.assertEqual(afiliacion.status, 'WITHDRAWAL_PENDING')
        self.assertEqual(afiliacion.shared_sections, list(A.SECCIONES_INSTITUCIONALES))
        self.assertEqual(afiliacion.withdrawal_due_at, A.fecha_limite_baja(afiliacion.withdrawal_requested_at, ()))
        self.assertEqual(datos['resource']['withdrawal_due_at'], A.instante(afiliacion.withdrawal_due_at))
        evento = self.eventos(afiliacion)[-1]
        self.assertEqual((evento.action, evento.actor_id, evento.reason, evento.scope),
                         ('WITHDRAW', self.codueno_a.pk, MOTIVO, f'ranch:{self.rancho_a.pk}'))
        cambios = {c['field']: c for c in evento.changes}
        self.assertEqual(cambios['shared_sections']['after'], list(A.SECCIONES_INSTITUCIONALES))
        # Sigue en el expediente vivo hasta que la salida surta efecto.
        estado = self.get(self.admin_s1, self.url_ranchos(self.s1)).json()['data'][0]['affiliation']['status']
        self.assertEqual(estado, 'WITHDRAWAL_PENDING')

    def test_a03_trabajador_o_dueno_de_otro_rancho_no_piden_la_baja(self):
        afiliacion = self.afiliar()
        self.assert_error(self.pedir_baja(afiliacion, dueno=self.trabajador_a), 403, 'PERMISSION_DENIED')
        self.assert_error(self.pedir_baja(afiliacion, dueno=self.dueno_b), 404, 'NOT_FOUND')
        self.assert_error(self.pedir_baja(afiliacion, dueno=self.dueno_b, rancho=self.rancho_b), 404, 'NOT_FOUND')
        self.assert_error(self.pedir_baja(afiliacion, dueno=self.admin_s1), 404, 'NOT_FOUND')
        afiliacion.refresh_from_db()
        self.assertEqual(afiliacion.status, 'ACTIVE')

    def test_baja_sin_motivo_duplicada_o_de_afiliacion_no_activa(self):
        afiliacion = self.afiliar()
        error = self.assert_error(self.pedir_baja(afiliacion, motivo=''), 400, 'VALIDATION_ERROR')
        self.assertEqual([(d['field'], d['code']) for d in error['details']], [('motivo', 'REQUIRED')])
        self.assert_error(self.pedir_baja(afiliacion, base_version=1), 409, 'VERSION_CONFLICT')
        self.assertEqual(self.pedir_baja(afiliacion).status_code, 202)
        self.assert_error(self.pedir_baja(afiliacion), 409, 'STATE_CONFLICT')
        pendiente = self.solicitar(rancho=self.rancho_b, dueno=self.dueno_b)
        self.assert_error(self.post(self.dueno_b, self.url_baja(self.rancho_b, pendiente['resource_id']), {
            'operation_id': str(uuid.uuid4()), 'base_version': 1, 'motivo': MOTIVO,
        }), 409, 'STATE_CONFLICT')

    def test_confirmar_la_baja_termina_y_congela_el_expediente(self):
        afiliacion = self.afiliar()
        baja = self.pedir_baja(afiliacion).json()['data']
        respuesta = self.confirmar(baja['withdrawal_request_id'])
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        datos = respuesta.json()['data']
        self.assertEqual((datos['request']['status'], datos['resource']['status']), ('APPROVED', 'ENDED'))
        afiliacion.refresh_from_db()
        archivo = ArchivoAfiliacion.objects.get(afiliacion=afiliacion)
        self.assertEqual(archivo.snapshot_at, afiliacion.ended_at)
        self.assertEqual([e.action for e in self.eventos(afiliacion)], ['CREATE', 'RESOLVE', 'WITHDRAW', 'CLOSE'])
        cierre = self.eventos(afiliacion)[-1]
        self.assertEqual((cierre.actor_id, cierre.reason, cierre.effective_time), (self.admin_s1.pk, MOTIVO, afiliacion.ended_at))
        self.assertEqual([e.action for e in self.eventos(archivo)], ['CREATE'])
        self.assertEqual(self.get(self.admin_s1, self.url_ranchos(self.s1)).json()['data'], [])
        self.assert_error(self.get(self.admin_s1, self.url_afiliaciones(self.rancho_a)), 404, 'NOT_FOUND')

    def test_confirmar_con_la_version_objetivo_cambiada_es_409_sin_aplicar(self):
        afiliacion = self.afiliar()
        baja = self.pedir_baja(afiliacion).json()['data']
        Afiliacion.objects.filter(pk=afiliacion.pk).update(version=F('version') + 1)
        self.assert_error(self.confirmar(baja['withdrawal_request_id']), 409, 'VERSION_CONFLICT')
        afiliacion.refresh_from_db()
        self.assertEqual(afiliacion.status, 'WITHDRAWAL_PENDING')
        self.assertEqual(Solicitud.objects.get(pk=baja['withdrawal_request_id']).status, 'PENDING')
        self.assertFalse(ArchivoAfiliacion.objects.exists())

    def test_confirmar_un_alta_por_la_ruta_de_baja_o_la_propia_baja(self):
        solicitud = self.solicitar()
        self.assert_error(self.confirmar(solicitud['id']), 409, 'STATE_CONFLICT')
        self.resolver(solicitud)
        afiliacion = Afiliacion.objects.get(pk=solicitud['resource_id'])
        self.vincular(self.dueno_a, asociacion=self.s1, perfil='ASSOCIATION_ADMIN')
        baja = self.pedir_baja(afiliacion).json()['data']
        self.assert_error(self.confirmar(baja['withdrawal_request_id'], admin=self.dueno_a), 403, 'PERMISSION_DENIED')
        self.assert_error(self.confirmar(baja['withdrawal_request_id'], admin=self.admin_s2), 404, 'NOT_FOUND')
        self.assert_error(self.resolver({'id': baja['withdrawal_request_id']}), 409, 'STATE_CONFLICT')

    def test_el_rancho_no_se_elimina_y_el_historial_se_conserva(self):
        primera = self.afiliar()
        baja = self.pedir_baja(primera).json()['data']
        self.confirmar(baja['withdrawal_request_id'])
        segunda = self.afiliar(asociacion=self.s2, admin=self.admin_s2)
        self.assertTrue(Ranch.objects.filter(pk=self.rancho_a.pk).exists())
        primera.refresh_from_db()
        self.assertEqual(primera.status, 'ENDED')
        self.assertNotEqual(primera.pk, segunda.pk)
        self.assertGreater(segunda.active_from, primera.ended_at)
        historial = self.get(self.dueno_a, self.url_afiliaciones(self.rancho_a)).json()['data']
        self.assertEqual([(a['id'], a['status']) for a in historial],
                         [(str(segunda.pk), 'ACTIVE'), (str(primera.pk), 'ENDED')])

    def test_al_salir_se_cierran_los_tramites_pendientes_con_esa_asociacion(self):
        afiliacion = self.afiliar()
        baja = self.pedir_baja(afiliacion).json()['data']
        # Trámite residual que las reglas impiden crear por la API (defensa en profundidad).
        residual = Afiliacion.objects.create(
            ranch=self.rancho_a, association=self.s1, status='PENDING', shared_sections=[], terms_version=TERMINOS,
            requested_by=self.dueno_a, requested_at=timezone.now(), created_by=self.dueno_a,
        )
        tramite = Solicitud.objects.create(
            kind='AFFILIATION', ranch=self.rancho_a, association=self.s1, afiliacion=residual, resource_version=1,
            requested_by=self.dueno_a, requested_at=timezone.now(), created_by=self.dueno_a,
        )
        self.assertEqual(self.confirmar(baja['withdrawal_request_id']).status_code, 200)
        tramite.refresh_from_db()
        self.assertEqual((tramite.status, tramite.resolved_by_rule), ('CANCELLED', A.REGLA_CIERRE_SALIDA))
        self.assertEqual(self.eventos(tramite)[-1].system_rule, A.REGLA_CIERRE_SALIDA)


# --- Vencimiento del plazo ------------------------------------------------------------------


class VencimientoTests(BaseAfiliacion):
    def preparar(self):
        afiliacion = self.afiliar()
        baja = self.pedir_baja(afiliacion).json()['data']
        limite = self.vencer(afiliacion)
        return afiliacion, baja['withdrawal_request_id'], limite

    def ejecutar_comando(self):
        salida = StringIO()
        call_command('vencer_bajas_afiliacion', stdout=salida)
        return salida.getvalue()

    def test_el_comando_termina_con_la_fecha_limite_exacta_y_actor_de_sistema(self):
        afiliacion, solicitud_id, limite = self.preparar()
        self.assertIn('terminadas por esta ejecución: 1', self.ejecutar_comando())
        afiliacion.refresh_from_db()
        self.assertEqual((afiliacion.status, afiliacion.ended_at), ('ENDED', limite))
        solicitud = Solicitud.objects.get(pk=solicitud_id)
        self.assertEqual((solicitud.status, solicitud.resolved_by_id, solicitud.resolved_by_rule, solicitud.resolved_at),
                         ('APPROVED', None, A.REGLA_VENCIMIENTO, limite))
        self.assertEqual(solicitud.decision, 'APPROVE')
        cierre = self.eventos(afiliacion)[-1]
        self.assertEqual((cierre.action, cierre.actor_type, cierre.actor_id, cierre.system_rule, cierre.reason),
                         ('CLOSE', 'SYSTEM', None, A.REGLA_VENCIMIENTO, ''))
        archivo = ArchivoAfiliacion.objects.get(afiliacion=afiliacion)
        self.assertEqual((archivo.snapshot_at, archivo.created_by_type), (limite, 'SYSTEM'))

    def test_el_comando_es_idempotente_y_no_toca_bajas_vigentes(self):
        afiliacion, _, _ = self.preparar()
        vigente = self.afiliar(rancho=self.rancho_b, dueno=self.dueno_b)
        self.pedir_baja(vigente, dueno=self.dueno_b, rancho=self.rancho_b)
        self.ejecutar_comando()
        eventos = Auditoria.objects.count()
        self.assertIn('revisadas: 0; terminadas por esta ejecución: 0', self.ejecutar_comando())
        self.assertEqual(Auditoria.objects.count(), eventos)
        self.assertEqual(ArchivoAfiliacion.objects.count(), 1)
        vigente.refresh_from_db()
        self.assertEqual(vigente.status, 'WITHDRAWAL_PENDING')

    def test_la_lectura_ya_la_trata_como_terminada_sin_escribir(self):
        afiliacion, solicitud_id, limite = self.preparar()
        eventos = Auditoria.objects.count()
        historial = self.get(self.dueno_a, self.url_afiliaciones(self.rancho_a)).json()['data']
        self.assertEqual((historial[0]['status'], historial[0]['ended_at']), ('ENDED', A.instante(limite)))
        self.assertEqual(self.get(self.dueno_a, self.url_afiliaciones(self.rancho_a), status='ENDED')
                         .json()['meta']['pagination']['total_items'], 1)
        self.assertEqual(self.get(self.admin_s1, self.url_ranchos(self.s1)).json()['data'], [])
        solicitudes = self.get(self.admin_s1, self.url_solicitudes(self.s1), status='APPROVED').json()['data']
        baja = next(s for s in solicitudes if s['id'] == solicitud_id)
        self.assertEqual((baja['resolved_at'], baja['resolved_by'], baja['decision']), (A.instante(limite), None, 'APPROVE'))
        self.assert_error(self.get(self.admin_s1, self.url_afiliaciones(self.rancho_a)), 404, 'NOT_FOUND')
        afiliacion.refresh_from_db()
        self.assertEqual(afiliacion.status, 'WITHDRAWAL_PENDING')
        self.assertEqual(Auditoria.objects.count(), eventos)

    def test_una_accion_sobre_una_vencida_la_termina_y_responde_409(self):
        afiliacion, solicitud_id, limite = self.preparar()
        self.assert_error(self.confirmar(solicitud_id), 409, 'STATE_CONFLICT')
        afiliacion.refresh_from_db()
        self.assertEqual((afiliacion.status, afiliacion.ended_at), ('ENDED', limite))
        self.assertEqual(Auditoria.objects.filter(resource_id=afiliacion.pk, action='CLOSE').get().actor_type, 'SYSTEM')
        self.assertEqual(ArchivoAfiliacion.objects.count(), 1)

    def test_el_archivo_de_una_vencida_se_consulta_sin_escribir(self):
        """ADR-008: GET consulta y no cambia negocio. El término lo registra la tarea del servidor."""
        afiliacion, solicitud_id, limite = self.preparar()
        eventos = Auditoria.objects.count()
        consultas = []
        for _ in range(2):
            respuesta = self.get(self.admin_s1, self.url_archivo(self.s1, afiliacion.pk))
            self.assertEqual(respuesta.status_code, 200, respuesta.content)
            consultas.append(respuesta.json()['data'])
        previa = consultas[0]
        self.assertEqual((previa['snapshot_at'], previa['affiliation']['status'], previa['affiliation']['ended_at']),
                         (A.instante(limite), 'ENDED', A.instante(limite)))
        estables = ('id', 'version', 'snapshot_at', 'shared_sections', 'content')
        self.assertEqual({c: consultas[0][c] for c in estables}, {c: consultas[1][c] for c in estables})
        # Nada quedó escrito: ni la afiliación, ni la solicitud, ni el archivo, ni la bitácora, ni el acuse.
        afiliacion.refresh_from_db()
        self.assertEqual((afiliacion.status, afiliacion.ended_at), ('WITHDRAWAL_PENDING', None))
        self.assertEqual(Solicitud.objects.get(pk=solicitud_id).status, 'PENDING')
        self.assertFalse(ArchivoAfiliacion.objects.exists())
        self.assertEqual(Auditoria.objects.count(), eventos)
        self.assertEqual(Operacion.objects.get(kind='AFFILIATION_WITHDRAW').status, 'UNDER_REVIEW')
        # La tarea del servidor registra el término: mismo expediente, misma identidad.
        self.assertIn('terminadas por esta ejecución: 1', self.ejecutar_comando())
        definitiva = self.get(self.admin_s1, self.url_archivo(self.s1, afiliacion.pk)).json()['data']
        self.assertEqual({c: definitiva[c] for c in estables}, {c: previa[c] for c in estables})
        self.assertEqual(definitiva['id'], str(ArchivoAfiliacion.objects.get().pk))
        self.assertEqual((definitiva['affiliation']['status'], definitiva['affiliation']['ended_at'],
                          definitiva['affiliation']['version']),
                         ('ENDED', A.instante(limite), previa['affiliation']['version']))

    def test_tras_vencer_el_rancho_puede_afiliarse_de_nuevo(self):
        self.preparar()
        nueva = self.solicitar(asociacion=self.s2)
        self.assertEqual(nueva['status'], 'PENDING')
        self.assertEqual(Afiliacion.objects.filter(ranch=self.rancho_a, status='ENDED').count(), 1)


# --- Expediente congelado ------------------------------------------------------------------


class ArchivoTests(BaseAfiliacion):
    def madre(self, folio, rancho=None):
        rancho = rancho or self.rancho_a
        animal = Animal.objects.create(sex='FEMALE', breed_code='PELIBUEY', color_code='BLANCO',
                                       registered_at=self.desde, created_by=self.dueno_a)
        estancia = EstanciaAnimal.objects.create(animal=animal, ranch=rancho, entry_date=date(2026, 1, 1),
                                                 entry_reason='COMPRA', custodian=self.dueno_a, created_by=self.dueno_a)
        FolioEstancia.objects.create(estancia=estancia, ranch=rancho, folio=folio, valid_from=self.desde,
                                     created_by=self.dueno_a)
        return animal

    def parto(self, madre):
        return Parto.objects.create(mother=madre, ranch=self.rancho_a, effective_date=date(2026, 11, 1),
                                    responsible=self.dueno_a, created_by=self.dueno_a)

    def terminar(self, afiliacion):
        baja = self.pedir_baja(afiliacion).json()['data']
        self.assertEqual(self.confirmar(baja['withdrawal_request_id']).status_code, 200)

    def archivo(self, afiliacion):
        respuesta = self.get(self.admin_s1, self.url_archivo(self.s1, afiliacion.pk))
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        return respuesta.json()['data']

    def test_a03_el_archivo_no_cambia_con_hechos_posteriores_a_la_salida(self):
        madre = self.madre('QA-ARCH-1')
        self.parto(madre)
        afiliacion = self.afiliar(secciones=['HEALTH'])
        self.terminar(afiliacion)
        antes = self.archivo(afiliacion)
        secciones = antes['content']['sections']
        self.assertEqual(antes['shared_sections'], list(A.SECCIONES_INSTITUCIONALES))
        self.assertNotIn('HEALTH', secciones)
        self.assertEqual([r['folio'] for r in secciones['INVENTORY']['records']], ['QA-ARCH-1'])
        self.assertEqual(len(secciones['BIRTHS']['records']), 1)
        self.assertEqual(secciones['IDENTIFICATION']['records'][0]['nombre'], 'Rancho QA A')
        self.assertEqual(secciones['FILIATION']['status'], 'NOT_AVAILABLE')
        self.assertEqual([r['kind'] for r in secciones['PROCEDURES']['records']], ['AFFILIATION', 'WITHDRAWAL'])
        # Después de salir: nuevos animales y partos, y cambio de nombre del rancho.
        self.parto(self.madre('QA-ARCH-2'))
        Ranch.objects.filter(pk=self.rancho_a.pk).update(name='Rancho QA A renombrado')
        self.assertEqual(self.archivo(afiliacion), antes)
        self.assertNotIn('QA-ARCH-2', str(self.archivo(afiliacion)))

    def preexistente(self, animal=None):
        """Fecha antes del corte el rancho y, si se da, el animal con su estancia y folio: en una
        prueba todo se crea «ahora», después de la fecha límite simulada."""
        fechas = {'created_at': self.desde, 'updated_at': self.desde}
        Ranch.objects.filter(pk=self.rancho_a.pk).update(**fechas)
        if animal is not None:
            Animal.objects.filter(pk=animal.pk).update(**fechas)
            EstanciaAnimal.objects.filter(animal=animal).update(**fechas)
            FolioEstancia.objects.filter(estancia__animal=animal).update(**fechas)

    def vencida_y_materializada_tras(self, cambio):
        """Afilia, pide la baja, simula el vencimiento, aplica ``cambio`` y solo entonces materializa."""
        afiliacion = self.afiliar()
        self.pedir_baja(afiliacion)
        limite = self.vencer(afiliacion, hace=timedelta(hours=2))
        cambio()
        call_command('vencer_bajas_afiliacion', stdout=StringIO())
        return self.archivo(afiliacion)['content']['sections'], limite

    def cambiar(self, registro, auditar=True, **valores):
        """Modifica después del corte; con ``auditar``, como lo haría un servicio: versión y evento."""
        antes = {campo: getattr(registro, campo) for campo in valores}
        type(registro).objects.filter(pk=registro.pk).update(
            **valores, version=F('version') + (1 if auditar else 0), updated_at=timezone.now())
        if auditar:
            with transaction.atomic():
                registrar_auditoria(ambito=ambito_rancho(self.rancho_a), recurso=registro, accion='UPDATE',
                                    actor=self.dueno_a, antes=antes, despues=valores,
                                    version_antes=registro.version, version_despues=registro.version + 1)

    def test_cambio_posterior_con_bitacora_muestra_el_valor_al_salir(self):
        madre = self.madre('QA-CORTE-1')
        self.preexistente(madre)
        secciones, _ = self.vencida_y_materializada_tras(lambda: self.cambiar(madre, sex='MALE'))
        registro = secciones['INVENTORY']['records'][0]
        self.assertEqual((registro['folio'], registro['sexo'], registro['raza_codigo']),
                         ('QA-CORTE-1', 'FEMALE', 'PELIBUEY'))
        self.assertNotIn('no_disponible', registro)
        self.assertEqual(Animal.objects.get(pk=madre.pk).sex, 'MALE')

    def test_cambio_posterior_sin_bitacora_queda_no_disponible_y_nunca_con_el_valor_nuevo(self):
        madre = self.madre('QA-CORTE-2')
        self.preexistente(madre)
        secciones, _ = self.vencida_y_materializada_tras(lambda: self.cambiar(madre, auditar=False, sex='MALE'))
        registro = secciones['INVENTORY']['records'][0]
        self.assertEqual(registro['folio'], 'QA-CORTE-2')
        self.assertEqual(registro['no_disponible'], {
            'campos': ['sexo', 'raza_codigo', 'color_codigo', 'fecha_nacimiento', 'estado_registro'],
            'motivo': A.MOTIVO_NO_DISPONIBLE, 'explicacion': 'No disponible: modificado después de la salida.',
        })
        self.assertIsNone(registro['sexo'])
        self.assertNotIn('MALE', str(registro))

    def test_rancho_renombrado_tras_el_corte(self):
        self.preexistente()
        secciones, _ = self.vencida_y_materializada_tras(
            lambda: self.cambiar(Ranch.objects.get(pk=self.rancho_a.pk), name='Rancho QA A renombrado'))
        identificacion = secciones['IDENTIFICATION']['records'][0]
        self.assertEqual(identificacion['nombre'], 'Rancho QA A')
        self.assertNotIn('no_disponible', identificacion)
        self.assertNotIn('renombrado', str(secciones))

    def test_ubicacion_del_rancho_cambiada_sin_bitacora_queda_no_disponible(self):
        self.preexistente()
        secciones, _ = self.vencida_y_materializada_tras(lambda: self.cambiar(
            Ranch.objects.get(pk=self.rancho_a.pk), auditar=False, descriptive_location='Ubicación nueva'))
        identificacion = secciones['IDENTIFICATION']['records'][0]
        self.assertEqual(identificacion['no_disponible']['campos'], [c for c, _ in A.CAMPOS_RANCHO])
        self.assertIsNone(identificacion['nombre'])
        self.assertNotIn('Ubicación nueva', str(secciones))

    def test_materializar_a_tiempo_o_sin_cambios_posteriores_no_cambia_nada(self):
        madre = self.madre('QA-CORTE-3')
        self.preexistente(madre)
        secciones, _ = self.vencida_y_materializada_tras(lambda: None)
        self.assertNotIn('no_disponible', str(secciones))
        self.assertEqual(secciones['IDENTIFICATION']['records'][0]['nombre'], 'Rancho QA A')
        self.assertEqual([(r['folio'], r['sexo']) for r in secciones['INVENTORY']['records']], [('QA-CORTE-3', 'FEMALE')])
        # Confirmada por el administrador: el corte es el instante de la confirmación.
        otra = self.madre('QA-CORTE-4', rancho=self.rancho_b)
        afiliacion = self.afiliar(rancho=self.rancho_b, dueno=self.dueno_b)
        baja = self.pedir_baja(afiliacion, dueno=self.dueno_b, rancho=self.rancho_b).json()['data']
        self.assertEqual(self.confirmar(baja['withdrawal_request_id']).status_code, 200)
        registros = self.archivo(afiliacion)['content']['sections']['INVENTORY']['records']
        self.assertEqual([(r['animal_id'], r['folio'], r['sexo']) for r in registros], [(str(otra.pk), 'QA-CORTE-4', 'FEMALE')])
        self.assertNotIn('no_disponible', str(registros))

    def test_lo_registrado_tras_el_vencimiento_no_entra_aunque_se_materialice_despues(self):
        temprana = self.madre('QA-VENC-1')
        self.preexistente(temprana)
        afiliacion = self.afiliar()
        self.pedir_baja(afiliacion)
        limite = self.vencer(afiliacion, hace=timedelta(hours=2))
        tardio = self.parto(self.madre('QA-VENC-2'))
        Parto.objects.filter(pk=tardio.pk).update(created_at=limite + timedelta(minutes=30))
        EstanciaAnimal.objects.filter(ranch=self.rancho_a, folios__folio='QA-VENC-2').update(
            created_at=limite + timedelta(minutes=30))
        call_command('vencer_bajas_afiliacion', stdout=StringIO())
        secciones = self.archivo(afiliacion)['content']['sections']
        self.assertEqual([r['folio'] for r in secciones['INVENTORY']['records']], ['QA-VENC-1'])
        self.assertEqual(secciones['BIRTHS']['records'], [])

    def test_archivo_de_afiliacion_viva_o_de_otra_asociacion_es_404(self):
        afiliacion = self.afiliar()
        self.assert_error(self.get(self.admin_s1, self.url_archivo(self.s1, afiliacion.pk)), 404, 'NOT_FOUND')
        self.terminar(afiliacion)
        self.assert_error(self.get(self.admin_s2, self.url_archivo(self.s2, afiliacion.pk)), 404, 'NOT_FOUND')
        self.assert_error(self.get(self.admin_s2, self.url_archivo(self.s1, afiliacion.pk)), 404, 'NOT_FOUND')
        self.assert_error(self.get(self.dueno_a, self.url_archivo(self.s1, afiliacion.pk)), 404, 'NOT_FOUND')
        self.assert_error(self.get(self.tecnico_s1, self.url_archivo(self.s1, afiliacion.pk)), 403, 'PERMISSION_DENIED')

    def test_el_archivo_es_inmutable(self):
        afiliacion = self.afiliar()
        self.terminar(afiliacion)
        archivo = ArchivoAfiliacion.objects.get(afiliacion=afiliacion)
        with self.assertRaises(ArchivoInmutable):
            ArchivoAfiliacion.objects.filter(pk=archivo.pk).update(content={})
        with self.assertRaises(ArchivoInmutable):
            archivo.save()
        with self.assertRaises(ArchivoInmutable):
            archivo.delete()
        for sql in ("UPDATE core_archivoafiliacion SET content = '{}'::jsonb WHERE id = %s",
                    'DELETE FROM core_archivoafiliacion WHERE id = %s'):
            with self.subTest(sql=sql), self.assertRaises(DatabaseError), transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute(sql, [archivo.pk])
        archivo.refresh_from_db()
        self.assertNotEqual(archivo.content, {})


# --- Bitácora de todo el ciclo ------------------------------------------------------------


class BitacoraTests(BaseAfiliacion):
    def test_cada_transicion_deja_un_evento_con_actor_motivo_y_versiones(self):
        afiliacion = self.afiliar()
        baja = self.pedir_baja(afiliacion).json()['data']
        self.confirmar(baja['withdrawal_request_id'])
        afiliacion.refresh_from_db()
        eventos = self.eventos(afiliacion)
        self.assertEqual([(e.action, e.actor_id, e.before_version, e.after_version) for e in eventos], [
            ('CREATE', self.dueno_a.pk, None, 1), ('RESOLVE', self.admin_s1.pk, 1, 2),
            ('WITHDRAW', self.dueno_a.pk, 2, 3), ('CLOSE', self.admin_s1.pk, 3, 4),
        ])
        self.assertEqual(afiliacion.version, 4)
        self.assertTrue(all(e.reason == MOTIVO for e in eventos[1:]))
        alta = Solicitud.objects.get(afiliacion=afiliacion, kind='AFFILIATION')
        self.assertEqual([e.action for e in self.eventos(alta)], ['CREATE', 'RESOLVE'])
        salida = Solicitud.objects.get(pk=baja['withdrawal_request_id'])
        self.assertEqual([(e.action, e.reason) for e in self.eventos(salida)], [('CREATE', MOTIVO), ('RESOLVE', MOTIVO)])
        # La cuenta se registra por public_id, nunca por su llave interna.
        resolucion = next(c for c in self.eventos(alta)[-1].changes if c['field'] == 'resolved_by')
        self.assertEqual(resolucion['after'], str(self.admin_s1.public_id))
        self.assertTrue(all(e.operation_id for e in eventos))


# --- A-15: edición de nacimientos según el periodo de vínculo -------------------------------


class NacimientosSegunVinculoTests(BaseAfiliacion):
    def regla(self, registrado_en, en=None):
        return A.regla_edicion_nacimiento(rancho_id=self.rancho_a.pk, registrado_en=registrado_en, en=en)

    def test_a15_antes_durante_y_despues_de_la_afiliacion(self):
        antes = timezone.now() - timedelta(days=1)
        afiliacion = self.afiliar()
        durante = afiliacion.active_from
        self.assertFalse(self.regla(antes).requiere_correccion_institucional)
        decision = self.regla(durante)
        self.assertTrue(decision.requiere_correccion_institucional)
        self.assertEqual(decision.afiliacion_id, afiliacion.pk)
        # Con la salida pendiente el vínculo continúa.
        self.pedir_baja(afiliacion)
        self.assertTrue(self.regla(durante).requiere_correccion_institucional)
        # Al salir, los dueños recuperan edición directa de lo registrado durante el vínculo.
        baja = Solicitud.objects.get(afiliacion=afiliacion, kind='WITHDRAWAL')
        self.confirmar(baja.pk)
        self.assertFalse(self.regla(durante).requiere_correccion_institucional)
        self.assertFalse(self.regla(timezone.now()).requiere_correccion_institucional)
        # Consultada en un instante pasado, durante el vínculo, sí la requería.
        afiliacion.refresh_from_db()
        en_el_vinculo = afiliacion.ended_at - timedelta(microseconds=1)
        self.assertTrue(self.regla(durante, en=en_el_vinculo).requiere_correccion_institucional)

    def test_a15_vencimiento_del_plazo_tambien_devuelve_la_edicion_directa(self):
        afiliacion = self.afiliar()
        durante = timezone.now()
        self.pedir_baja(afiliacion)
        self.vencer(afiliacion)
        self.assertFalse(self.regla(durante).requiere_correccion_institucional)

    def test_a15_reafiliacion_posterior_tiene_su_propia_fecha_efectiva(self):
        primera = self.afiliar()
        en_la_primera = timezone.now()
        self.confirmar(self.pedir_baja(primera).json()['data']['withdrawal_request_id'])
        entre = timezone.now()
        segunda = self.afiliar(asociacion=self.s2, admin=self.admin_s2)
        self.assertFalse(self.regla(en_la_primera).requiere_correccion_institucional)
        self.assertFalse(self.regla(entre).requiere_correccion_institucional)
        decision = self.regla(segunda.active_from + timedelta(seconds=1), en=segunda.active_from + timedelta(seconds=2))
        self.assertEqual((decision.requiere_correccion_institucional, decision.afiliacion_id), (True, segunda.pk))

    def test_a15_usa_la_fecha_de_registro_del_parto_y_no_la_efectiva(self):
        madre = Animal.objects.create(sex='FEMALE', breed_code='PELIBUEY', color_code='BLANCO',
                                      registered_at=self.desde, created_by=self.dueno_a)
        self.afiliar()
        # Hecho anterior a la afiliación, registrado durante ella: requiere corrección institucional.
        historico = Parto.objects.create(mother=madre, ranch=self.rancho_a, effective_date=date(2025, 1, 1),
                                         registration_kind='HISTORICAL', responsible=self.dueno_a,
                                         created_by=self.dueno_a)
        self.assertTrue(A.regla_edicion_parto(historico).requiere_correccion_institucional)
        Parto.objects.filter(pk=historico.pk).update(created_at=timezone.now() - timedelta(days=2))
        historico.refresh_from_db()
        self.assertFalse(A.regla_edicion_parto(historico).requiere_correccion_institucional)
        # Otro rancho sin afiliación: edición directa.
        self.assertFalse(A.regla_edicion_nacimiento(rancho_id=self.rancho_b.pk,
                                                    registrado_en=timezone.now()).requiere_correccion_institucional)
