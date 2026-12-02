"""API-027: posibles duplicados de parto (RF-06, RF-16, RF-19, RNF-07; A-11; REGLAS 3.5).

Las pruebas usan las vistas reales (`births/`, `duplicate-reviews/` e `inventory/`), sesiones
reales y PostgreSQL. Los datos son sintéticos.
"""
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from importlib import import_module
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

from django.apps import apps as django_apps
from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, connections, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG, PermissionCode
from apps.accounts.credentials import ProfessionalAccreditation
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalCatalogValue
from apps.animals.models import Animal, EstanciaAnimal, FolioEstancia
from apps.associations.models import Afiliacion, Association
from apps.auditing.models import Auditoria
from apps.core.domain import ranch_today
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo
from apps.reproduction.models import CriaParto, Gestacion, Parto
from apps.reproduction.reservation_models import BirthReview
from apps.synchronization.models import Operacion

PADRE_DESCONOCIDO = {'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Sin información paterna disponible'}
MOTIVO = 'Misma madre, mismas crías y misma hora: es el mismo parto'
# Lo que una captura o una resolución pueden escribir.
TABLAS = (Parto, CriaParto, Animal, EstanciaAnimal, FolioEstancia, Operacion, Auditoria, BirthReview)


def ficha(folio, **cambios):
    return {'client_ref': str(uuid4()), 'folio': folio, 'sexo': 'FEMALE', 'raza_codigo': 'PELIBUEY',
            'color_codigo': 'BLANCO', 'condicion_nacimiento': 'LIVE', 'peso_nacimiento_kg': 3.5,
            'padre': dict(PADRE_DESCONOCIDO), **cambios}


def conteos():
    return {tabla.__name__: tabla.objects.count() for tabla in TABLAS}


class BaseDuplicados:
    def preparar(self):
        self.duena, self.rancho = seed_owner()
        AnimalCatalogValue.objects.create(kind='BREED', code='PELIBUEY', version='1.0', label='Raza sintética QA')
        AnimalCatalogValue.objects.create(kind='COLOR', code='BLANCO', version='1.0', label='Color sintético QA')
        self.madre, _ = seed_animal(self.duena, self.rancho, 'QA-MADRE-001')
        self.client = APIClient()
        authenticate_client(self.client, self.duena)
        self.raiz = f'/api/v1/ranches/{self.rancho.pk}'
        self.hoy = ranch_today(self.rancho)

    def cuenta(self, nombre, telefono):
        usuario = get_user_model().objects.create_user(nombre=nombre, phone=telefono, phone_verified=True)
        cliente = APIClient()
        authenticate_client(cliente, usuario)
        return usuario, cliente

    def trabajadora(self):
        usuario, cliente = self.cuenta('Trabajadora QA', '+12025550190')
        Vinculo.objects.create(
            user=usuario, ranch=self.rancho, scope_type='RANCH', profile='WORKER', status='ACTIVE',
            permissions=[p.value for p in PROFILE_CATALOG['1.0']['WORKER'].max_permissions],
            valid_from=timezone.now() - timedelta(days=30))
        return usuario, cliente

    def cuerpo(self, crias, **cambios):
        cuerpo = {'operation_id': str(uuid4()), 'madre_id': str(self.madre.pk), 'fecha_efectiva': self.hoy.isoformat(),
                  'hora_efectiva': '08:00:00-06:00', 'responsable_id': str(self.duena.public_id),
                  'motivo_sin_gestacion': 'Gestación previa no documentada en el ensayo', 'crias': crias, **cambios}
        if cuerpo.get('gestacion_id'):
            del cuerpo['motivo_sin_gestacion']
        return cuerpo

    def enviar(self, cuerpo, cliente=None):
        return (cliente or self.client).post(f'{self.raiz}/births/', cuerpo, format='json')

    def gestacion(self):
        return Gestacion.objects.create(mother=self.madre, ranch=self.rancho, status='CONFIRMED')

    def dos_envios(self, cliente=None, segundo=None, **cambios):
        """El primer parto confirmado y otra captura del mismo parto, con otra operación."""
        primero = self.enviar(self.cuerpo([ficha('QA-CRIA-001'), ficha('QA-CRIA-002', sexo='MALE')], **cambios))
        self.assertEqual(primero.status_code, 201, primero.content)
        captura = self.cuerpo(segundo or [ficha('QA-OTRA-001'), ficha('QA-OTRA-002', sexo='MALE')], **cambios)
        respuesta = self.enviar(captura, cliente)
        self.assertEqual(respuesta.status_code, 202, respuesta.content)
        return Parto.objects.get(pk=primero.json()['data']['id']), captura, respuesta.json()['data']

    def lista(self, cliente=None, consulta=''):
        return (cliente or self.client).get(f'{self.raiz}/duplicate-reviews/{consulta}')

    def resolver(self, revision_id, decision, cliente=None, **cambios):
        cuerpo = {'operation_id': str(uuid4()), 'base_version': 1, 'decision': decision, 'first_resource_version': 1,
                  'motivo': MOTIVO, **cambios}
        return (cliente or self.client).post(f'{self.raiz}/duplicate-reviews/{revision_id}/resolve/', cuerpo, format='json')

    def vivos(self):
        respuesta = self.client.get(f'{self.raiz}/inventory/?fecha_corte={self.hoy.isoformat()}')
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        return respuesta.json()['data']['vivos']

    def afiliar(self, estado='ACTIVE'):
        self.asociacion = Association.objects.create(name='Asociación QA (ficticia)', status='ACTIVE')
        ahora = timezone.now()
        Afiliacion.objects.create(
            ranch=self.rancho, association=self.asociacion, status=estado, shared_sections=[], terms_version='1',
            requested_by=self.duena, requested_at=ahora - timedelta(days=40), active_from=ahora - timedelta(days=30),
            ended_at=ahora - timedelta(days=1) if estado == 'ENDED' else None)

    def administradora(self, asociacion=None, telefono='+12025550191'):
        usuario, cliente = self.cuenta('Administradora QA', telefono)
        Vinculo.objects.create(
            user=usuario, association=asociacion or self.asociacion, scope_type='ASSOCIATION', profile='ASSOCIATION_ADMIN',
            status='ACTIVE', permissions=[p.value for p in PROFILE_CATALOG['1.0']['ASSOCIATION_ADMIN'].max_permissions],
            valid_from=timezone.now() - timedelta(days=30))
        return usuario, cliente


class RutasDuplicadosTests(SimpleTestCase):
    def test_las_rutas_del_contrato_existen_y_exigen_autenticacion(self):
        rancho, revision = uuid4(), uuid4()
        for metodo, ruta in (('get', f'ranches/{rancho}/duplicate-reviews/'),
                             ('post', f'ranches/{rancho}/duplicate-reviews/{revision}/resolve/')):
            with self.subTest(ruta=ruta):
                self.assertIsNotNone(resolve('/api/v1/' + ruta).func)
                self.assertEqual(getattr(APIClient(), metodo)('/api/v1/' + ruta).status_code, 401)


