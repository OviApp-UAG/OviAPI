"""Pruebas de API-038: configurar y confirmar destetes parciales/totales (RF-08, RF-11, RF-15; A-16).

Datos sintéticos de ensayo; no representan animales ni cuentas reales.
"""
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from itertools import count
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PermissionCode
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalFact
from apps.animals.models import Animal, Corral, EstanciaAnimal, FolioEstancia, Medicion
from apps.animals.projections import animal_data
from apps.animals.weaning import WeaningInput, WeaningsView
from apps.animals.weaning_config import (
    INITIAL_DAYS, WeaningRecordsView, confirm_weaning, current_reference, expected_weaning,
)
from apps.animals.weaning_config_models import WeaningDetail, WeaningExpectation, WeaningPreview, WeaningReference
from apps.auditing.models import Auditoria
from apps.core.domain import ranch_today, write_operation
from apps.core.exceptions import IdempotencyConflict, StateConflict, VersionConflict
from apps.core.models import Operacion
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import OWNER_PERMISSIONS
from apps.reproduction.models import CriaParto, Parto

_seq = count(1)
MOTIVO = 'Ajuste sintético de la referencia de destete'
WORKER_PERMISSIONS = ['ranch.read', 'animal.read', 'animal.capture', 'measurement.read', 'measurement.capture']


def usuario(nombre):
    return get_user_model().objects.create_user(nombre=nombre, phone=f'+1202557{next(_seq):04d}', phone_verified=True)


def rancho(dueno, nombre='Rancho QA destete'):
    ranch = Ranch.objects.create(name=nombre, country='MX', state='Jalisco', municipality='QA', locality=nombre,
        descriptive_location='Predio sintético de pruebas', official_owner=dueno, timezone='America/Mexico_City')
    vincular(dueno, ranch, OWNER_PERMISSIONS, 'OWNER')
    return ranch


def vincular(user, ranch, permissions, profile):
    return Vinculo.objects.create(user=user, ranch=ranch, scope_type='RANCH', profile=profile, status='ACTIVE',
        permissions=permissions, valid_from=timezone.now() - timedelta(days=400))


def animal_en(dueno, ranch, *, nacimiento, sexo='FEMALE', motivo='BIRTH'):
    animal = Animal.objects.create(sex=sexo, breed_code='PELIBUEY', color_code='BLANCO', registered_at=timezone.now(),
        birth_date=nacimiento, registry_status='PROVISIONAL')
    stay = EstanciaAnimal.objects.create(animal=animal, ranch=ranch, custodian=dueno, entry_date=nacimiento,
        entry_reason=motivo)
    folio = f'QA-D-{next(_seq):05d}'
    FolioEstancia.objects.create(estancia=stay, ranch=ranch, folio=folio, folio_normalizado=folio,
        valid_from=datetime.combine(nacimiento, datetime.min.time(), dt_timezone.utc))
    return animal, stay


def parto(dueno, ranch, madre, nacimiento, condiciones=('LIVE', 'LIVE')):
    birth = Parto.objects.create(mother=madre, ranch=ranch, effective_date=nacimiento, responsible=dueno)
    crias = []
    for condicion in condiciones:
        cria, _ = animal_en(dueno, ranch, nacimiento=nacimiento)
        CriaParto.objects.create(birth=birth, animal=cria, client_ref=uuid4(), birth_condition=condicion)
        crias.append(cria)
    return crias


def codigo(response):
    return response.status_code, (response.data.get('error') or {}).get('code')


