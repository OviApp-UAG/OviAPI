"""API-033: cartilla individual y aplicaciones sanitarias por lote (RF-08, A-17 y A-18).

Pruebas con PostgreSQL por las rutas del producto: `ranches/{id}/animals/{id}/treatments/`,
`ranches/{id}/treatment-batches/` y `ranches/{id}/treatment-batches/{id}/`. Todos los datos
son sintéticos.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone as dt_timezone
from itertools import count
from threading import Barrier
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.db import IntegrityError, connection, connections, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.credentials import ProfessionalAccreditation
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalFact
from apps.animals.models import Animal, Corral, EstanciaAnimal, FolioEstancia
from apps.auditing.models import Auditoria
from apps.core.domain import ranch_today
from apps.health.models import (
    HealthApplication, HealthProduct, TreatmentBatch, TreatmentBatchMember, WithdrawalAlert,
)
from apps.health.serializers import TreatmentBatchInput
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import OWNER_PERMISSIONS
from apps.synchronization.models import Operacion

_phones = count(3300)
DAY = '2026-11-15'


def user(nombre):
    return get_user_model().objects.create_user(nombre=nombre, phone=f'+1202556{next(_phones):04d}', phone_verified=True)


def link(person, ranch, profile, permissions=None):
    if permissions is None:
        permissions = OWNER_PERMISSIONS if profile == 'OWNER' else sorted(
            p.value for p in PROFILE_CATALOG['1.0'][profile].max_permissions)
    return Vinculo.objects.create(user=person, ranch=ranch, scope_type='RANCH', profile=profile, status='ACTIVE',
        permissions=permissions, valid_from=timezone.now() - timedelta(days=30))


def ranch_with_owner(nombre='Rancho sintético API-033'):
    owner = user('Dueña sintética')
    ranch = Ranch.objects.create(name=nombre, country='MX', state='Jalisco', municipality='QA', locality='QA',
        descriptive_location='Predio sintético de pruebas', official_owner=owner)
    link(owner, ranch, 'OWNER')
    return owner, ranch


def animal_in(ranch, custodian, folio, entry=date(2026, 10, 1)):
    animal = Animal.objects.create(sex='FEMALE', breed_code='PELIBUEY', color_code='BLANCO',
        registered_at=timezone.now(), birth_date=date(2024, 1, 1), registry_status='PROVISIONAL')
    stay = EstanciaAnimal.objects.create(animal=animal, ranch=ranch, custodian=custodian, entry_date=entry, entry_reason='PURCHASE')
    FolioEstancia.objects.create(estancia=stay, ranch=ranch, folio=folio, folio_normalizado=folio,
        valid_from=datetime.combine(entry, datetime.min.time(), dt_timezone.utc))
    return animal, stay


def client_for(person):
    client = APIClient()
    authenticate_client(client, person)
    return client


class Escenario:
    """Rancho con dueña, trabajador, veterinaria acreditada, tres animales y un producto."""

    def preparar(self):
        self.owner, self.ranch = ranch_with_owner()
        self.worker = user('Trabajador sintético')
        self.worker_link = link(self.worker, self.ranch, 'WORKER')
        self.vet = user('Veterinaria sintética')
        link(self.vet, self.ranch, 'PRIVATE_VET')
        ProfessionalAccreditation.objects.create(user=self.vet, ranch=self.ranch, reference='Acreditación sintética QA',
            verified_by=self.owner, valid_from=timezone.now() - timedelta(days=30))
        (self.a, self.stay_a), (self.b, self.stay_b), (self.c, self.stay_c) = (
            animal_in(self.ranch, self.owner, folio) for folio in ('L-A', 'L-B', 'L-C'))
        self.product = HealthProduct.objects.create(created_by=self.vet, created_by_type='USER', updated_by=self.vet,
            name='Producto sintético QA', kind='VACCINE', unit='mL', details={'via': 'SC'})
        self.root = f'/api/v1/ranches/{self.ranch.pk}'
        self.batches = f'{self.root}/treatment-batches/'
        self.owner_client, self.worker_client, self.vet_client = (
            client_for(person) for person in (self.owner, self.worker, self.vet))

    def sanidad(self, **changes):
        data = {'operation_id': str(uuid4()), 'fecha_efectiva': DAY, 'responsable_id': str(self.vet.public_id),
                'producto_id': str(self.product.identity), 'producto_version': 1, 'cantidad': 2.5, 'unidad': 'mL',
                'via': 'SC', 'motivo': 'Vacunación sintética de ensayo'}
        data.update(changes)
        return {key: value for key, value in data.items() if value is not ...}

    def lote(self, **changes):
        data = self.sanidad(animal_ids=[str(self.a.pk), str(self.c.pk)],
            excluded_animal_ids=[{'animal_id': str(self.b.pk), 'motivo': 'Presenta fiebre; se aplica otro día'}])
        data.update(changes)
        return {key: value for key, value in data.items() if value is not ...}

    def treatments(self, animal):
        return f'{self.root}/animals/{animal.pk}/treatments/'

    def nothing_saved(self):
        self.assertEqual((TreatmentBatch.objects.count(), TreatmentBatchMember.objects.count(),
                          HealthApplication.objects.count(), Operacion.objects.count()), (0, 0, 0, 0))

    def error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.content)
        body = response.json()
        self.assertEqual(body['error']['code'], code)
        return {detail['field'] for detail in body['error']['details']}


class EntradaDelLoteTests(SimpleTestCase):
    """Forma de la entrada: DOC-002 §1.6.2.D y §1.6.2.E."""

    def base(self):
        return {'operation_id': str(uuid4()), 'fecha_efectiva': DAY, 'responsable_id': str(uuid4()),
                'producto_id': str(uuid4()), 'producto_version': 1, 'cantidad': 2.5, 'unidad': 'mL', 'via': 'SC',
                'motivo': 'Vacunación sintética de ensayo', 'animal_ids': [str(uuid4()), str(uuid4())]}

    def test_proxima_fecha_puede_faltar_o_ser_nula(self):
        for extra in ({}, {'proxima_fecha': None}, {'proxima_fecha': '2027-11-15'}, {'excluded_animal_ids': []}):
            with self.subTest(extra=extra):
                parsed = TreatmentBatchInput(data={**self.base(), **extra})
                self.assertTrue(parsed.is_valid(), parsed.errors)

    def test_datos_obligatorios(self):
        for field in ('fecha_efectiva', 'responsable_id', 'producto_id', 'producto_version', 'cantidad', 'unidad',
                      'via', 'motivo', 'animal_ids', 'operation_id'):
            with self.subTest(field=field):
                data = self.base()
                del data[field]
                parsed = TreatmentBatchInput(data=data)
                self.assertFalse(parsed.is_valid())
                self.assertEqual(set(parsed.errors), {field})

    def test_dosis_numerica_positiva_y_unidad_del_catalogo(self):
        for change in ({'cantidad': 0}, {'cantidad': '2.5'}, {'cantidad': True}, {'cantidad': 1.2345},
                       {'unidad': 'ml'}, {'unidad': ''}, {'producto_version': 0}, {'motivo': 'corto'}):
            with self.subTest(change=change):
                self.assertFalse(TreatmentBatchInput(data={**self.base(), **change}).is_valid())

    def test_listas_sin_repetidos_ni_animal_aplicado_y_excluido(self):
        data = self.base()
        first = data['animal_ids'][0]
        reason = 'Excluido por indicación sintética'
        for change in (
            {'animal_ids': []}, {'animal_ids': [first, first]}, {'animal_ids': [str(UUID(int=0))]},
            {'animal_ids': 'todos'}, {'animal_ids': [1]},
            {'excluded_animal_ids': [{'animal_id': first, 'motivo': reason}]},
            {'excluded_animal_ids': [{'animal_id': str(uuid4())}]},
            {'excluded_animal_ids': [{'animal_id': str(uuid4()), 'motivo': 'corto'}]},
            {'excluded_animal_ids': [str(uuid4())]},
            {'excluded_animal_ids': [{'animal_id': str(uuid4()), 'motivo': reason, 'aplicado': True}]},
        ):
            with self.subTest(change=change):
                self.assertFalse(TreatmentBatchInput(data={**data, **change}).is_valid())
        other = str(uuid4())
        repeated = [{'animal_id': other, 'motivo': reason}, {'animal_id': other, 'motivo': reason}]
        self.assertFalse(TreatmentBatchInput(data={**data, 'excluded_animal_ids': repeated}).is_valid())

    def test_rechaza_campos_de_solo_lectura_o_desconocidos(self):
        for extra in ({'actor_id': str(uuid4())}, {'resultados': []}, {'validacion_profesional': True},
                      {'corral_id': str(uuid4())}, {'ranch_id': str(uuid4())}):
            with self.subTest(extra=extra):
                self.assertFalse(TreatmentBatchInput(data={**self.base(), **extra}).is_valid())

    def test_maximo_de_miembros_por_operacion(self):
        data = self.base()
        data['animal_ids'] = [str(uuid4()) for _ in range(TreatmentBatchInput.MAX_MEMBERS)]
        self.assertTrue(TreatmentBatchInput(data=data).is_valid())
        extra = {'excluded_animal_ids': [{'animal_id': str(uuid4()), 'motivo': 'Excluido por indicación sintética'}]}
        self.assertFalse(TreatmentBatchInput(data={**data, **extra}).is_valid())
        data['animal_ids'].append(str(uuid4()))
        self.assertFalse(TreatmentBatchInput(data=data).is_valid())


class LoteSanitarioTests(Escenario, TestCase):
    def setUp(self):
        self.preparar()

    def post(self, data, client=None, expected=201):
        response = (client or self.worker_client).post(self.batches, data, format='json')
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    # --- A-17 ---------------------------------------------------------------------------------

    def test_a17_lote_excluye_b_y_las_cartillas_muestran_solo_incluidos(self):
        body = self.post(self.lote())
        data = body['data']
        self.assertEqual(data['tipo'], 'TREATMENT_BATCH')
        self.assertEqual(data['animal_ids'], sorted([str(self.a.pk), str(self.c.pk)]))
        self.assertEqual(data['excluded_animal_ids'], [{'animal_id': str(self.b.pk), 'motivo': 'Presenta fiebre; se aplica otro día'}])
        self.assertEqual((data['total_incluidos'], data['total_excluidos']), (2, 1))
        self.assertIsNone(data['proxima_fecha'])
        self.assertEqual((data['cantidad'], data['unidad'], data['via']), (2.5, 'mL', 'SC'))
        results = {item['animal_id']: item for item in data['resultados']}
        self.assertEqual(set(results), {str(self.a.pk), str(self.b.pk), str(self.c.pk)})
        self.assertEqual(results[str(self.b.pk)], {'animal_id': str(self.b.pk), 'inclusion_status': 'EXCLUDED',
            'resultado': 'NOT_APPLIED', 'tratamiento_id': None, 'motivo': 'Presenta fiebre; se aplica otro día'})
        for animal in (self.a, self.c):
            result = results[str(animal.pk)]
            self.assertEqual((result['inclusion_status'], result['resultado'], result['motivo']), ('INCLUDED', 'APPLIED', None))
            card = self.owner_client.get(self.treatments(animal)).json()['data']
            self.assertEqual(len(card), 1)
            self.assertEqual(card[0]['id'], result['tratamiento_id'])
            self.assertEqual((card[0]['cantidad'], card[0]['unidad'], card[0]['via']), (2.5, 'mL', 'SC'))
            self.assertEqual(card[0]['responsable_id'], str(self.vet.public_id))
            self.assertEqual(card[0]['actor_id'], str(self.worker.public_id))
            self.assertEqual(card[0]['lote_id'], data['id'])
            self.assertEqual(card[0]['animal_id'], str(animal.pk))
            self.assertIsNone(card[0]['proxima_fecha'])
        # B no recibe evento: ni en su cartilla ni en la tabla.
        self.assertEqual(self.owner_client.get(self.treatments(self.b)).json()['data'], [])
        self.assertFalse(HealthApplication.objects.filter(animal=self.b).exists())
        member = TreatmentBatchMember.objects.get(animal=self.b)
        self.assertEqual((member.inclusion_status, member.application_id, member.stay_id), ('EXCLUDED', None, self.stay_b.pk))
        receipt = body['meta']['receipt']
        self.assertEqual((receipt['status'], receipt['resource_id'], receipt['resource_version']), ('CONFIRMED', data['id'], 1))
        self.assertEqual(receipt['operation_id'], str(Operacion.objects.get().operation_id))

    def test_proxima_fecha_nula_o_futura_se_conserva(self):
        self.assertIsNone(self.post(self.lote(proxima_fecha=None))['data']['proxima_fecha'])
        later = self.post(self.lote(proxima_fecha='2027-11-15', animal_ids=[str(self.a.pk)], excluded_animal_ids=...))
        self.assertEqual(later['data']['proxima_fecha'], '2027-11-15')
        self.assertEqual(HealthApplication.objects.filter(animal=self.a, next_date=date(2027, 11, 15)).count(), 1)
        fields = self.error(self.worker_client.post(self.batches, self.lote(proxima_fecha='2026-11-14'), format='json'), 400, 'VALIDATION_ERROR')
        self.assertEqual(fields, {'proxima_fecha'})

    def test_lote_sin_exclusiones(self):
        data = self.post(self.lote(animal_ids=[str(self.a.pk), str(self.b.pk), str(self.c.pk)], excluded_animal_ids=...))['data']
        self.assertEqual((data['total_incluidos'], data['excluded_animal_ids']), (3, []))
        self.assertEqual(HealthApplication.objects.count(), 3)

    # --- Responsables: transcriptor y aplicador ------------------------------------------------

    def test_transcriptor_y_aplicador_quedan_identificados_en_lote_cartilla_y_auditoria(self):
        data = self.post(self.lote())['data']
        self.assertEqual((data['actor_id'], data['responsable_id']), (str(self.worker.public_id), str(self.vet.public_id)))
        batch = TreatmentBatch.objects.get()
        self.assertEqual((batch.created_by, batch.created_by_type, batch.responsible), (self.worker, 'USER', self.vet))
        for row in HealthApplication.objects.all():
            self.assertEqual((row.created_by, row.responsible, row.withdrawal_verified_by), (self.worker, self.vet, None))
        event = Auditoria.objects.get(resource_type='TreatmentBatch', resource_id=batch.pk)
        self.assertEqual((event.action, event.actor, event.responsable, event.after_version), ('CREATE', self.worker, self.vet, 1))
        self.assertEqual((event.effective_date, event.scope), (date(2026, 11, 15), f'ranch:{self.ranch.pk}'))
        self.assertEqual(event.reason, 'Vacunación sintética de ensayo')
        self.assertEqual(event.operation, Operacion.objects.get())
        changed = {change['field']: change['after'] for change in event.changes}
        self.assertEqual(changed['animal_ids'], sorted([str(self.a.pk), str(self.c.pk)]))
        self.assertEqual(changed['excluded_animal_ids'], [{'animal_id': str(self.b.pk), 'motivo': 'Presenta fiebre; se aplica otro día'}])
        self.assertEqual((changed['total_incluidos'], changed['total_excluidos']), (2, 1))

    def test_quien_aplica_y_transcribe_es_la_misma_persona(self):
        self.post(self.lote(responsable_id=str(self.vet.public_id)), client=self.vet_client)
        event = Auditoria.objects.get(resource_type='TreatmentBatch')
        self.assertEqual((event.actor, event.responsable), (self.vet, None))
        row = HealthApplication.objects.first()
        self.assertEqual((row.created_by, row.responsible), (self.vet, self.vet))

    def test_responsable_debe_estar_identificado_en_el_rancho(self):
        stranger = user('Persona sin vínculo')
        for value in (str(stranger.public_id), str(uuid4())):
            with self.subTest(value=value):
                fields = self.error(self.worker_client.post(self.batches, self.lote(responsable_id=value), format='json'), 400, 'VALIDATION_ERROR')
                self.assertEqual(fields, {'responsable_id'})
        self.nothing_saved()

    def test_cartilla_individual_distingue_responsables_y_devuelve_dosis_numerica(self):
        response = self.worker_client.post(self.treatments(self.a), self.sanidad(), format='json')
        self.assertEqual(response.status_code, 201, response.content)
        created = response.json()['data']
        self.assertEqual((created['actor_id'], created['responsable_id'], created['lote_id']),
                         (str(self.worker.public_id), str(self.vet.public_id), None))
        receipt = response.json()['meta']['receipt']
        self.assertEqual((receipt['status'], receipt['resource_id'], receipt['resource_version']), ('CONFIRMED', created['id'], 1))
        card = self.owner_client.get(self.treatments(self.a)).json()['data']
        self.assertEqual(len(card), 1)
        self.assertEqual((card[0]['cantidad'], card[0]['unidad'], card[0]['tipo']), (2.5, 'mL', 'TREATMENT'))
        self.assertEqual((card[0]['actor_id'], card[0]['responsable_id']), (created['actor_id'], created['responsable_id']))
        self.assertEqual((card[0]['created_at'], card[0]['updated_at']), (created['created_at'], created['updated_at']))
        self.assertTrue(card[0]['created_at'].endswith('Z'))
        event = Auditoria.objects.get(resource_type='HealthApplication')
        self.assertEqual((event.actor, event.responsable, event.effective_date), (self.worker, self.vet, date(2026, 11, 15)))

    def test_cartilla_individual_exige_cada_dato_obligatorio(self):
        for field in ('fecha_efectiva', 'responsable_id', 'producto_id', 'producto_version', 'cantidad', 'unidad', 'via', 'motivo'):
            with self.subTest(field=field):
                response = self.worker_client.post(self.treatments(self.a), self.sanidad(**{field: ...}), format='json')
                self.assertEqual(self.error(response, 400, 'VALIDATION_ERROR'), {field})
        self.nothing_saved()

    # --- A-18: validación profesional ----------------------------------------------------------

    def test_a18_trabajador_aisla_y_reintegra_pero_no_valida(self):
        fact = {'fecha_efectiva': DAY, 'responsable_id': str(self.worker.public_id), 'motivo': 'Aislamiento sintético de ensayo'}
        for route in ('isolations', 'reintegrations'):
            url = f'{self.root}/animals/{self.a.pk}/{route}/'
            response = self.worker_client.post(url, {'operation_id': str(uuid4()), **fact}, format='json')
            self.assertEqual(response.status_code, 201, response.content)
            with_photo = self.worker_client.post(url, {'operation_id': str(uuid4()), **fact, 'evidence_ids': [str(uuid4())]}, format='json')
            self.assertEqual(self.error(with_photo, 400, 'VALIDATION_ERROR'), {'evidence_ids'})
        self.assertEqual(sorted(AnimalFact.objects.values_list('kind', flat=True)), ['ISOLATION', 'REINTEGRATION'])
        # El mismo trabajador intenta registrar el retiro de una prescripción, en lote e individual.
        for extra in ({'retiro_carne_dias': 30}, {'retiro_leche_dias': 7}, {'retiro_carne_dias': 0}):
            with self.subTest(extra=extra):
                self.error(self.worker_client.post(self.batches, self.lote(**extra), format='json'), 403, 'PERMISSION_DENIED')
                self.error(self.worker_client.post(self.treatments(self.a), self.sanidad(**extra), format='json'), 403, 'PERMISSION_DENIED')
        self.assertEqual((TreatmentBatch.objects.count(), HealthApplication.objects.count()), (0, 0))
        self.assertFalse(Operacion.objects.filter(kind__in=('TREATMENT_BATCH_CREATE', 'TREATMENT_CREATE')).exists())

    def test_correccion_administrativa_devuelve_acuse_y_audita_al_nuevo_responsable(self):
        self.post(self.lote())
        treatment = HealthApplication.objects.get(animal=self.a)
        url = f'{self.treatments(self.a)}{treatment.pk}/corrections/'
        correction = {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Aplicó otra persona; se corrige',
                      'responsable_id': str(self.worker.public_id)}
        response = self.owner_client.post(url, correction, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual((body['data']['responsable_id'], body['data']['actor_id'], body['data']['version']),
                         (str(self.worker.public_id), str(self.worker.public_id), 2))
        self.assertEqual((body['meta']['receipt']['status'], body['meta']['receipt']['resource_id'],
                          body['meta']['receipt']['resource_version']), ('CONFIRMED', str(treatment.pk), 2))
        event = Auditoria.objects.get(resource_type='HealthApplication', action='CORRECT')
        self.assertEqual((event.actor, event.responsable, event.before_version, event.after_version, event.effective_date),
                         (self.owner, self.worker, 1, 2, date(2026, 11, 15)))
        self.assertEqual([change['field'] for change in event.changes], ['responsable_id', 'version'])
        again = self.owner_client.post(url, correction, format='json')
        self.assertEqual((again.status_code, again.json()['data'], again.json()['meta']['receipt']),
                         (200, body['data'], body['meta']['receipt']))

    def test_trabajador_no_corrige_la_cartilla_clinica(self):
        data = self.post(self.lote())['data']
        treatment = HealthApplication.objects.get(animal=self.a)
        url = f'{self.treatments(self.a)}{treatment.pk}/corrections/'
        correction = {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Corrección sintética de dosis', 'cantidad': 3}
        self.error(self.worker_client.post(url, correction, format='json'), 403, 'PERMISSION_DENIED')
        treatment.refresh_from_db()
        self.assertEqual((treatment.version, float(treatment.amount)), (1, 2.5))
        self.assertEqual(self.owner_client.get(f'{self.batches}{data["id"]}/').json()['data']['cantidad'], 2.5)

    def test_dueno_no_registra_retiro_porque_su_perfil_no_valida_clinicamente(self):
        self.error(self.owner_client.post(self.batches, self.lote(retiro_carne_dias=30), format='json'), 403, 'PERMISSION_DENIED')
        self.error(self.owner_client.post(self.treatments(self.a), self.sanidad(retiro_carne_dias=30), format='json'), 403, 'PERMISSION_DENIED')
        self.nothing_saved()

    def test_retiro_nulo_es_desconocido_y_no_queda_verificado(self):
        # Capturista: null equivale a ausente; no valida nada y no se le rechaza.
        data = self.post(self.lote(retiro_carne_dias=None, retiro_leche_dias=None))['data']
        self.assertEqual((data['retiro_carne_dias'], data['retiro_leche_dias']), (None, None))
        response = self.worker_client.post(self.treatments(self.b), self.sanidad(retiro_carne_dias=None), format='json')
        self.assertEqual(response.status_code, 201, response.content)
        # Veterinaria: tampoco firma un retiro que no declaró.
        self.post(self.lote(retiro_carne_dias=None, retiro_leche_dias=None), client=self.vet_client)
        self.assertEqual(HealthApplication.objects.count(), 5)
        self.assertFalse(HealthApplication.objects.exclude(withdrawal_verified_by=None).exists())
        self.assertFalse(TreatmentBatch.objects.exclude(withdrawal_verified_by=None).exists())
        status = self.owner_client.get(self.treatments(self.a)).json()['meta']['retiro']
        self.assertEqual((status['CARNE']['estado'], status['LECHE']['estado']), ('NOT_VERIFIED', 'NOT_VERIFIED'))
        # Con un destino declarado y el otro desconocido, firma el declarado.
        partial = self.post(self.lote(fecha_efectiva='2026-11-16', retiro_carne_dias=30, retiro_leche_dias=None), client=self.vet_client)['data']
        self.assertEqual((partial['retiro_carne_dias'], partial['retiro_leche_dias']), (30, None))
        self.assertEqual(TreatmentBatch.objects.get(pk=partial['id']).withdrawal_verified_by, self.vet)

    def test_correccion_con_retiro_nulo_no_deja_verificador(self):
        self.post(self.lote())
        treatment = HealthApplication.objects.get(animal=self.a)
        url = f'{self.treatments(self.a)}{treatment.pk}/corrections/'

        def correct(client, version, **fields):
            data = {'operation_id': str(uuid4()), 'base_version': version, 'motivo': 'Corrección sintética de retiro', **fields}
            return client.post(url, data, format='json')

        # Tocar el retiro, aunque sea para dejarlo desconocido, sigue reservado al profesional.
        self.error(correct(self.worker_client, 1, retiro_carne_dias=None), 403, 'PERMISSION_DENIED')
        self.assertEqual(correct(self.vet_client, 1, retiro_carne_dias=None, cantidad=3).status_code, 200)
        treatment.refresh_from_db()
        self.assertEqual((treatment.version, treatment.withdrawal_meat_days, treatment.withdrawal_verified_by), (2, None, None))
        self.assertEqual(correct(self.vet_client, 2, retiro_carne_dias=30).status_code, 200)
        treatment.refresh_from_db()
        self.assertEqual((treatment.withdrawal_meat_days, treatment.withdrawal_verified_by), (30, self.vet))
        self.assertEqual(correct(self.vet_client, 3, retiro_carne_dias=None).status_code, 200)
        treatment.refresh_from_db()
        self.assertEqual((treatment.version, treatment.withdrawal_meat_days, treatment.withdrawal_verified_by), (4, None, None))

    def test_veterinaria_acreditada_registra_retiro_en_lote(self):
        data = self.post(self.lote(retiro_carne_dias=30, retiro_leche_dias=0), client=self.vet_client)['data']
        self.assertEqual((data['retiro_carne_dias'], data['retiro_leche_dias']), (30, 0))
        rows = list(HealthApplication.objects.all())
        self.assertEqual(len(rows), 2)
        for row in rows:
            self.assertEqual((row.withdrawal_meat_days, row.withdrawal_milk_days, row.withdrawal_verified_by), (30, 0, self.vet))
        self.assertEqual(TreatmentBatch.objects.get().withdrawal_verified_by, self.vet)
        # El retiro alcanza solo a los incluidos.
        alerts = self.owner_client.get(f'{self.root}/alerts/?fecha_corte={DAY}').json()['data']
        self.assertEqual({alert['animal_id'] for alert in alerts}, {str(self.a.pk), str(self.c.pk)})

    def test_veterinaria_sin_acreditacion_vigente_no_valida(self):
        ProfessionalAccreditation.objects.update(active=False)
        response = self.vet_client.post(self.batches, self.lote(retiro_carne_dias=30), format='json')
        self.assertEqual(response.status_code, 403, response.content)
        self.nothing_saved()

    # --- Miembros exactos y ámbito ------------------------------------------------------------

    def test_referencia_ajena_rechaza_todo_el_lote_antes_de_aplicar(self):
        other_owner, other_ranch = ranch_with_owner('Rancho ajeno sintético')
        foreign, _ = animal_in(other_ranch, other_owner, 'X-1')
        late, _ = animal_in(self.ranch, self.owner, 'L-D', entry=date(2026, 11, 20))
        for label, identity in (('ajeno', foreign.pk), ('inexistente', uuid4()), ('ingresó después', late.pk)):
            with self.subTest(caso=label):
                included = self.lote(animal_ids=[str(self.a.pk), str(identity), str(self.c.pk)])
                self.assertEqual(self.error(self.worker_client.post(self.batches, included, format='json'), 400, 'VALIDATION_ERROR'),
                                 {'animal_ids[1]'})
                excluded = self.lote(excluded_animal_ids=[
                    {'animal_id': str(self.b.pk), 'motivo': 'Presenta fiebre; se aplica otro día'},
                    {'animal_id': str(identity), 'motivo': 'Referencia que no es del rancho'}])
                self.assertEqual(self.error(self.worker_client.post(self.batches, excluded, format='json'), 400, 'VALIDATION_ERROR'),
                                 {'excluded_animal_ids[1].animal_id'})
        self.nothing_saved()
        self.assertFalse(Auditoria.objects.filter(resource_type__in=('TreatmentBatch', 'HealthApplication')).exists())

    def test_estancia_cerrada_antes_de_la_fecha_no_es_miembro(self):
        self.stay_c.status, self.stay_c.exit_date = 'CLOSED', date(2026, 11, 10)
        self.stay_c.save()
        fields = self.error(self.worker_client.post(self.batches, self.lote(), format='json'), 400, 'VALIDATION_ERROR')
        self.assertEqual(fields, {'animal_ids[1]'})
        self.nothing_saved()
        # En una fecha en que sí estaba, el hecho real se puede registrar.
        self.post(self.lote(fecha_efectiva='2026-11-05'))
        self.assertEqual(HealthApplication.objects.filter(animal=self.c, stay=self.stay_c).count(), 1)

    def test_muerte_anterior_rechaza_el_lote_y_el_animal_puede_excluirse(self):
        AnimalFact.objects.create(animal=self.a, stay=self.stay_a, kind='DEATH', effective_date=date(2026, 11, 10),
            responsible=self.owner, reason='Muerte sintética de ensayo', created_by=self.owner, created_by_type='USER')
        self.error(self.worker_client.post(self.batches, self.lote(), format='json'), 409, 'STATE_CONFLICT')
        self.nothing_saved()
        data = self.post(self.lote(animal_ids=[str(self.c.pk)], excluded_animal_ids=[
            {'animal_id': str(self.a.pk), 'motivo': 'Murió antes de la aplicación'},
            {'animal_id': str(self.b.pk), 'motivo': 'Presenta fiebre; se aplica otro día'}]))['data']
        self.assertEqual((data['animal_ids'], data['total_excluidos']), ([str(self.c.pk)], 2))
        self.assertFalse(HealthApplication.objects.filter(animal=self.a).exists())

    def test_fecha_futura_y_producto_incompatible_no_guardan_nada(self):
        tomorrow = (ranch_today(self.ranch) + timedelta(days=1)).isoformat()
        inactive = HealthProduct.objects.create(name='Producto inactivo QA', kind='VACCINE', unit='mL', active=False, details={})
        cases = (({'fecha_efectiva': tomorrow}, 'fecha_efectiva'), ({'unidad': 'mg'}, 'unidad'), ({'via': 'IM'}, 'via'),
                 ({'producto_version': 2}, 'producto_id'), ({'producto_id': str(uuid4())}, 'producto_id'),
                 ({'producto_id': str(inactive.identity)}, 'producto_id'))
        for change, field in cases:
            with self.subTest(change=change):
                fields = self.error(self.worker_client.post(self.batches, self.lote(**change), format='json'), 400, 'VALIDATION_ERROR')
                self.assertEqual(fields, {field})
        self.nothing_saved()

    def test_aplicacion_usa_la_version_exacta_del_producto(self):
        HealthProduct.objects.create(identity=self.product.identity, revision=2, name='Producto sintético QA',
            kind='VACCINE', unit='mL', details={'via': 'SC', 'concentracion': '10 mg/mL'})
        first = self.post(self.lote(producto_version=1))['data']
        second = self.post(self.lote(producto_version=2))['data']
        self.assertEqual((first['producto_version'], second['producto_version']), (1, 2))
        self.assertEqual(sorted(HealthApplication.objects.filter(animal=self.a).values_list('product__revision', flat=True)), [1, 2])

    def test_el_lote_guardado_no_cambia_al_mover_sacar_o_corregir_animales(self):
        before = self.post(self.lote())['data']
        url = f'{self.batches}{before["id"]}/'
        corral = Corral.objects.create(ranch=self.ranch, name='Corral sintético 2')
        EstanciaAnimal.objects.filter(pk=self.stay_a.pk).update(corral=corral)
        EstanciaAnimal.objects.filter(pk=self.stay_b.pk).update(status='CLOSED', exit_date=date(2026, 11, 20))
        treatment = HealthApplication.objects.get(animal=self.c)
        correction = {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Corrección sintética de dosis', 'cantidad': 3}
        response = self.vet_client.post(f'{self.treatments(self.c)}{treatment.pk}/corrections/', correction, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        # Otro lote posterior ya incluye a B: la exclusión del primero sigue siendo una exclusión.
        later = self.post(self.lote(fecha_efectiva='2026-11-18', animal_ids=[str(self.b.pk)], excluded_animal_ids=...))['data']
        after = self.owner_client.get(url).json()['data']
        self.assertEqual(after, before)
        self.assertNotEqual(later['id'], before['id'])
        card = self.owner_client.get(self.treatments(self.c)).json()['data']
        self.assertEqual((card[0]['cantidad'], card[0]['version'], card[0]['lote_id']), (3.0, 2, before['id']))

    # --- Acuse e idempotencia (ADR-005) -------------------------------------------------------

    def test_reintento_devuelve_el_mismo_lote_y_acuse_sin_aplicar_dos_veces(self):
        data = self.lote()
        first = self.worker_client.post(self.batches, data, format='json')
        second = self.worker_client.post(self.batches, data, format='json')
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertEqual(first.json()['data'], second.json()['data'])
        self.assertEqual(first.json()['meta']['receipt'], second.json()['meta']['receipt'])
        self.assertNotEqual(first.json()['meta']['request_id'], second.json()['meta']['request_id'])
        self.assertEqual((TreatmentBatch.objects.count(), TreatmentBatchMember.objects.count(),
                          HealthApplication.objects.count(), Operacion.objects.count()), (1, 3, 2, 1))
        self.assertEqual(Auditoria.objects.filter(resource_type='TreatmentBatch').count(), 1)

    def test_reintento_individual_devuelve_la_misma_aplicacion_y_acuse(self):
        data = self.sanidad()
        first = self.worker_client.post(self.treatments(self.a), data, format='json')
        second = self.worker_client.post(self.treatments(self.a), data, format='json')
        self.assertEqual((first.status_code, second.status_code), (201, 201))
        self.assertEqual(first.json()['data'], second.json()['data'])
        self.assertEqual(first.json()['meta']['receipt'], second.json()['meta']['receipt'])
        self.assertEqual(first.json()['meta']['receipt']['operation_id'], data['operation_id'])
        self.assertEqual((HealthApplication.objects.count(), Operacion.objects.count()), (1, 1))
        self.error(self.worker_client.post(self.treatments(self.a), {**data, 'cantidad': 3}, format='json'), 409, 'IDEMPOTENCY_CONFLICT')

    def test_misma_operacion_con_otro_contenido_es_conflicto(self):
        data = self.lote()
        self.post(data)
        for change in ({'cantidad': 3}, {'animal_ids': [str(self.a.pk)]},
                       {'excluded_animal_ids': [{'animal_id': str(self.b.pk), 'motivo': 'Otro motivo de exclusión'}]},
                       {'animal_ids': [str(self.a.pk), str(self.b.pk), str(self.c.pk)], 'excluded_animal_ids': ...}):
            with self.subTest(change=change):
                changed = {key: value for key, value in {**data, **change}.items() if value is not ...}
                self.error(self.worker_client.post(self.batches, changed, format='json'), 409, 'IDEMPOTENCY_CONFLICT')
        self.assertEqual((TreatmentBatch.objects.count(), HealthApplication.objects.count()), (1, 2))
        self.assertEqual(sorted(HealthApplication.objects.values_list('amount', flat=True)), [2.5, 2.5])

    def test_la_misma_operacion_por_la_ruta_individual_no_abre_un_segundo_hecho(self):
        data = self.lote()
        self.post(data)
        individual = self.sanidad(operation_id=data['operation_id'])
        self.error(self.worker_client.post(self.treatments(self.b), individual, format='json'), 409, 'IDEMPOTENCY_CONFLICT')
        self.assertFalse(HealthApplication.objects.filter(animal=self.b).exists())

    def test_operacion_de_otra_cuenta_es_independiente(self):
        data = self.lote()
        first = self.post(data)['data']
        second = self.post(data, client=self.vet_client)['data']
        self.assertNotEqual(first['id'], second['id'])
        self.assertEqual((TreatmentBatch.objects.count(), HealthApplication.objects.count()), (2, 4))

    def test_un_rechazo_no_consume_la_operacion(self):
        data = self.lote(animal_ids=[str(self.a.pk), str(uuid4())])
        self.error(self.worker_client.post(self.batches, data, format='json'), 400, 'VALIDATION_ERROR')
        self.nothing_saved()

    def test_permiso_retirado_no_repite_el_acuse(self):
        data = self.lote()
        self.post(data)
        self.worker_link.permissions = ['animal.read']
        self.worker_link.access_revision += 1
        self.worker_link.save()
        self.error(self.worker_client.post(self.batches, data, format='json'), 403, 'PERMISSION_DENIED')
        Vinculo.objects.filter(pk=self.worker_link.pk).update(status='REVOKED', valid_until=timezone.now())
        self.assertIn(self.worker_client.post(self.batches, data, format='json').status_code, (403, 404))
        self.assertEqual(TreatmentBatch.objects.count(), 1)

    # --- Permisos y lectura -------------------------------------------------------------------

    def test_sin_captura_sanitaria_no_se_registra_lote(self):
        reader = user('Lector sintético')
        link(reader, self.ranch, 'WORKER', permissions=['ranch.read', 'animal.read', 'health.read'])
        self.error(client_for(reader).post(self.batches, self.lote(), format='json'), 403, 'PERMISSION_DENIED')
        self.assertEqual(APIClient().post(self.batches, self.lote(), format='json').status_code, 401)
        outsider, _ = ranch_with_owner('Rancho ajeno sintético')
        self.assertEqual(client_for(outsider).post(self.batches, self.lote(), format='json').status_code, 404)
        self.nothing_saved()

    def test_capturista_sin_consulta_recibe_su_acuse_pero_no_lee_el_lote(self):
        capturer = user('Capturista sin consulta')
        link(capturer, self.ranch, 'WORKER', permissions=['ranch.read', 'animal.read', 'health.capture'])
        client = client_for(capturer)
        data = self.lote()
        for _ in range(2):
            body = self.post(data, client=client)
            self.assertEqual(body['meta']['receipt']['status'], 'CONFIRMED')
            # Sin consulta sanitaria recibe la identidad y el acuse, no el detalle del lote.
            self.assertEqual(body['data'], {'id': body['meta']['receipt']['resource_id'], 'version': 1})
        self.assertEqual((TreatmentBatch.objects.count(), HealthApplication.objects.count()), (1, 2))
        self.error(client.get(f'{self.batches}{body["data"]["id"]}/'), 403, 'PERMISSION_DENIED')

    def test_quien_pierde_la_consulta_deja_de_recibir_el_detalle_al_reintentar(self):
        data = self.lote()
        self.assertIn('animal_ids', self.post(data)['data'])
        self.worker_link.permissions = ['ranch.read', 'animal.read', 'health.capture']
        self.worker_link.access_revision += 1
        self.worker_link.save()
        again = self.post(data)
        self.assertEqual(set(again['data']), {'id', 'version'})
        self.assertEqual(again['meta']['receipt']['status'], 'CONFIRMED')

    def test_consulta_del_lote_respeta_permiso_y_ambito(self):
        batch_id = self.post(self.lote())['data']['id']
        url = f'{self.batches}{batch_id}/'
        for client in (self.owner_client, self.worker_client, self.vet_client):
            self.assertEqual(client.get(url).status_code, 200)
        no_health = user('Sin sanidad sintético')
        link(no_health, self.ranch, 'WORKER', permissions=['ranch.read', 'animal.read'])
        self.error(client_for(no_health).get(url), 403, 'PERMISSION_DENIED')
        outsider, other_ranch = ranch_with_owner('Rancho ajeno sintético')
        outsider_client = client_for(outsider)
        self.assertEqual(outsider_client.get(url).status_code, 404)
        # El lote no se alcanza cambiando el rancho de la ruta, ni con un identificador inventado.
        self.assertEqual(outsider_client.get(f'/api/v1/ranches/{other_ranch.pk}/treatment-batches/{batch_id}/').status_code, 404)
        self.assertEqual(self.owner_client.get(f'{self.batches}{uuid4()}/').status_code, 404)
        self.assertEqual(self.owner_client.get(f'{self.batches}{UUID(int=1)}/').status_code, 404)
        self.assertEqual(APIClient().get(url).status_code, 401)
        self.assertEqual(self.owner_client.get(url, {'animal_id': str(self.a.pk)}).status_code, 400)

    def test_consulta_del_lote_no_escribe(self):
        batch_id = self.post(self.lote(retiro_carne_dias=30), client=self.vet_client)['data']['id']
        counts = lambda: (Operacion.objects.count(), Auditoria.objects.count(), WithdrawalAlert.objects.count(),
                          TreatmentBatchMember.objects.count(), HealthApplication.objects.count())
        before = counts()
        with CaptureQueriesContext(connection) as queries:
            response = self.owner_client.get(f'{self.batches}{batch_id}/')
        self.assertEqual(response.status_code, 200)
        business = [q['sql'] for q in queries if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))
                    and not any(table in q['sql'] for table in ('accounts_sesiondispositivo', 'accounts_registroseguridadsesion'))]
        self.assertEqual(business, [])
        self.assertEqual(counts(), before)
        self.assertEqual(TreatmentBatch.objects.get().version, 1)

    def test_rutas_del_lote_no_admiten_otros_metodos(self):
        batch_id = self.post(self.lote())['data']['id']
        self.assertEqual(self.owner_client.get(self.batches).status_code, 405)
        for method in ('put', 'patch', 'delete', 'post'):
            with self.subTest(method=method):
                response = getattr(self.owner_client, method)(f'{self.batches}{batch_id}/', {}, format='json')
                self.assertEqual(response.status_code, 405)
        self.assertEqual(TreatmentBatchMember.objects.count(), 3)

    def test_el_costo_en_consultas_no_crece_con_cada_animal(self):
        def measure(total, start):
            animals = [animal_in(self.ranch, self.owner, f'N-{start + index}')[0] for index in range(total)]
            data = self.lote(animal_ids=[str(animal.pk) for animal in animals], excluded_animal_ids=...)
            with CaptureQueriesContext(connection) as queries:
                self.post(data)
            return len(queries)
        small, large = measure(5, 0), measure(60, 100)
        self.assertLessEqual(large, small + 2, (small, large))

    # --- Restricciones en la base -------------------------------------------------------------

    def _batch(self, ranch=None):
        return TreatmentBatch.objects.create(ranch=ranch or self.ranch, product=self.product, effective_date=date(2026, 11, 15),
            responsible=self.vet, amount=1, unit='mL', route='SC', reason='Lote sintético de restricciones')

    def _application(self, animal, stay):
        return HealthApplication.objects.create(animal=animal, stay=stay, product=self.product,
            effective_date=date(2026, 11, 15), responsible=self.vet, amount=1, unit='mL', route='SC', reason='Aplicación sintética')

    def _member(self, batch, **fields):
        fields.setdefault('ranch', batch.ranch)
        return TreatmentBatchMember.objects.create(batch=batch, **fields)

    def _rejected(self, batch, **fields):
        """La base rechaza la fila; las referencias compuestas son diferidas y se fuerzan aquí."""
        with self.assertRaises(IntegrityError), transaction.atomic():
            self._member(batch, **fields)
            with connection.cursor() as cursor:
                cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')

    def test_base_rechaza_participaciones_incoherentes(self):
        batch = self._batch()
        application = self._application(self.a, self.stay_a)
        cases = {
            'incluido sin aplicación': dict(animal=self.a, stay=self.stay_a, inclusion_status='INCLUDED'),
            'incluido con motivo de exclusión': dict(animal=self.a, stay=self.stay_a, inclusion_status='INCLUDED',
                                                     application=application, reason='Motivo que no corresponde'),
            'excluido sin motivo': dict(animal=self.b, stay=self.stay_b, inclusion_status='EXCLUDED'),
            'excluido con aplicación': dict(animal=self.a, stay=self.stay_a, inclusion_status='EXCLUDED',
                                            application=application, reason='Excluido por indicación sintética'),
        }
        for label, fields in cases.items():
            with self.subTest(caso=label):
                self._rejected(batch, **fields)
        # La misma fila, coherente, sí entra: los rechazos de arriba son por la regla y no por otro dato.
        self._member(batch, animal=self.a, stay=self.stay_a, inclusion_status='INCLUDED', application=application)
        self._member(batch, animal=self.b, stay=self.stay_b, inclusion_status='EXCLUDED', reason='Excluido por indicación sintética')
        with connection.cursor() as cursor:
            cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
        self._rejected(batch, animal=self.a, stay=self.stay_a, inclusion_status='EXCLUDED', reason='El mismo animal dos veces en el lote')
        with self.assertRaises(IntegrityError), transaction.atomic():
            TreatmentBatch.objects.create(ranch=self.ranch, product=self.product, effective_date=date(2026, 11, 15),
                responsible=self.vet, amount=0, unit='mL', route='SC', reason='Dosis cero')

    def test_base_rechaza_referencias_que_no_son_del_mismo_animal_estancia_o_rancho(self):
        other_owner, other_ranch = ranch_with_owner('Rancho ajeno sintético')
        foreign, foreign_stay = animal_in(other_ranch, other_owner, 'X-1')
        batch = self._batch()
        reason = 'Excluido por indicación sintética'
        cases = {
            'estancia de otro animal': dict(animal=self.b, stay=self.stay_a, inclusion_status='EXCLUDED', reason=reason),
            'estancia de otro rancho': dict(animal=foreign, stay=foreign_stay, inclusion_status='EXCLUDED', reason=reason),
            'rancho distinto al del lote': dict(ranch=other_ranch, animal=foreign, stay=foreign_stay,
                                                inclusion_status='EXCLUDED', reason=reason),
            'aplicación de otro animal': dict(animal=self.b, stay=self.stay_b, inclusion_status='INCLUDED',
                                              application=self._application(self.a, self.stay_a)),
        }
        for label, fields in cases.items():
            with self.subTest(caso=label):
                self._rejected(batch, **fields)
        self.assertEqual(TreatmentBatchMember.objects.count(), 0)

    def test_una_aplicacion_pertenece_a_un_solo_lote(self):
        first, second = self._batch(), self._batch()
        application = self._application(self.a, self.stay_a)
        self._member(first, animal=self.a, stay=self.stay_a, inclusion_status='INCLUDED', application=application)
        self._rejected(second, animal=self.a, stay=self.stay_a, inclusion_status='INCLUDED', application=application)


class LoteSanitarioConcurrenteTests(Escenario, TransactionTestCase):
    """Dos conexiones reales: la unicidad por cuenta y operación vive en PostgreSQL (ADR-005)."""

    def setUp(self):
        self.preparar()

    def _send(self, payloads):
        barrier = Barrier(len(payloads))

        def attempt(data):
            try:
                client = client_for(self.worker)
                barrier.wait(timeout=20)
                response = client.post(self.batches, data, format='json')
                return response.status_code, response.json()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=len(payloads)) as executor:
            return list(executor.map(attempt, payloads))

    def test_envios_simultaneos_de_la_misma_operacion_aplican_una_vez(self):
        data = self.lote()
        outcomes = self._send([data] * 6)
        self.assertEqual([status for status, _ in outcomes], [201] * 6)
        self.assertEqual(len({body['data']['id'] for _, body in outcomes}), 1)
        self.assertEqual(len({body['meta']['receipt']['received_at'] for _, body in outcomes}), 1)
        self.assertEqual((TreatmentBatch.objects.count(), TreatmentBatchMember.objects.count(),
                          HealthApplication.objects.count(), Operacion.objects.count()), (1, 3, 2, 1))
        self.assertEqual(Auditoria.objects.filter(resource_type='TreatmentBatch').count(), 1)

    def test_lotes_distintos_sobre_los_mismos_animales_no_se_bloquean_entre_si(self):
        forward = self.lote(animal_ids=[str(self.a.pk), str(self.b.pk), str(self.c.pk)], excluded_animal_ids=...)
        backward = self.lote(animal_ids=[str(self.c.pk), str(self.b.pk), str(self.a.pk)], excluded_animal_ids=...)
        outcomes = self._send([forward, backward, self.lote(), self.lote()])
        self.assertEqual([status for status, _ in outcomes], [201] * 4)
        self.assertEqual((TreatmentBatch.objects.count(), HealthApplication.objects.count()), (4, 10))
        self.assertEqual(HealthApplication.objects.filter(animal=self.b).count(), 2)