class DeteccionTests(BaseDuplicados, TestCase):
    def setUp(self):
        self.preparar()

    def test_el_segundo_envio_del_mismo_parto_queda_en_revision_sin_crias_en_inventario(self):
        """A-11: el primero se conserva; el segundo no agrega animales ni cambia el inventario."""
        primero = self.enviar(self.cuerpo([ficha('QA-CRIA-001'), ficha('QA-CRIA-002', sexo='MALE')]))
        self.assertEqual(primero.status_code, 201, primero.content)
        antes, vivos = conteos(), self.vivos()
        self.assertEqual(vivos, 3)
        respuesta = self.enviar(self.cuerpo([ficha('QA-OTRA-001'), ficha('QA-OTRA-002', sexo='MALE')]))
        self.assertEqual(respuesta.status_code, 202, respuesta.content)
        datos = respuesta.json()['data']
        self.assertEqual((datos['status'], datos['motivo_revision']), ('UNDER_REVIEW', 'POSSIBLE_DUPLICATE'))
        revision = BirthReview.objects.get()
        self.assertEqual(datos['id'], str(revision.pk))
        self.assertEqual((revision.first_birth_id, revision.first_review_id, revision.match_basis),
                         (Parto.objects.get().pk, None, 'MOTHER_DATE'))
        self.assertEqual((revision.status, revision.decision, revision.institutional_review), ('UNDER_REVIEW', '', False))
        despues = conteos()
        self.assertEqual({tabla: despues[tabla] - antes[tabla] for tabla in antes}, {
            'Parto': 0, 'CriaParto': 0, 'Animal': 0, 'EstanciaAnimal': 0, 'FolioEstancia': 0,
            'Operacion': 1, 'Auditoria': 1, 'BirthReview': 1})
        self.assertEqual(self.vivos(), vivos)

    def test_la_misma_gestacion_con_otra_fecha_tambien_es_posible_duplicado(self):
        gestacion = self.gestacion()
        ayer = (self.hoy - timedelta(days=1)).isoformat()
        primero, _, datos = self.dos_envios(gestacion_id=str(gestacion.pk), fecha_efectiva=ayer)
        # La segunda captura del mismo parto dice que fue hoy; la gestación es la misma.
        tercera = self.enviar(self.cuerpo([ficha('QA-MAS-001')], gestacion_id=str(gestacion.pk)))
        self.assertEqual(tercera.status_code, 202, tercera.content)
        self.assertEqual(tercera.json()['data']['motivo_revision'], 'POSSIBLE_DUPLICATE')
        bases = set(BirthReview.objects.values_list('first_birth_id', 'match_basis'))
        self.assertEqual(bases, {(primero.pk, 'PREGNANCY')})
        self.assertEqual(Parto.objects.count(), 1)

    def test_otra_fecha_sin_gestacion_es_otro_parto(self):
        self.assertEqual(self.enviar(self.cuerpo([ficha('QA-CRIA-001')])).status_code, 201)
        otro = self.enviar(self.cuerpo([ficha('QA-CRIA-002')], fecha_efectiva=(self.hoy - timedelta(days=1)).isoformat()))
        self.assertEqual(otro.status_code, 201, otro.content)
        self.assertEqual((Parto.objects.count(), BirthReview.objects.count()), (2, 0))

    def test_otra_madre_el_mismo_dia_no_es_duplicado(self):
        otra, _ = seed_animal(self.duena, self.rancho, 'QA-MADRE-002')
        self.assertEqual(self.enviar(self.cuerpo([ficha('QA-CRIA-001')])).status_code, 201)
        segundo = self.enviar(self.cuerpo([ficha('QA-CRIA-002')], madre_id=str(otra.pk)))
        self.assertEqual(segundo.status_code, 201, segundo.content)
        self.assertEqual(BirthReview.objects.count(), 0)

    def test_un_parto_anulado_no_es_primer_envio(self):
        self.assertEqual(self.enviar(self.cuerpo([ficha('QA-CRIA-001')])).status_code, 201)
        Parto.objects.update(status='ANNULLED')
        segundo = self.enviar(self.cuerpo([ficha('QA-CRIA-002')]))
        self.assertEqual(segundo.status_code, 201, segundo.content)
        self.assertEqual(BirthReview.objects.count(), 0)

    def test_repetir_la_captura_en_revision_devuelve_lo_mismo_sin_otra_revision(self):
        _, captura, datos = self.dos_envios()
        antes = conteos()
        for _ in range(3):
            respuesta = self.enviar(captura)
            self.assertEqual(respuesta.status_code, 202, respuesta.content)
            self.assertEqual(respuesta.json()['data'], datos)
        self.assertEqual(conteos(), antes)

    def test_una_tercera_captura_tambien_apunta_al_primer_parto(self):
        primero, _, _ = self.dos_envios()
        tercera = self.enviar(self.cuerpo([ficha('QA-MAS-001')]))
        self.assertEqual(tercera.status_code, 202, tercera.content)
        self.assertEqual(set(BirthReview.objects.values_list('first_birth_id', flat=True)), {primero.pk})