class DesteteBase(TestCase):
    def setUp(self):
        self.owner = usuario('Dueña QA destete')
        self.ranch = rancho(self.owner)
        self.hoy = ranch_today(self.ranch)
        self.madre, self.madre_stay = animal_en(self.owner, self.ranch, nacimiento=self.hoy - timedelta(days=900))
        self.nacimiento = self.hoy - timedelta(days=80)
        self.cria_a, self.cria_b = parto(self.owner, self.ranch, self.madre, self.nacimiento)
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.root = f'/api/v1/ranches/{self.ranch.pk}'

    def confirmar(self, crias, *, dia=None, actor=None, operation_id=None, ranch=None):
        actor, ranch = actor or self.owner, ranch or self.ranch
        data = {'operation_id': operation_id or str(uuid4()), 'fecha_efectiva': (dia or self.hoy).isoformat(),
                'responsable_id': str(actor.public_id), 'crias': crias}
        parsed = WeaningInput(data=data)
        self.assertTrue(parsed.is_valid(), parsed.errors)
        values = parsed.validated_data
        return write_operation(actor, ranch.pk, PermissionCode.ANIMAL_CAPTURE, values, 'WEANING_CREATE',
            str(ranch.pk), str(uuid4()), lambda locked: confirm_weaning(actor, locked, values))

    def cria(self, animal, **extra):
        animal.refresh_from_db()
        return {'animal_id': str(animal.pk), 'version': animal.version, **extra}

    def estado(self, animal):
        stay = EstanciaAnimal.objects.select_related('animal', 'ranch').get(animal=animal, ranch=self.ranch)
        return animal_data(stay, self.hoy)

    def preview(self, dias, aplicar, *, operation_id=None, client=None):
        return (client or self.client).post(f'{self.root}/weaning-settings/previews/', {
            'operation_id': operation_id or str(uuid4()), 'dias_referencia': dias, 'aplicar_existentes': aplicar,
            'motivo': MOTIVO}, format='json')

    def apply(self, preview, *, operation_id=None, version=None, client=None):
        return (client or self.client).post(f'{self.root}/weaning-settings/apply/', {
            'operation_id': operation_id or str(uuid4()), 'preview_id': preview['id'],
            'preview_version': version or preview['version']}, format='json')