class RevisionIndependienteTests(BaseDuplicados, TestCase):
    """Rancho independiente: decide el dueño."""

    def setUp(self):
        self.preparar()

    def test_la_lista_muestra_la_captura_el_primer_envio_y_sus_tiempos_sin_escribir(self):
        primero, captura, datos = self.dos_envios()
        antes = conteos()
        respuesta = self.lista()
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        contenido = respuesta.json()
        self.assertEqual(contenido['meta']['pagination']['total_items'], 1)
        (fila,) = contenido['data']
        self.assertEqual((fila['id'], fila['version'], fila['status'], fila['coincidencia']),
                         (datos['id'], 1, 'UNDER_REVIEW', 'MOTHER_DATE'))
        self.assertEqual((fila['ranch_id'], fila['madre_id']), (str(self.rancho.pk), str(self.madre.pk)))
        self.assertIsNone(fila['resolucion'])
        propuesta, original = fila['captura'], fila['primer_envio']
        self.assertEqual((propuesta['status'], propuesta['motivo_revision'], propuesta['revision_institucional']),
                         ('UNDER_REVIEW', 'POSSIBLE_DUPLICATE', False))
        self.assertEqual(propuesta['actor_id'], str(self.duena.public_id))
        operacion = Operacion.objects.get(operation_id=captura['operation_id'])
        # El acuse de ADR-005, completo y sin error mientras la captura sigue en revisión.
        self.assertEqual(propuesta['receipt'], {
            'operation_id': captura['operation_id'], 'status': 'UNDER_REVIEW',
            'received_at': operacion.received_at.isoformat().replace('+00:00', 'Z'),
            'resource_id': datos['id'], 'resource_version': 1})
        self.assertNotIn('received_at', propuesta)
        self.assertNotIn('received_at', original)
        self.assertEqual((propuesta['fecha_efectiva'], propuesta['gestacion_id'], propuesta['parto_id']),
                         (self.hoy.isoformat(), None, None))
        self.assertEqual([c['folio'] for c in propuesta['crias']], ['QA-OTRA-001', 'QA-OTRA-002'])
        self.assertEqual([c['client_ref'] for c in propuesta['crias']], [c['client_ref'] for c in captura['crias']])
        self.assertNotIn('padre', propuesta['crias'][0])
        self.assertEqual((original['tipo'], original['id'], original['version'], original['status']),
                         ('BIRTH', str(primero.pk), 1, 'CONFIRMED'))
        self.assertEqual([c['folio'] for c in original['crias']], ['QA-CRIA-001', 'QA-CRIA-002'])
        self.assertEqual([c['sexo'] for c in original['crias']], ['FEMALE', 'MALE'])
        self.assertEqual([c['peso_nacimiento_kg'] for c in original['crias']], [3.5, 3.5])
        self.assertEqual({c['animal_id'] for c in original['crias']},
                         {str(pk) for pk in CriaParto.objects.values_list('animal_id', flat=True)})
        # Las dos capturas dicen el mismo instante, cada una con su propio momento de recepción.
        self.assertEqual(propuesta['instante_efectivo'], original['instante_efectivo'])
        self.assertRegex(propuesta['instante_efectivo'], r'T14:00:00Z$')
        self.assertLess(original['created_at'], fila['created_at'])
        # ADR-008: consultar no escribe.
        self.assertEqual(conteos(), antes)

    def test_la_lista_filtra_por_estado_y_rechaza_parametros_desconocidos(self):
        _, _, datos = self.dos_envios()
        self.assertEqual(len(self.lista(consulta='?status=UNDER_REVIEW').json()['data']), 1)
        self.assertEqual(self.lista(consulta='?status=LINKED_DUPLICATE').json()['data'], [])
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE').status_code, 200)
        self.assertEqual(self.lista(consulta='?status=UNDER_REVIEW').json()['data'], [])
        self.assertEqual([f['id'] for f in self.lista(consulta='?status=LINKED_DUPLICATE').json()['data']], [datos['id']])
        self.assertEqual(self.lista(consulta='?ordering=created_at').status_code, 200)
        for consulta in ('?status=OTRO', '?status=', '?madre=1', '?ordering=version', '?ordering=nombre',
                         '?ordering=-resolved_by__phone', '?page=0'):
            with self.subTest(consulta=consulta):
                self.assertEqual(self.lista(consulta=consulta).status_code, 400)

    def test_la_lista_no_crece_en_consultas_con_cada_revision(self):
        self.dos_envios()
        with CaptureQueriesContext(connection) as una:
            self.assertEqual(len(self.lista().json()['data']), 1)
        for indice in range(4):
            self.assertEqual(self.enviar(self.cuerpo([ficha(f'QA-MAS-{indice}')])).status_code, 202)
        # Y otros primeros envíos: otras madres con su parto y su captura repetida.
        for indice in range(3):
            otra, _ = seed_animal(self.duena, self.rancho, f'QA-MADRE-1{indice}')
            self.assertEqual(self.enviar(self.cuerpo([ficha(f'QA-A-{indice}')], madre_id=str(otra.pk))).status_code, 201)
            self.assertEqual(self.enviar(self.cuerpo([ficha(f'QA-B-{indice}')], madre_id=str(otra.pk))).status_code, 202)
        with CaptureQueriesContext(connection) as ocho:
            filas = self.lista().json()['data']
        self.assertEqual((len(filas), len({fila['primer_envio']['id'] for fila in filas})), (8, 4))
        self.assertEqual(len(ocho), len(una))

    def test_una_captura_solo_institucional_no_aparece_ni_se_resuelve_como_duplicado(self):
        self.afiliar()
        _, admin = self.administradora()
        respuesta = self.enviar(self.cuerpo([ficha('QA-CRIA-001')]))
        self.assertEqual(respuesta.status_code, 202, respuesta.content)
        self.assertEqual(respuesta.json()['data']['motivo_revision'], 'INSTITUTIONAL_REVIEW')
        self.assertEqual(self.lista(admin).json()['data'], [])
        self.assertEqual(self.resolver(respuesta.json()['data']['id'], 'ADMIT_DISTINCT', admin).status_code, 404)

    def test_enlazar_el_duplicado_conserva_el_primer_parto_y_rechaza_la_captura(self):
        primero, captura, datos = self.dos_envios()
        antes, vivos = conteos(), self.vivos()
        respuesta = self.resolver(datos['id'], 'LINK_DUPLICATE')
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        resuelta = respuesta.json()['data']
        self.assertEqual((resuelta['status'], resuelta['version']), ('LINKED_DUPLICATE', 2))
        self.assertEqual(resuelta['resolucion'], {
            'decision': 'LINK_DUPLICATE', 'motivo': MOTIVO, 'resolved_by': str(self.duena.public_id),
            'resolved_at': resuelta['resolucion']['resolved_at'], 'first_resource_version': 1})
        self.assertEqual((resuelta['captura']['status'], resuelta['captura']['parto_id']), ('REJECTED', None))
        rechazo = {'code': 'VALIDATION_ERROR', 'message': 'Corrige los datos indicados.',
                   'details': [{'field': None, 'code': 'ALREADY_EXISTS', 'message': 'El valor ya existe.'}]}
        self.assertEqual(resuelta['captura']['receipt'], {
            'operation_id': captura['operation_id'], 'status': 'REJECTED',
            'received_at': resuelta['captura']['receipt']['received_at'],
            'resource_id': str(primero.pk), 'resource_version': 1, 'error': rechazo})
        # El primero sigue igual y no hay animales nuevos.
        primero.refresh_from_db()
        self.assertEqual((primero.status, primero.version, primero.crias.count()), ('CONFIRMED', 1, 2))
        despues = conteos()
        self.assertEqual({tabla: despues[tabla] - antes[tabla] for tabla in antes}, {
            'Parto': 0, 'CriaParto': 0, 'Animal': 0, 'EstanciaAnimal': 0, 'FolioEstancia': 0,
            'Operacion': 1, 'Auditoria': 1, 'BirthReview': 0})
        self.assertEqual(self.vivos(), vivos)
        revision = BirthReview.objects.get()
        self.assertEqual((revision.status, revision.decision, revision.first_birth_id, revision.resolved_by_id),
                         ('REJECTED', 'LINK_DUPLICATE', primero.pk, self.duena.pk))
        # El acuse de la captura cambió con la decisión.
        operacion = Operacion.objects.get(operation_id=captura['operation_id'])
        self.assertEqual((operacion.status, operacion.resource_id, operacion.resource_version),
                         ('REJECTED', revision.pk, 2))
        self.assertEqual(operacion.safe_error, {**rechazo, 'http_status': 400})
        # Repetir el envío devuelve ese mismo error.
        self.assertEqual(self.enviar(captura).json()['error'], rechazo)
        self.assertEqual(operacion.response_data, {
            'id': str(revision.pk), 'version': 2, 'status': 'REJECTED', 'motivo_revision': 'POSSIBLE_DUPLICATE',
            'decision': 'LINK_DUPLICATE', 'parto_id': str(primero.pk)})
        # Y la decisión quedó en la auditoría con su motivo y su responsable.
        evento = Auditoria.objects.get(action='RESOLVE')
        self.assertEqual((evento.resource_type, evento.resource_id, evento.actor_id, evento.reason),
                         ('BirthReview', revision.pk, self.duena.pk, MOTIVO))
        self.assertEqual((evento.before_version, evento.after_version, evento.resolution_id), (1, 2, revision.pk))
        self.assertEqual({c['field']: (c['before'], c['after']) for c in evento.changes}['status'],
                         ('UNDER_REVIEW', 'REJECTED'))

    def test_repetir_la_captura_enlazada_devuelve_el_rechazo_sin_ejecutar_nada(self):
        _, captura, datos = self.dos_envios()
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE').status_code, 200)
        antes = conteos()
        respuesta = self.enviar(captura)
        self.assertEqual(respuesta.status_code, 400, respuesta.content)
        error = respuesta.json()['error']
        self.assertEqual(error['code'], 'VALIDATION_ERROR')
        self.assertEqual([(d['field'], d['code']) for d in error['details']], [(None, 'ALREADY_EXISTS')])
        self.assertEqual(conteos(), antes)

    def test_admitir_como_distinto_guarda_el_parto_de_la_captura_con_su_autora(self):
        trabajadora, cliente = self.trabajadora()
        primero, captura, datos = self.dos_envios(cliente)
        antes, vivos = conteos(), self.vivos()
        respuesta = self.resolver(datos['id'], 'ADMIT_DISTINCT', motivo='Fueron dos partos: la hembra abortó y volvió a parir')
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        resuelta = respuesta.json()['data']
        admitido = Parto.objects.exclude(pk=primero.pk).get()
        self.assertEqual(resuelta['status'], 'ADMITTED_DISTINCT')
        self.assertEqual((resuelta['captura']['status'], resuelta['captura']['parto_id']), ('CONFIRMED', str(admitido.pk)))
        self.assertEqual(resuelta['captura']['receipt'], {
            'operation_id': captura['operation_id'], 'status': 'EVIDENCE_PENDING',
            'received_at': resuelta['captura']['receipt']['received_at'],
            'resource_id': str(admitido.pk), 'resource_version': 1})
        # La operación de la captura sigue siendo de la revisión y guarda el parto como
        # resultado; el alta tiene su propia operación, a nombre de quien capturó.
        operacion = Operacion.objects.get(operation_id=captura['operation_id'])
        self.assertEqual((operacion.kind, operacion.resource_id, operacion.resource_version, operacion.safe_error),
                         ('BIRTH_REVIEW', BirthReview.objects.get().pk, 2, None))
        self.assertEqual(operacion.response_data['id'], str(admitido.pk))
        alta = Operacion.objects.get(kind='BIRTH_CREATE', resource_id=admitido.pk)
        self.assertEqual((alta.author_id, alta.status), (trabajadora.pk, 'CONFIRMED'))
        self.assertNotEqual(str(alta.operation_id), captura['operation_id'])
        despues = conteos()
        self.assertEqual({tabla: despues[tabla] - antes[tabla] for tabla in antes}, {
            'Parto': 1, 'CriaParto': 2, 'Animal': 2, 'EstanciaAnimal': 2, 'FolioEstancia': 2,
            'Operacion': 2, 'Auditoria': 2, 'BirthReview': 0})
        self.assertEqual(self.vivos(), vivos + 2)
        # El hecho es de quien lo capturó; la decisión, de quien la tomó.
        self.assertEqual((admitido.created_by_id, admitido.status, str(admitido.effective_date)),
                         (trabajadora.pk, 'CONFIRMED', captura['fecha_efectiva']))
        self.assertEqual(Auditoria.objects.get(action='BIRTH_CREATED', resource_id=admitido.pk).actor_id, trabajadora.pk)
        self.assertEqual(Auditoria.objects.get(action='RESOLVE').actor_id, self.duena.pk)
        revision = BirthReview.objects.get()
        self.assertEqual((revision.status, revision.decision, revision.admitted_birth_id), ('CONFIRMED', 'ADMIT_DISTINCT', admitido.pk))
        # El primero no se tocó.
        primero.refresh_from_db()
        self.assertEqual((primero.version, primero.crias.count()), (1, 2))
        # La autora repite su captura y recibe el parto que se guardó, sin otro alta.
        intermedio = conteos()
        repetida = self.enviar(captura, cliente)
        self.assertEqual(repetida.status_code, 201, repetida.content)
        parto = repetida.json()['data']
        self.assertEqual((parto['id'], parto['version'], parto['status']), (str(admitido.pk), 1, 'CONFIRMED'))
        self.assertEqual({c['client_ref'] for c in parto['client_refs']}, {c['client_ref'] for c in captura['crias']})
        self.assertEqual({c['id'] for c in parto['crias']},
                         {str(pk) for pk in admitido.crias.values_list('animal_id', flat=True)})
        self.assertEqual(conteos(), intermedio)

    def test_repetir_la_resolucion_devuelve_el_mismo_resultado_y_no_aplica_dos_veces(self):
        _, _, datos = self.dos_envios()
        cuerpo = {'operation_id': str(uuid4()), 'base_version': 1, 'decision': 'ADMIT_DISTINCT', 'first_resource_version': 1, 'motivo': MOTIVO}
        ruta = f'{self.raiz}/duplicate-reviews/{datos["id"]}/resolve/'
        primera = self.client.post(ruta, cuerpo, format='json')
        self.assertEqual(primera.status_code, 200, primera.content)
        antes = conteos()
        for _ in range(3):
            repetida = self.client.post(ruta, cuerpo, format='json')
            self.assertEqual(repetida.status_code, 200, repetida.content)
            self.assertEqual(repetida.json()['data'], primera.json()['data'])
        self.assertEqual(conteos(), antes)
        # La misma operación con otro contenido conserva el primer resultado.
        otra = self.client.post(ruta, {**cuerpo, 'decision': 'LINK_DUPLICATE'}, format='json')
        self.assertEqual((otra.status_code, otra.json()['error']['code']), (409, 'IDEMPOTENCY_CONFLICT'))
        self.assertEqual(conteos(), antes)

    def test_una_resolucion_no_se_reabre(self):
        _, _, datos = self.dos_envios()
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE').status_code, 200)
        antes = conteos()
        for decision in ('ADMIT_DISTINCT', 'LINK_DUPLICATE'):
            respuesta = self.resolver(datos['id'], decision)
            self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (409, 'STATE_CONFLICT'))
        self.assertEqual(conteos(), antes)
        self.assertEqual(Parto.objects.count(), 1)

    def test_si_el_primer_parto_cambio_hay_que_revisar_su_version_actual(self):
        primero, _, datos = self.dos_envios()
        Parto.objects.filter(pk=primero.pk).update(version=2)
        antes = conteos()
        for decision in ('LINK_DUPLICATE', 'ADMIT_DISTINCT'):
            respuesta = self.resolver(datos['id'], decision)
            self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (409, 'VERSION_CONFLICT'))
        self.assertEqual(conteos(), antes)
        self.assertEqual(BirthReview.objects.get().decision, '')
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE', first_resource_version=2).status_code, 200)

    def test_si_la_revision_cambio_hay_que_revisar_su_version_actual(self):
        _, _, datos = self.dos_envios()
        BirthReview.objects.filter(pk=datos['id']).update(version=2)
        antes = conteos()
        respuesta = self.resolver(datos['id'], 'LINK_DUPLICATE')
        self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (409, 'VERSION_CONFLICT'))
        self.assertEqual(conteos(), antes)
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE', base_version=2).status_code, 200)

    def test_admitir_vuelve_a_comprobar_al_responsable_de_la_captura(self):
        trabajadora, _ = self.trabajadora()
        _, _, datos = self.dos_envios(responsable_id=str(trabajadora.public_id))
        Vinculo.objects.filter(user=trabajadora, ranch=self.rancho).update(
            status='REVOKED', valid_until=timezone.now() - timedelta(minutes=1))
        antes = conteos()
        respuesta = self.resolver(datos['id'], 'ADMIT_DISTINCT')
        self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (409, 'STATE_CONFLICT'))
        self.assertEqual(conteos(), antes)
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE').status_code, 200)

    def test_admitir_con_un_folio_ya_ocupado_no_cambia_nada_y_despues_se_puede_enlazar(self):
        _, _, datos = self.dos_envios(segundo=[ficha('qa-cria-001')])
        antes = conteos()
        respuesta = self.resolver(datos['id'], 'ADMIT_DISTINCT')
        self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (409, 'ANIMAL_FOLIO_CONFLICT'))
        self.assertEqual(conteos(), antes)
        self.assertEqual((BirthReview.objects.get().status, BirthReview.objects.get().decision), ('UNDER_REVIEW', ''))
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE').status_code, 200)

    def test_admitir_otro_parto_de_la_misma_gestacion_es_conflicto_de_estado(self):
        gestacion = self.gestacion()
        _, _, datos = self.dos_envios(gestacion_id=str(gestacion.pk))
        antes = conteos()
        respuesta = self.resolver(datos['id'], 'ADMIT_DISTINCT')
        self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (409, 'STATE_CONFLICT'))
        self.assertEqual(conteos(), antes)
        self.assertEqual(Parto.objects.count(), 1)

    def test_una_captura_que_ya_no_se_puede_guardar_devuelve_conflicto_sin_campos_ajenos(self):
        _, _, datos = self.dos_envios()
        AnimalCatalogValue.objects.filter(kind='BREED').update(active=False)
        respuesta = self.resolver(datos['id'], 'ADMIT_DISTINCT')
        self.assertEqual(respuesta.status_code, 409, respuesta.content)
        self.assertEqual((respuesta.json()['error']['code'], respuesta.json()['error']['details']), ('STATE_CONFLICT', []))
        self.assertEqual(Parto.objects.count(), 1)

    def test_solo_el_dueno_ve_y_resuelve_en_un_rancho_independiente(self):
        _, trabajadora = self.trabajadora()
        _, ajena = self.cuenta('Cuenta ajena QA', '+12025550192')
        _, _, datos = self.dos_envios()
        antes = conteos()
        for cliente, esperado in ((trabajadora, 403), (ajena, 404), (APIClient(), 401)):
            with self.subTest(esperado=esperado):
                self.assertEqual(self.lista(cliente).status_code, esperado)
                self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE', cliente).status_code, esperado)
        self.assertEqual(conteos(), antes)
        self.assertEqual(BirthReview.objects.get().decision, '')

    def test_la_revision_de_otro_rancho_o_inexistente_no_se_encuentra(self):
        _, _, datos = self.dos_envios()
        otra_duena, otro_rancho = seed_owner()
        cliente = APIClient()
        authenticate_client(cliente, otra_duena)
        ruta = f'/api/v1/ranches/{otro_rancho.pk}/duplicate-reviews/{datos["id"]}/resolve/'
        cuerpo = {'operation_id': str(uuid4()), 'base_version': 1, 'decision': 'LINK_DUPLICATE', 'first_resource_version': 1, 'motivo': MOTIVO}
        self.assertEqual(cliente.post(ruta, cuerpo, format='json').status_code, 404)
        self.assertEqual(self.resolver(uuid4(), 'LINK_DUPLICATE').status_code, 404)
        self.assertEqual(cliente.get(f'/api/v1/ranches/{otro_rancho.pk}/duplicate-reviews/').json()['data'], [])
        self.assertEqual(BirthReview.objects.get().decision, '')

    def test_la_entrada_es_estricta(self):
        _, _, datos = self.dos_envios()
        antes = conteos()
        for cambios in ({'motivo': 'corto'}, {'motivo': None}, {'decision': 'DELETE_FIRST'}, {'first_resource_version': '1'},
                        {'first_resource_version': 0}, {'first_resource_version': True}, {'operation_id': 'no-es-uuid'},
                        {'base_version': '1'}, {'base_version': 0},
                        {'parto_id': str(uuid4())}):
            with self.subTest(cambios=cambios):
                respuesta = self.resolver(datos['id'], **{'decision': 'LINK_DUPLICATE', **cambios})
                self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (400, 'VALIDATION_ERROR'))
        for falta in ('decision', 'first_resource_version', 'base_version', 'motivo', 'operation_id'):
            with self.subTest(falta=falta):
                cuerpo = {'operation_id': str(uuid4()), 'base_version': 1, 'decision': 'LINK_DUPLICATE', 'first_resource_version': 1, 'motivo': MOTIVO}
                del cuerpo[falta]
                respuesta = self.client.post(f'{self.raiz}/duplicate-reviews/{datos["id"]}/resolve/', cuerpo, format='json')
                self.assertEqual(respuesta.status_code, 400, respuesta.content)
        self.assertEqual(conteos(), antes)

    def test_si_falla_la_auditoria_no_queda_ni_la_decision_ni_el_parto(self):
        from unittest.mock import patch
        _, captura, datos = self.dos_envios()
        antes = conteos()
        self.client.raise_request_exception = False
        with patch('apps.reproduction.duplicates.ContextoAuditoria.registrar', side_effect=RuntimeError('fallo simulado')):
            respuesta = self.resolver(datos['id'], 'ADMIT_DISTINCT')
        self.assertEqual(respuesta.status_code, 500)
        self.assertEqual(conteos(), antes)
        revision = BirthReview.objects.get()
        self.assertEqual((revision.status, revision.decision, revision.version), ('UNDER_REVIEW', '', 1))
        self.assertEqual(Operacion.objects.get(operation_id=captura['operation_id']).response_data, datos)


class RevisionAfiliadaTests(BaseDuplicados, TestCase):
    """Rancho afiliado: decide la asociación, no el dueño."""

    def setUp(self):
        self.preparar()
        self.afiliar()
        self.admin, self.cliente_admin = self.administradora()

    def test_bandeja_institucional_y_resolucion_quedan_en_asociacion_activa(self):
        _, _, datos = self.dos_envios(gestacion_id=str(self.gestacion().pk))
        vinculo = Vinculo.objects.get(user=self.admin, association=self.asociacion)
        vinculo.permissions = [PermissionCode.CORRECTION_RESOLVE.value]
        vinculo.save(update_fields=['permissions'])
        otra = Association.objects.create(name='Otra asociación QA')
        Vinculo.objects.create(user=self.admin, association=otra, scope_type='ASSOCIATION',
            profile=vinculo.profile, permissions=vinculo.permissions, valid_from=vinculo.valid_from)
        propia_raiz = f'/api/v1/associations/{self.asociacion.pk}'
        otra_raiz = f'/api/v1/associations/{otra.pk}'
        cliente = self.cliente_admin

        response = cliente.get(f'{propia_raiz}/duplicate-reviews/?status=UNDER_REVIEW&page_size=1')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['meta']['pagination']['total_items'], 1)
        (fila,) = response.json()['data']
        self.assertEqual((fila['id'], fila['ranch_id'], fila['ranch_name'], fila['association_id']),
            (datos['id'], str(self.rancho.pk), self.rancho.name, str(self.asociacion.pk)))
        self.assertEqual(fila['madre_folio'], 'QA-MADRE-001')
        self.assertEqual(fila['captura']['actor_name'], self.duena.nombre)
        self.assertEqual(fila['primer_envio']['actor_name'], self.duena.nombre)
        self.assertEqual(cliente.get(f'{otra_raiz}/duplicate-reviews/').json()['data'], [])
        self.assertEqual(cliente.get(f'{otra_raiz}/duplicate-reviews/?ranch_id={self.rancho.pk}').status_code, 404)
        self.assertEqual(self.client.get(f'{propia_raiz}/duplicate-reviews/').status_code, 404)

        path = f'/ranches/{self.rancho.pk}/duplicate-reviews/{fila["id"]}/resolve/'
        decision = {'operation_id': str(uuid4()), 'base_version': fila['version'],
            'decision': 'LINK_DUPLICATE', 'first_resource_version': fila['primer_envio']['version'], 'motivo': MOTIVO}
        self.assertEqual(cliente.post(otra_raiz + path, decision, format='json').status_code, 404)
        self.assertFalse(Operacion.objects.filter(operation_id=decision['operation_id']).exists())
        resolved = cliente.post(propia_raiz + path, decision, format='json')
        self.assertEqual(resolved.status_code, 200, resolved.content)
        self.assertEqual(resolved.json()['data']['status'], 'LINKED_DUPLICATE')
        self.assertEqual(cliente.post(propia_raiz + path, decision, format='json').json()['data'], resolved.json()['data'])

        now = timezone.now()
        Afiliacion.objects.filter(ranch=self.rancho).update(status='ENDED', ended_at=now)
        Afiliacion.objects.create(ranch=self.rancho, association=otra, status='ACTIVE', terms_version='1',
            requested_by=self.duena, requested_at=now, active_from=now)
        for root in (propia_raiz, otra_raiz):
            self.assertEqual(cliente.get(f'{root}/duplicate-reviews/').json()['data'], [])
            self.assertEqual(cliente.post(root + path, decision, format='json').status_code, 404)

    def test_bandeja_para_tecnica_requiere_asignacion_y_acreditacion_del_rancho(self):
        _, _, datos = self.dos_envios(gestacion_id=str(self.gestacion().pk))
        tecnica, cliente = self.cuenta('Técnica QA', '+12025550194')
        now = timezone.now()
        vinculo = Vinculo.objects.create(user=tecnica, association=self.asociacion, scope_type='ASSOCIATION',
            profile='EVALUATOR_TECH', profile_version='1.1', permissions=[PermissionCode.CORRECTION_RESOLVE.value],
            valid_from=now)
        ruta = f'/api/v1/associations/{self.asociacion.pk}/duplicate-reviews/'
        self.assertEqual(cliente.get(ruta).json()['data'], [])
        vinculo.delegated_ranches.add(self.rancho)
        self.assertEqual(cliente.get(ruta).json()['data'], [])
        ProfessionalAccreditation.objects.create(user=tecnica, ranch=self.rancho, verified_by=self.admin,
            reference='Acreditación sintética QA', valid_from=now)
        self.assertEqual([row['id'] for row in cliente.get(ruta).json()['data']], [datos['id']])

    def test_con_gestacion_y_en_el_mes_la_asociacion_resuelve_y_el_dueno_no(self):
        gestacion = self.gestacion()
        primero, captura, datos = self.dos_envios(gestacion_id=str(gestacion.pk))
        self.assertEqual(datos['motivo_revision'], 'POSSIBLE_DUPLICATE')
        self.assertFalse(BirthReview.objects.get().institutional_review)
        # El dueño ve su rancho pero no decide; otra asociación ni siquiera lo encuentra.
        self.assertEqual(self.lista().status_code, 403)
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE').status_code, 403)
        otra = Association.objects.create(name='Otra asociación QA (ficticia)', status='ACTIVE')
        _, cliente_ajeno = self.administradora(otra, '+12025550193')
        self.assertEqual(self.lista(cliente_ajeno).status_code, 404)
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE', cliente_ajeno).status_code, 404)
        self.assertEqual(BirthReview.objects.get().decision, '')

        fila = self.lista(self.cliente_admin).json()['data'][0]
        self.assertEqual((fila['coincidencia'], fila['primer_envio']['gestacion_id']), ('PREGNANCY', str(gestacion.pk)))
        respuesta = self.resolver(datos['id'], 'LINK_DUPLICATE', self.cliente_admin)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        self.assertEqual(respuesta.json()['data']['resolucion']['resolved_by'], str(self.admin.public_id))
        self.assertEqual(Auditoria.objects.get(action='RESOLVE').actor_id, self.admin.pk)
        self.assertEqual((Parto.objects.count(), CriaParto.objects.count()), (1, 2))

    def test_quien_capturo_no_resuelve_su_propia_captura_aunque_sea_de_la_asociacion(self):
        gestacion = self.gestacion()
        trabajadora, cliente = self.trabajadora()
        _, _, datos = self.dos_envios(cliente, gestacion_id=str(gestacion.pk))
        # Deja el rancho y entra a la administración de la asociación: tiene la facultad,
        # pero no sobre lo que ella misma capturó (RF-19).
        Vinculo.objects.filter(user=trabajadora, ranch=self.rancho).update(
            status='REVOKED', valid_until=timezone.now() - timedelta(minutes=1))
        Vinculo.objects.create(
            user=trabajadora, association=self.asociacion, scope_type='ASSOCIATION', profile='ASSOCIATION_ADMIN',
            status='ACTIVE', permissions=[p.value for p in PROFILE_CATALOG['1.0']['ASSOCIATION_ADMIN'].max_permissions],
            valid_from=timezone.now() - timedelta(days=30))
        self.assertEqual(self.lista(cliente).status_code, 200)
        for decision in ('ADMIT_DISTINCT', 'LINK_DUPLICATE'):
            self.assertEqual(self.resolver(datos['id'], decision, cliente).status_code, 403)
        self.assertEqual((BirthReview.objects.get().decision, Parto.objects.count()), ('', 1))
        # Otra persona de la misma asociación sí puede.
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE', self.cliente_admin).status_code, 200)

    def test_sin_gestacion_el_primer_envio_es_la_captura_que_espera_a_la_asociacion(self):
        """Ninguna de las dos capturas es todavía un parto: la segunda no pasa por alto a la primera."""
        primera = self.enviar(self.cuerpo([ficha('QA-CRIA-001')]))
        self.assertEqual(primera.status_code, 202, primera.content)
        self.assertEqual(primera.json()['data']['motivo_revision'], 'INSTITUTIONAL_REVIEW')
        captura = self.cuerpo([ficha('QA-OTRA-001')])
        segunda = self.enviar(captura)
        self.assertEqual(segunda.status_code, 202, segunda.content)
        datos = segunda.json()['data']
        self.assertEqual(datos['motivo_revision'], 'POSSIBLE_DUPLICATE')
        revision = BirthReview.objects.get(pk=datos['id'])
        self.assertEqual((str(revision.first_review_id), revision.first_birth_id, revision.match_basis, revision.institutional_review),
                         (primera.json()['data']['id'], None, 'MOTHER_DATE', True))
        self.assertEqual((Parto.objects.count(), Animal.objects.count()), (0, 1))

        (fila,) = self.lista(self.cliente_admin).json()['data']
        self.assertEqual((fila['primer_envio']['tipo'], fila['primer_envio']['id'], fila['primer_envio']['version']),
                         ('REVIEW', primera.json()['data']['id'], 1))
        self.assertEqual([c['folio'] for c in fila['primer_envio']['crias']], ['QA-CRIA-001'])
        self.assertTrue(fila['captura']['revision_institucional'])

        # Distinta, pero una decisión sobre duplicidad no aprueba la excepción institucional.
        respuesta = self.resolver(datos['id'], 'ADMIT_DISTINCT', self.cliente_admin)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        resuelta = respuesta.json()['data']
        self.assertEqual((resuelta['status'], resuelta['captura']['status'], resuelta['captura']['motivo_revision'],
                          resuelta['captura']['parto_id']), ('ADMITTED_DISTINCT', 'UNDER_REVIEW', 'INSTITUTIONAL_REVIEW', None))
        self.assertEqual(resuelta['captura']['receipt'], {
            'operation_id': captura['operation_id'], 'status': 'UNDER_REVIEW',
            'received_at': resuelta['captura']['receipt']['received_at'],
            'resource_id': datos['id'], 'resource_version': 2})
        operacion = Operacion.objects.get(operation_id=captura['operation_id'])
        self.assertEqual((operacion.kind, operacion.resource_id, operacion.safe_error), ('BIRTH_REVIEW', revision.pk, None))
        self.assertEqual((Parto.objects.count(), Animal.objects.count()), (0, 1))
        repetida = self.enviar(captura)
        self.assertEqual(repetida.status_code, 202, repetida.content)
        self.assertEqual(repetida.json()['data'], {
            'id': datos['id'], 'version': 2, 'status': 'UNDER_REVIEW', 'motivo_revision': 'INSTITUTIONAL_REVIEW'})
        self.assertEqual(self.lista(self.cliente_admin, '?status=UNDER_REVIEW').json()['data'], [])

    def test_enlazar_a_una_captura_en_revision_no_inventa_un_parto(self):
        primera = self.enviar(self.cuerpo([ficha('QA-CRIA-001')]))
        segunda = self.enviar(self.cuerpo([ficha('QA-OTRA-001')]))
        respuesta = self.resolver(segunda.json()['data']['id'], 'LINK_DUPLICATE', self.cliente_admin)
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        resuelta = respuesta.json()['data']
        self.assertEqual((resuelta['status'], resuelta['captura']['status']), ('LINKED_DUPLICATE', 'REJECTED'))
        # Sin primer parto, el acuse sigue apuntando a la captura conservada.
        self.assertEqual((resuelta['captura']['receipt']['status'], resuelta['captura']['receipt']['resource_id']), ('REJECTED', segunda.json()['data']['id']))
        self.assertEqual(Parto.objects.count(), 0)
        # La primera sigue esperando su revisión, intacta.
        original = BirthReview.objects.get(pk=primera.json()['data']['id'])
        self.assertEqual((original.status, original.version, original.decision), ('UNDER_REVIEW', 1, ''))

    def test_salida_pendiente_sigue_siendo_afiliado_y_afiliacion_terminada_ya_no(self):
        gestacion = self.gestacion()
        _, _, datos = self.dos_envios(gestacion_id=str(gestacion.pk))
        now = timezone.now()
        Afiliacion.objects.update(status='WITHDRAWAL_PENDING', withdrawal_requested_at=now,
                                  withdrawal_due_at=now + timedelta(days=1))
        self.assertEqual(self.lista().status_code, 403)
        self.assertEqual(self.lista(self.cliente_admin).status_code, 200)
        Afiliacion.objects.update(status='ENDED', ended_at=timezone.now())
        self.assertEqual(self.lista(self.cliente_admin).status_code, 403)
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE', self.cliente_admin).status_code, 403)
        self.assertEqual(self.resolver(datos['id'], 'LINK_DUPLICATE').status_code, 200)