class CorralsAndWeaningAlertsTests(DesteteBase):
    def test_owner_creates_assigns_and_lists_a_corral(self):
        response = self.client.post(f'{self.root}/corrals/', {
            'operation_id': str(uuid4()), 'nombre': 'Corral sintético',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        corral = response.json()['data']
        animal = self.cria_a
        assignment = self.client.post(f'{self.root}/animals/{animal.pk}/corral-assignments/', {
            'operation_id': str(uuid4()), 'base_version': animal.version, 'corral_id': corral['id'],
            'fecha_efectiva': self.hoy.isoformat(), 'responsable_id': str(self.owner.public_id),
        }, format='json')
        self.assertEqual(assignment.status_code, 200, assignment.data)
        response = self.client.get(f'{self.root}/corrals/?status=ACTIVE')
        self.assertEqual([row['id'] for row in response.json()['data']], [corral['id']])
        blocked = self.client.patch(f'{self.root}/corrals/{corral["id"]}/', {
            'operation_id': str(uuid4()), 'base_version': corral['version'], 'activo': False,
        }, format='json')
        self.assertEqual(blocked.status_code, 409, blocked.data)

    def test_due_weaning_alert_disappears_after_recording_weaning(self):
        url = f'{self.root}/alerts/?tipo=WEANING&animal_id={self.cria_a.pk}'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.data)
        alert, = response.json()['data']
        self.assertEqual((alert['animal_id'], alert['momento']), (str(self.cria_a.pk), 'PENDIENTE'))
        self.confirmar([self.cria(self.cria_a, peso_kg=20)])
        self.assertEqual(self.client.get(url).json()['data'], [])

    def test_weaning_alert_recognition_and_silence_are_personal(self):
        url = f'{self.root}/alerts/?tipo=WEANING&animal_id={self.cria_a.pk}'
        alert, = self.client.get(url).json()['data']
        acknowledgement = f"{self.root}/alerts/{alert['id']}/acknowledge/"
        count = AnimalFact.objects.filter(kind='WEANING').count()
        recognized = self.client.post(acknowledgement, {}, format='json')
        self.assertEqual(recognized.status_code, 200, recognized.data)
        self.assertFalse(recognized.json()['data']['silenciado'])
        silenced = self.client.post(acknowledgement, {'silenciar': True}, format='json')
        self.assertEqual(silenced.status_code, 200, silenced.data)
        self.assertTrue(silenced.json()['data']['silenciado'])
        self.assertEqual(recognized.json()['data']['acknowledged_at'], silenced.json()['data']['acknowledged_at'])
        self.assertEqual(self.client.get(url).json()['data'], [])
        self.assertEqual(AnimalFact.objects.filter(kind='WEANING').count(), count)

        worker = usuario('Trabajador responsable')
        Vinculo.objects.create(user=worker, ranch=self.ranch, scope_type='RANCH', profile='WORKER',
                               status='ACTIVE', permissions=WORKER_PERMISSIONS, valid_from=timezone.now())
        client = APIClient()
        authenticate_client(client, worker)
        self.assertEqual([item['id'] for item in client.get(url).json()['data']], [alert['id']])


class ReferenciaDeDesteteTests(DesteteBase):
    def test_referencia_inicial_de_75_dias_sin_escribir(self):
        operaciones, auditorias = Operacion.objects.count(), Auditoria.objects.count()
        response = self.client.get(f'{self.root}/weaning-settings/')
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data['data'] if 'data' in response.data else response.data
        self.assertEqual((data['dias_referencia'], data['version'], data['inicial']), (INITIAL_DAYS, 1, True))
        self.assertEqual(len(data['historial']), 1)
        # ADR-008: la consulta no crea la versión inicial ni otra cosa.
        self.assertFalse(WeaningReference.objects.exists())
        self.assertEqual((Operacion.objects.count(), Auditoria.objects.count()), (operaciones, auditorias))
        esperado = expected_weaning(self.ranch, self.cria_a)
        self.assertEqual(esperado['fecha_prevista'], self.nacimiento + timedelta(days=75))

    def test_vista_previa_no_cambia_fechas_y_lista_solo_lactantes_activas(self):
        muerta, = parto(self.owner, self.ranch, self.madre, self.hoy - timedelta(days=30), ('LIVE',))
        AnimalFact.objects.create(animal=muerta, stay=muerta.estancias.get(), kind='DEATH', responsible=self.owner,
            effective_date=self.hoy - timedelta(days=5))
        mortinata, = parto(self.owner, self.ranch, self.madre, self.hoy - timedelta(days=20), ('STILLBORN',))
        comprada, _ = animal_en(self.owner, self.ranch, nacimiento=self.hoy - timedelta(days=40), motivo='PURCHASE')
        self.confirmar([self.cria(self.cria_b, sin_peso_motivo='Sin báscula disponible ese día')])
        response = self.preview(60, True)
        self.assertEqual(response.status_code, 201, response.data)
        data = response.data
        self.assertEqual([c['animal_id'] for c in data['crias']], [str(self.cria_a.pk)])
        fila = data['crias'][0]
        self.assertEqual(fila['fecha_prevista_actual'], (self.nacimiento + timedelta(days=75)).isoformat())
        self.assertEqual(fila['fecha_prevista_nueva'], (self.nacimiento + timedelta(days=60)).isoformat())
        self.assertEqual((data['estado'], data['version'], data['configuracion_base']), ('PENDING', 1, {'version': 1, 'dias_referencia': 75}))
        for excluida in (muerta, mortinata, comprada, self.cria_b):
            self.assertNotIn(str(excluida.pk), [c['animal_id'] for c in data['crias']])
        # La vista previa no cambia nada todavía.
        self.assertFalse(WeaningReference.objects.exists())
        self.assertFalse(WeaningExpectation.objects.exists())
        self.assertEqual(expected_weaning(self.ranch, self.cria_a)['dias_referencia'], 75)

    def test_validaciones_de_entrada(self):
        for dias, aplicar, campo in ((0, True, 'dias_referencia'), (3_000_000, True, 'dias_referencia'),
                                     ('60', True, 'dias_referencia'), (60, 'true', 'aplicar_existentes')):
            with self.subTest(dias=dias, aplicar=aplicar):
                response = self.preview(dias, aplicar)
                self.assertEqual(response.status_code, 400, response.data)
        sin_motivo = self.client.post(f'{self.root}/weaning-settings/previews/', {
            'operation_id': str(uuid4()), 'dias_referencia': 60, 'aplicar_existentes': False, 'motivo': 'corto'}, format='json')
        self.assertEqual(sin_motivo.status_code, 400)
        self.assertFalse(WeaningPreview.objects.exists())

    def test_sin_confirmar_existentes_rige_solo_nacimientos_futuros(self):
        de_hoy, = parto(self.owner, self.ranch, self.madre, self.hoy, ('LIVE',))
        preview = self.preview(60, False).data
        self.assertTrue(all(not fila['se_actualiza'] for fila in preview['crias']))
        response = self.apply(preview)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual((response.data['configuracion']['version'], response.data['configuracion']['dias_referencia']), (2, 60))
        self.assertEqual(response.data['crias_actualizadas'], [])
        # Las existentes conservan su fecha, incluida la nacida hoy y ya registrada.
        self.assertEqual(expected_weaning(self.ranch, self.cria_a)['dias_referencia'], 75)
        self.assertEqual(expected_weaning(self.ranch, de_hoy)['dias_referencia'], 75)
        self.assertEqual(expected_weaning(self.ranch, de_hoy)['origen'], 'CONSERVADA')
        # Un nacimiento registrado después del cambio usa la referencia nueva.
        nueva, = parto(self.owner, self.ranch, self.madre, self.hoy, ('LIVE',))
        self.assertEqual(expected_weaning(self.ranch, nueva), {
            'version': 2, 'dias_referencia': 60, 'fecha_prevista': self.hoy + timedelta(days=60), 'origen': 'POR_NACIMIENTO'})
        settings = self.client.get(f'{self.root}/weaning-settings/').data
        self.assertEqual([v['version'] for v in settings['historial']], [2, 1])
        self.assertEqual(settings['motivo'], MOTIVO)

    def test_confirmar_existentes_cambia_fechas_pero_no_destetes_hechos(self):
        self.confirmar([self.cria(self.cria_b, peso_kg=18.5)])
        detalle = WeaningDetail.objects.get()
        antes = (detalle.expected_date, detalle.reference_days, AnimalFact.objects.get(kind='WEANING').effective_date)
        preview = self.preview(90, True).data
        response = self.apply(preview)
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([c['animal_id'] for c in response.data['crias_actualizadas']], [str(self.cria_a.pk)])
        self.assertEqual(expected_weaning(self.ranch, self.cria_a), {
            'version': 2, 'dias_referencia': 90, 'fecha_prevista': self.nacimiento + timedelta(days=90), 'origen': 'CONFIRMADA'})
        detalle.refresh_from_db()
        self.assertEqual((detalle.expected_date, detalle.reference_days, AnimalFact.objects.get(kind='WEANING').effective_date), antes)
        # Aplicar una referencia no desteta a nadie.
        self.assertEqual(AnimalFact.objects.filter(kind='WEANING').count(), 1)
        self.assertEqual(self.estado(self.cria_a)['etapa']['etapa'], 'SUCKLING')

    def test_aplicar_revalida_crias_versiones_y_configuracion(self):
        preview = self.preview(60, True).data
        # Una versión de vista previa que no es la vigente no se aplica.
        self.assertEqual(codigo(self.apply(preview, version=2)), (409, 'VERSION_CONFLICT'))
        self.assertFalse(WeaningReference.objects.exists())
        self.confirmar([self.cria(self.cria_a, sin_peso_motivo='Sin báscula disponible ese día')])
        cambio = self.apply(preview)
        self.assertEqual(codigo(cambio), (409, 'STATE_CONFLICT'))
        self.assertFalse(WeaningReference.objects.exists())
        vieja = self.preview(50, False).data
        self.assertEqual(self.apply(self.preview(60, False).data).status_code, 200)
        # La configuración avanzó: la vista previa anterior ya no aplica.
        self.assertEqual(codigo(self.apply(vieja)), (409, 'VERSION_CONFLICT'))
        self.assertEqual(codigo(self.apply(vieja, version=7)), (409, 'VERSION_CONFLICT'))
        self.assertEqual(current_reference(self.ranch)['version'], 2)

    def test_aplicar_es_idempotente_y_no_repite_la_version(self):
        preview = self.preview(60, True).data
        operation_id = str(uuid4())
        primera = self.apply(preview, operation_id=operation_id)
        repetida = self.apply(preview, operation_id=operation_id)
        self.assertEqual((primera.status_code, repetida.status_code), (200, 200))
        self.assertEqual(primera.data, repetida.data)
        self.assertEqual(WeaningReference.objects.count(), 1)
        self.assertEqual(WeaningExpectation.objects.count(), 2)
        # Ya aplicada: con su versión nueva es conflicto de estado; con la original, de versión.
        self.assertEqual(codigo(self.apply(preview, operation_id=str(uuid4()), version=2)), (409, 'STATE_CONFLICT'))
        self.assertEqual(codigo(self.apply(preview, operation_id=str(uuid4()))), (409, 'VERSION_CONFLICT'))
        mismo_id_otro_contenido = self.apply(preview, operation_id=operation_id, version=2)
        self.assertEqual(codigo(mismo_id_otro_contenido), (409, 'IDEMPOTENCY_CONFLICT'))

    def test_vista_previa_idempotente(self):
        operation_id = str(uuid4())
        primera = self.preview(60, True, operation_id=operation_id)
        repetida = self.preview(60, True, operation_id=operation_id)
        self.assertEqual((primera.status_code, repetida.status_code), (201, 201))
        self.assertEqual(primera.data, repetida.data)
        self.assertEqual(WeaningPreview.objects.count(), 1)
        self.assertEqual(codigo(self.preview(61, True, operation_id=operation_id)), (409, 'IDEMPOTENCY_CONFLICT'))
        # La referencia vigente también se puede confirmar para las existentes.
        self.assertEqual(self.preview(75, True).status_code, 201)

    def test_existentes_excluyen_destetadas_en_otro_rancho_y_partos_anulados(self):
        ajeno = usuario('Dueño ajeno QA')
        otro = rancho(ajeno, 'Rancho ajeno QA')
        previa = EstanciaAnimal.objects.create(animal=self.cria_a, ranch=otro, custodian=ajeno,
            entry_date=self.nacimiento, entry_reason='BIRTH', status='CLOSED', exit_date=self.nacimiento + timedelta(days=1))
        AnimalFact.objects.create(animal=self.cria_a, stay=previa, kind='WEANING', responsible=ajeno,
            effective_date=self.nacimiento + timedelta(days=1))
        anulada, = parto(self.owner, self.ranch, self.madre, self.hoy - timedelta(days=10), ('LIVE',))
        Parto.objects.filter(crias__animal=anulada).update(status='ANNULLED')
        ids = [c['animal_id'] for c in self.preview(60, True).data['crias']]
        self.assertEqual(ids, [str(self.cria_b.pk)])
        for animal in (self.cria_a, anulada):
            with self.assertRaises(StateConflict):
                self.confirmar([self.cria(animal, sin_peso_motivo='Sin báscula disponible ese día')])

    def test_concesion_y_ambito(self):
        trabajador = usuario('Trabajador QA destete')
        vincular(trabajador, self.ranch, WORKER_PERMISSIONS, 'WORKER')
        cliente = APIClient()
        authenticate_client(cliente, trabajador)
        self.assertEqual(cliente.get(f'{self.root}/weaning-settings/').status_code, 200)
        self.assertEqual(self.preview(60, True, client=cliente).status_code, 403)
        preview = self.preview(60, True).data
        self.assertEqual(self.apply(preview, client=cliente).status_code, 403)
        ajeno = usuario('Dueño ajeno QA')
        otro = rancho(ajeno, 'Rancho ajeno QA')
        cliente_ajeno = APIClient()
        authenticate_client(cliente_ajeno, ajeno)
        self.assertEqual(cliente_ajeno.get(f'{self.root}/weaning-settings/').status_code, 404)
        # Una vista previa de otro rancho responde igual que una inexistente.
        response = cliente_ajeno.post(f'/api/v1/ranches/{otro.pk}/weaning-settings/apply/', {
            'operation_id': str(uuid4()), 'preview_id': preview['id'], 'preview_version': 1}, format='json')
        self.assertEqual(response.status_code, 404)
        self.assertEqual(WeaningPreview.objects.get().status, 'PENDING')


class ConfirmacionDeDesteteTests(DesteteBase):
    def test_a16_parcial_y_luego_total(self):
        """A-16: solo la cría elegida deja de ser lactante; la madre termina al completar las activas."""
        result = self.confirmar([self.cria(self.cria_a, peso_kg=21.4)], dia=self.hoy - timedelta(days=3))
        self.assertEqual([c['animal_id'] for c in result['crias_destetadas']], [str(self.cria_a.pk)])
        self.assertEqual(result['madres'], [{'animal_id': str(self.madre.pk), 'lactancia': 'NURSING'}])
        self.assertEqual(result['crias_destetadas'][0]['diferencia_dias'], 2)
        self.assertEqual(self.estado(self.cria_a)['etapa']['etapa'], 'REARING')
        self.assertEqual(self.estado(self.cria_b)['etapa']['etapa'], 'SUCKLING')
        self.assertEqual(self.estado(self.madre)['lactancia'], 'NURSING')
        result = self.confirmar([self.cria(self.cria_b, sin_peso_motivo='Sin báscula disponible ese día')])
        self.assertEqual(result['madres'], [{'animal_id': str(self.madre.pk), 'lactancia': 'ENDED_BY_WEANING'}])
        self.assertEqual(self.estado(self.madre)['lactancia'], 'ENDED_BY_WEANING')

    def test_crias_que_ya_no_estan_no_impiden_finalizar(self):
        AnimalFact.objects.create(animal=self.cria_b, stay=self.cria_b.estancias.get(), kind='DEATH',
            responsible=self.owner, effective_date=self.hoy - timedelta(days=10))
        result = self.confirmar([self.cria(self.cria_a, sin_peso_motivo='Sin báscula disponible ese día')])
        self.assertEqual(result['madres'][0]['lactancia'], 'ENDED_BY_WEANING')
        with self.assertRaises(StateConflict):
            self.confirmar([self.cria(self.cria_b, sin_peso_motivo='Sin báscula disponible ese día')])

    def test_todas_muertas_dejan_revision_sin_destete(self):
        for cria in (self.cria_a, self.cria_b):
            AnimalFact.objects.create(animal=cria, stay=cria.estancias.get(), kind='DEATH',
                responsible=self.owner, effective_date=self.hoy - timedelta(days=10))
        self.assertEqual(self.estado(self.madre)['lactancia'], 'NO_ACTIVE_OFFSPRING_REVIEW')
        self.assertFalse(AnimalFact.objects.filter(kind='WEANING').exists())

    def test_fecha_efectiva_futura_anterior_al_nacimiento_o_tras_la_muerte(self):
        from rest_framework.exceptions import ValidationError
        with self.assertRaises(ValidationError):
            self.confirmar([self.cria(self.cria_a, peso_kg=20.0)], dia=self.hoy + timedelta(days=1))
        # La estancia empieza al nacer: antes del nacimiento la cría no está en el rancho.
        Animal.objects.filter(pk=self.cria_a.pk).update(birth_date=self.nacimiento + timedelta(days=2))
        with self.assertRaises(ValidationError):
            self.confirmar([self.cria(self.cria_a, peso_kg=20.0)], dia=self.nacimiento + timedelta(days=1))
        AnimalFact.objects.create(animal=self.cria_b, stay=self.cria_b.estancias.get(), kind='MISSING',
            responsible=self.owner, effective_date=self.hoy - timedelta(days=20))
        with self.assertRaises(StateConflict):
            self.confirmar([self.cria(self.cria_b, peso_kg=20.0)], dia=self.hoy - timedelta(days=10))
        self.assertFalse(AnimalFact.objects.filter(kind='WEANING').exists())
        self.assertFalse(Medicion.objects.exists())

    def test_no_desteta_dos_veces_ni_con_fecha_anterior(self):
        self.confirmar([self.cria(self.cria_a, peso_kg=20.0)])
        with self.assertRaises(StateConflict):
            self.confirmar([self.cria(self.cria_a, peso_kg=19.0)], dia=self.hoy - timedelta(days=5))
        self.assertEqual(AnimalFact.objects.filter(kind='WEANING').count(), 1)

    def test_lote_parcialmente_invalido_no_deja_estado_a_medias(self):
        comprada, _ = animal_en(self.owner, self.ranch, nacimiento=self.hoy - timedelta(days=60), motivo='PURCHASE')
        crias = [self.cria(self.cria_a, peso_kg=20.0), self.cria(comprada, peso_kg=20.0)]
        with self.assertRaises(StateConflict):
            self.confirmar(crias)
        self.assertFalse(AnimalFact.objects.filter(kind='WEANING').exists())
        self.assertFalse(WeaningDetail.objects.exists())
        self.assertFalse(Medicion.objects.exists())
        self.cria_a.refresh_from_db()
        self.assertEqual(self.cria_a.version, 1)

    def test_version_desactualizada_y_cria_de_otro_rancho(self):
        with self.assertRaises(VersionConflict):
            self.confirmar([{'animal_id': str(self.cria_a.pk), 'version': 5, 'peso_kg': 20.0}])
        ajeno = usuario('Dueño ajeno QA')
        otro = rancho(ajeno, 'Rancho ajeno QA')
        madre_ajena, _ = animal_en(ajeno, otro, nacimiento=self.hoy - timedelta(days=900))
        cria_ajena, = parto(ajeno, otro, madre_ajena, self.nacimiento, ('LIVE',))
        from rest_framework.exceptions import NotFound
        with self.assertRaises(NotFound):
            self.confirmar([{'animal_id': str(cria_ajena.pk), 'version': 1, 'peso_kg': 20.0}])

    def test_repetir_devuelve_el_mismo_acuse_sin_destetar_otra_vez(self):
        operation_id = str(uuid4())
        crias = [self.cria(self.cria_a, peso_kg=20.0)]
        primera = self.confirmar(crias, operation_id=operation_id)
        repetida = self.confirmar(crias, operation_id=operation_id)
        self.assertEqual(primera, repetida)
        self.assertEqual(AnimalFact.objects.filter(kind='WEANING').count(), 1)
        self.assertEqual(Medicion.objects.count(), 1)
        with self.assertRaises(IdempotencyConflict):
            self.confirmar([{**crias[0], 'peso_kg': 22.0}], operation_id=operation_id)

    def test_detalle_peso_destino_y_consulta(self):
        corral = Corral.objects.create(ranch=self.ranch, name='Corral QA destete')
        self.confirmar([self.cria(self.cria_a, peso_kg=21.4, corral_id=str(corral.pk)),
                        self.cria(self.cria_b, sin_peso_motivo='Sin báscula disponible ese día')],
                       dia=self.hoy - timedelta(days=1))
        detalle = WeaningDetail.objects.get(fact__animal=self.cria_a)
        self.assertEqual((detalle.measurement.value, detalle.destination_corral_id, detalle.reference_days),
                         (Decimal('21.40'), corral.pk, 75))
        self.assertIsNone(WeaningDetail.objects.get(fact__animal=self.cria_b).measurement)
        operaciones = Operacion.objects.count()
        response = self.client.get(f'{self.root}/weanings/?animal_id={self.cria_a.pk}')
        self.assertEqual(response.status_code, 200, response.data)
        fila, = response.data['data']
        self.assertEqual((fila['peso_kg'], fila['corral_id'], fila['detalle_registrado']), (21.4, str(corral.pk), True))
        self.assertEqual(fila['fecha_prevista'], (self.nacimiento + timedelta(days=75)).isoformat())
        self.assertEqual(Operacion.objects.count(), operaciones)
        rango = self.client.get(f'{self.root}/weanings/?fecha_desde={self.hoy.isoformat()}')
        self.assertEqual(rango.data['data'], [])
        invertido = self.client.get(f'{self.root}/weanings/?fecha_desde={self.hoy.isoformat()}&fecha_hasta={(self.hoy - timedelta(days=2)).isoformat()}')
        self.assertEqual(invertido.status_code, 400)
        self.assertEqual(self.client.get(f'{self.root}/weanings/?estado=x').status_code, 400)

    def test_consulta_oculta_peso_sin_lectura_de_mediciones_y_no_muestra_ajenos(self):
        self.confirmar([self.cria(self.cria_a, peso_kg=21.4)])
        lector = usuario('Lector QA destete')
        vincular(lector, self.ranch, ['ranch.read', 'animal.read'], 'WORKER')
        cliente = APIClient()
        authenticate_client(cliente, lector)
        fila, = cliente.get(f'{self.root}/weanings/').data['data']
        self.assertNotIn('peso_kg', fila)
        self.assertNotIn('sin_peso_motivo', fila)
        ajeno = usuario('Dueño ajeno QA')
        otro = rancho(ajeno, 'Rancho ajeno QA')
        cliente_ajeno = APIClient()
        authenticate_client(cliente_ajeno, ajeno)
        self.assertEqual(cliente_ajeno.get(f'{self.root}/weanings/').status_code, 404)
        vacio = cliente_ajeno.get(f'/api/v1/ranches/{otro.pk}/weanings/?animal_id={self.cria_a.pk}')
        self.assertEqual((vacio.status_code, vacio.data['data']), (200, []))

    def test_la_ruta_conserva_la_captura_existente(self):
        match = resolve(f'{self.root}/weanings/')
        self.assertIs(match.func.view_class, WeaningRecordsView)
        self.assertIs(WeaningRecordsView.post, WeaningsView.post)

    def test_post_de_la_ruta_sin_parametros_de_consulta(self):
        cuerpo = {'operation_id': str(uuid4()), 'fecha_efectiva': self.hoy.isoformat(),
                  'responsable_id': str(self.owner.public_id), 'crias': [self.cria(self.cria_a, peso_kg=19.75)]}
        self.assertEqual(self.client.post(f'{self.root}/weanings/?animal_id={self.cria_a.pk}', cuerpo,
                                          format='json').status_code, 400)
        self.assertEqual(self.client.post(f'{self.root}/weanings/', cuerpo, format='json').status_code, 201)
        fila, = self.client.get(f'{self.root}/weanings/').data['data']
        self.assertTrue(fila['detalle_registrado'])
        self.assertEqual(fila['peso_kg'], 19.75)
        self.assertNotIn('corral_id', fila)
        self.assertEqual(fila['fecha_prevista'], (self.nacimiento + timedelta(days=75)).isoformat())

    def test_reversion_si_falla_una_cria_dentro_del_registro(self):
        primera, segunda = sorted((self.cria_a, self.cria_b), key=lambda a: str(a.pk))
        from rest_framework.exceptions import NotFound
        with self.assertRaises(NotFound):
            self.confirmar([self.cria(primera, peso_kg=20.0),
                            self.cria(segunda, peso_kg=20.0, corral_id=str(uuid4()))])
        self.assertFalse(AnimalFact.objects.filter(kind='WEANING').exists())
        self.assertFalse(Medicion.objects.exists())
        self.assertFalse(WeaningDetail.objects.exists())
        primera.refresh_from_db()
        self.assertEqual(primera.version, 1)

    def test_salida_antes_de_la_fecha_y_sin_concesion_de_captura(self):
        EstanciaAnimal.objects.filter(animal=self.cria_a).update(exit_date=self.hoy - timedelta(days=10), status='CLOSED')
        from rest_framework.exceptions import NotFound, PermissionDenied
        with self.assertRaises(NotFound):
            self.confirmar([self.cria(self.cria_a, peso_kg=20.0)], dia=self.hoy - timedelta(days=5))
        lector = usuario('Lector QA destete')
        vincular(lector, self.ranch, ['ranch.read', 'animal.read'], 'WORKER')
        with self.assertRaises(PermissionDenied):
            self.confirmar([self.cria(self.cria_b, peso_kg=20.0)], actor=lector)
        self.assertFalse(AnimalFact.objects.filter(kind='WEANING').exists())

    def test_confirmacion_directa_es_todo_o_nada(self):
        """Sin `write_operation` alrededor (como la llamaría el despachador), tampoco deja registros a medias."""
        primera, segunda = sorted((self.cria_a, self.cria_b), key=lambda a: str(a.pk))
        parsed = WeaningInput(data={'operation_id': str(uuid4()), 'fecha_efectiva': self.hoy.isoformat(),
            'responsable_id': str(self.owner.public_id), 'crias': [
                self.cria(primera, peso_kg=20.0), self.cria(segunda, peso_kg=20.0, corral_id=str(uuid4()))]})
        self.assertTrue(parsed.is_valid(), parsed.errors)
        from rest_framework.exceptions import NotFound
        with self.assertRaises(NotFound):
            confirm_weaning(self.owner, self.ranch, parsed.validated_data)
        self.assertFalse(AnimalFact.objects.filter(kind='WEANING').exists())
        self.assertFalse(Medicion.objects.exists())