class RestriccionesTests(BaseDuplicados, TestCase):
    """La base sostiene lo que el servicio promete."""

    def setUp(self):
        self.preparar()
        self.primero, _, datos = self.dos_envios()
        self.revision = BirthReview.objects.get(pk=datos['id'])

    def _rechaza(self, **cambios):
        with self.assertRaises(IntegrityError), transaction.atomic():
            BirthReview.objects.filter(pk=self.revision.pk).update(**cambios)

    def test_estados_decisiones_y_coincidencias_conocidos(self):
        self._rechaza(status='DELETED')
        self._rechaza(decision='DELETE_FIRST')
        self._rechaza(match_basis='FOLIO')

    def test_un_solo_primer_envio_y_nunca_ella_misma(self):
        self._rechaza(first_review=self.revision, first_birth=None)
        self._rechaza(first_birth=None, match_basis='MOTHER_DATE')
        self._rechaza(match_basis='')

    def test_una_decision_exige_responsable_fecha_motivo_y_version(self):
        self._rechaza(decision='LINK_DUPLICATE', status='REJECTED')
        self._rechaza(resolved_by=self.duena)
        completa = dict(decision='LINK_DUPLICATE', status='REJECTED', resolved_by=self.duena,
                        resolved_at=timezone.now(), first_version_reviewed=1, resolution_reason=MOTIVO)
        self._rechaza(**{**completa, 'resolution_reason': ''})
        self._rechaza(**{**completa, 'status': 'UNDER_REVIEW'})
        self._rechaza(**{**completa, 'admitted_birth': self.primero})
        BirthReview.objects.filter(pk=self.revision.pk).update(**completa)

    def test_confirmada_solo_con_su_parto_y_cada_parto_admitido_una_vez(self):
        self._rechaza(status='CONFIRMED')
        self._rechaza(admitted_birth=self.primero)
        self._rechaza(decision='ADMIT_DISTINCT', resolved_by=self.duena, resolved_at=timezone.now(),
                      first_version_reviewed=1, resolution_reason=MOTIVO)


class MigracionTests(BaseDuplicados, TestCase):
    def setUp(self):
        self.preparar()

    def test_las_revisiones_previas_reciben_su_primer_parto_y_su_marca_institucional(self):
        migracion = import_module('apps.core.migrations.0013_revision_duplicados_parto')
        primero, _, datos = self.dos_envios()
        # Como quedaban antes de API-027: sin primer envío y, en afiliados, con motivo institucional.
        BirthReview.objects.filter(pk=datos['id']).update(first_birth=None, match_basis='', reason='INSTITUTIONAL_REVIEW')
        sola = BirthReview.objects.create(
            ranch=self.rancho, mother=self.madre, reason='INSTITUTIONAL_REVIEW',
            payload={'fecha_efectiva': '2026-01-05', 'crias': []})
        ilegible = BirthReview.objects.create(
            ranch=self.rancho, mother=self.madre, reason='POSSIBLE_DUPLICATE', payload={'fecha_efectiva': 'ayer'})
        migracion.marcar_revisiones_previas(django_apps, SimpleNamespace(connection=connection))
        revision = BirthReview.objects.get(pk=datos['id'])
        self.assertEqual((revision.first_birth_id, revision.match_basis, revision.institutional_review, revision.version),
                         (primero.pk, 'MOTHER_DATE', True, 1))
        sola.refresh_from_db()
        self.assertEqual((sola.first_birth_id, sola.match_basis, sola.institutional_review), (None, '', True))
        ilegible.refresh_from_db()
        self.assertEqual((ilegible.first_birth_id, ilegible.institutional_review), (None, False))


class ConcurrenciaTests(BaseDuplicados, TransactionTestCase):
    """Una conexión real a PostgreSQL por petición simultánea."""

    def setUp(self):
        self.preparar()
        self.acceso = self.client._credentials['HTTP_AUTHORIZATION']

    def _simultaneas(self, llamadas):
        barrera = Barrier(len(llamadas))

        def ejecutar(llamada):
            try:
                cliente = APIClient()
                cliente.credentials(HTTP_AUTHORIZATION=self.acceso)
                barrera.wait(timeout=30)
                respuesta = llamada(cliente)
                return respuesta.status_code, respuesta.json()
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=len(llamadas)) as grupo:
            return list(grupo.map(ejecutar, llamadas))

    def test_seis_capturas_simultaneas_del_mismo_parto_dejan_un_parto_y_cinco_revisiones(self):
        cuerpos = [self.cuerpo([ficha(f'QA-CRIA-{indice}')]) for indice in range(6)]
        respuestas = self._simultaneas([(lambda cliente, c=c: self.enviar(c, cliente)) for c in cuerpos])
        self.assertEqual(sorted(estado for estado, _ in respuestas), [201, 202, 202, 202, 202, 202], respuestas)
        parto = Parto.objects.get()
        self.assertEqual((CriaParto.objects.count(), Animal.objects.exclude(pk=self.madre.pk).count()), (1, 1))
        self.assertEqual(list(BirthReview.objects.values_list('first_birth_id', 'match_basis', 'reason').distinct()),
                         [(parto.pk, 'MOTHER_DATE', 'POSSIBLE_DUPLICATE')])
        self.assertEqual(BirthReview.objects.count(), 5)

    def test_resoluciones_simultaneas_distintas_solo_aplican_una(self):
        _, _, datos = self.dos_envios()
        decisiones = ['ADMIT_DISTINCT', 'LINK_DUPLICATE'] * 3
        respuestas = self._simultaneas([
            (lambda cliente, d=d: self.resolver(datos['id'], d, cliente)) for d in decisiones])
        self.assertEqual(sorted(estado for estado, _ in respuestas), [200, 409, 409, 409, 409, 409], respuestas)
        self.assertEqual({c['error']['code'] for estado, c in respuestas if estado == 409}, {'STATE_CONFLICT'})
        ganadora = next(c['data'] for estado, c in respuestas if estado == 200)
        revision = BirthReview.objects.get()
        self.assertEqual(revision.decision, ganadora['resolucion']['decision'])
        self.assertEqual(revision.version, 2)
        self.assertEqual(Parto.objects.count(), 2 if revision.decision == 'ADMIT_DISTINCT' else 1)
        self.assertEqual(Auditoria.objects.filter(action='RESOLVE').count(), 1)
        self.assertEqual(Operacion.objects.filter(kind='BIRTH_DUPLICATE_RESOLVE').count(), 1)

    def test_resolver_y_capturar_a_la_vez_en_el_mismo_rancho_no_se_bloquean(self):
        primero, _, datos = self.dos_envios()
        capturas = [self.cuerpo([ficha(f'QA-MAS-{indice}')]) for indice in range(4)]
        respuestas = self._simultaneas(
            [lambda cliente: self.resolver(datos['id'], 'ADMIT_DISTINCT', cliente)]
            + [(lambda cliente, c=c: self.enviar(c, cliente)) for c in capturas])
        self.assertEqual([estado for estado, _ in respuestas], [200, 202, 202, 202, 202], respuestas)
        self.assertEqual((Parto.objects.count(), BirthReview.objects.count()), (2, 5))
        # Las nuevas apuntan al primer parto recibido, se haya admitido ya el otro o no.
        self.assertEqual(set(BirthReview.objects.values_list('first_birth_id', flat=True)), {primero.pk})

    def test_la_misma_resolucion_enviada_a_la_vez_se_aplica_una_vez(self):
        primero, _, datos = self.dos_envios()
        cuerpo = {'operation_id': str(uuid4()), 'base_version': 1, 'decision': 'ADMIT_DISTINCT', 'first_resource_version': 1, 'motivo': MOTIVO}
        ruta = f'{self.raiz}/duplicate-reviews/{datos["id"]}/resolve/'
        respuestas = self._simultaneas([(lambda cliente: cliente.post(ruta, cuerpo, format='json'))] * 6)
        self.assertEqual({estado for estado, _ in respuestas}, {200}, respuestas)
        self.assertEqual(len({json.dumps(c['data'], sort_keys=True) for _, c in respuestas}), 1)
        self.assertEqual((Parto.objects.count(), CriaParto.objects.count()), (2, 4))
        self.assertEqual(Auditoria.objects.filter(action='RESOLVE').count(), 1)
        self.assertEqual(Auditoria.objects.filter(action='BIRTH_CREATED').count(), 2)
