from datetime import datetime, time, timedelta
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.credentials import ProfessionalAccreditation
from apps.accounts.test_helpers import authenticate_client
from apps.auditing.models import Auditoria
from apps.core.domain import ranch_today
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo

from .models import HealthApplication, HealthProduct


class HealthCatalogAndCartillaTests(TestCase):
    catalog_url = '/api/v1/health-products/'

    def setUp(self):
        self.owner, self.ranch = seed_owner()
        self.now = timezone.now()
        self.today = ranch_today(self.ranch)
        self.animal, _ = seed_animal(self.owner, self.ranch, entry=self.today - timedelta(days=3))
        self.treatments_url = f'/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/treatments/'
        self.owner_client = APIClient()
        authenticate_client(self.owner_client, self.owner)

    def member(self, profile, phone, permissions=None):
        member = get_user_model().objects.create_user(nombre='Persona QA', phone=phone, phone_verified=True)
        if permissions is None:
            permissions = sorted(code.value for code in PROFILE_CATALOG['1.1'][profile].max_permissions)
        Vinculo.objects.create(user=member, ranch=self.ranch, scope_type='RANCH', profile=profile,
            profile_version='1.1', status='ACTIVE', permissions=permissions, valid_from=self.now - timedelta(days=1))
        client = APIClient()
        authenticate_client(client, member)
        return member, client

    def accredit(self, member, owner, ranch, identity):
        return ProfessionalAccreditation.objects.create(
            id=identity, user=member, ranch=ranch, verified_by=owner, reference='Acreditación sintética QA',
            valid_from=self.now - timedelta(days=1),
        )

    def product(self, client, unit='mL'):
        return client.post(self.catalog_url, {'operation_id': str(uuid4()), 'nombre': 'Producto QA',
            'tipo': 'MEDICATION', 'unidad': unit, 'via': 'IM'}, format='json')

    def treatment(self, client, product, unit=None, **extra):
        return client.post(self.treatments_url, {'operation_id': str(uuid4()),
            'fecha_efectiva': (self.today - timedelta(days=1)).isoformat(), 'responsable_id': str(self.owner.public_id),
            'producto_id': product['id'], 'producto_version': product['version'], 'cantidad': 2,
            'unidad': unit or product['unidad'], 'via': 'IM', 'motivo': 'Aplicación de ensayo QA', **extra}, format='json')

    def test_catalog_looks_past_an_accreditation_that_lost_its_scope(self):
        vet, vet_client = self.member('PRIVATE_VET', '+12025550142')
        foreign_owner, foreign_ranch = seed_owner()
        self.accredit(vet, foreign_owner, foreign_ranch, UUID('00000000-0000-4000-8000-000000000001'))
        self.accredit(vet, self.owner, self.ranch, UUID('00000000-0000-4000-8000-000000000002'))

        created = self.product(vet_client, 'aplicador-qa')
        self.assertEqual(created.status_code, 201, created.content)
        product = created.json()['data']
        self.assertEqual(product['unidad'], 'aplicador-qa')

        distinct_vet, other_client = self.member('PRIVATE_VET', '+12025550143')
        self.accredit(distinct_vet, self.owner, self.ranch, uuid4())
        detail_url = f'{self.catalog_url}{product["id"]}/'
        change = {'operation_id': str(uuid4()), 'base_version': product['version'], 'activo': False}
        self.assertEqual(other_client.patch(detail_url, change, format='json').status_code, 403)
        updated = vet_client.patch(detail_url, change, format='json')
        self.assertEqual(updated.status_code, 200, updated.content)
        self.assertFalse(updated.json()['data']['activo'])
        self.assertEqual(updated.json()['data']['version'], 2)
        self.assertTrue(HealthProduct.objects.get(identity=product['id'], revision=1).active)
        revision = HealthProduct.objects.get(identity=product['id'], revision=2)
        audit = Auditoria.objects.get(resource_id=revision.pk, action='UPDATE')
        self.assertEqual((audit.before_version, audit.after_version, audit.reason), (1, 2, ''))

    def test_cartilla_keeps_actor_distinct_from_applier_and_checks_exact_unit(self):
        vet, vet_client = self.member('PRIVATE_VET', '+12025550142')
        self.accredit(vet, self.owner, self.ranch, uuid4())
        worker, worker_client = self.member('WORKER', '+12025550143', ['health.capture'])
        product = self.product(vet_client, 'aplicador-qa').json()['data']

        self.assertEqual(worker_client.get(self.catalog_url).status_code, 200)
        self.assertEqual(worker_client.get(self.treatments_url).status_code, 403)
        self.assertEqual(self.treatment(worker_client, product, 'mL').status_code, 400)
        response = self.treatment(worker_client, product)
        self.assertEqual(response.status_code, 201, response.content)
        update = vet_client.patch(f'{self.catalog_url}{product["id"]}/', {
            'operation_id': str(uuid4()), 'base_version': 1, 'unidad': 'dosis', 'activo': False,
        }, format='json')
        self.assertEqual(update.status_code, 200, update.content)
        readback = self.owner_client.get(self.treatments_url)
        self.assertEqual(readback.status_code, 200, readback.content)
        for event in (response.json()['data'], readback.json()['data'][0]):
            self.assertEqual(event['tipo'], 'TREATMENT')
            self.assertEqual(event['unidad'], 'aplicador-qa')
            self.assertEqual(event['producto_version'], 1)
            self.assertEqual(event['animal_id'], str(self.animal.pk))
            self.assertEqual(event['actor_id'], str(worker.public_id))
            self.assertEqual(event['responsable_id'], str(self.owner.public_id))

    def test_cartilla_correction_checks_administrative_and_clinical_authority(self):
        vet, vet_client = self.member('PRIVATE_VET', '+12025550142')
        self.accredit(vet, self.owner, self.ranch, uuid4())
        _, worker_client = self.member('WORKER', '+12025550143', ['health.capture', 'animal.edit_direct'])
        product = self.product(vet_client).json()['data']
        original = self.treatment(self.owner_client, product).json()['data']
        url = f'{self.treatments_url}{original["id"]}/corrections/'
        command = {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Corrección de ensayo QA'}
        administrative = {**command, 'fecha_efectiva': self.today.isoformat()}
        self.assertEqual(worker_client.post(url, administrative, format='json').status_code, 403)
        self.assertEqual(self.owner_client.post(url, {**command, 'cantidad': 3}, format='json').status_code, 403)

        link = Vinculo.objects.get(user=self.owner, ranch=self.ranch)
        original_permissions = link.permissions.copy()
        link.permissions.remove('animal.edit_direct')
        link.save(update_fields=['permissions'])
        self.assertEqual(self.owner_client.post(url, administrative, format='json').status_code, 403)
        link.permissions = original_permissions
        link.save(update_fields=['permissions'])

        confirmed = self.owner_client.post(url, administrative, format='json')
        self.assertEqual(confirmed.status_code, 200, confirmed.content)
        clinical = {**command, 'operation_id': str(uuid4()), 'base_version': 2, 'cantidad': 3}
        corrected = vet_client.post(url, clinical, format='json')
        self.assertEqual(corrected.status_code, 200, corrected.content)
        event = corrected.json()['data']
        self.assertEqual(event['version'], 3)
        self.assertEqual(event['actor_id'], str(self.owner.public_id))
        self.assertEqual(HealthApplication.objects.get(pk=event['id']).updated_by, vet)

    def test_hour_round_trips_with_its_civil_offset_and_can_be_cleared(self):
        vet, vet_client = self.member('PRIVATE_VET', '+12025550142')
        self.accredit(vet, self.owner, self.ranch, uuid4())
        product = self.product(vet_client).json()['data']
        hour = '23:31:44-06:00'
        operation = str(uuid4())
        first = self.treatment(self.owner_client, product, operation_id=operation, hora_efectiva=hour)
        replay = self.treatment(self.owner_client, product, operation_id=operation, hora_efectiva=hour)
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(replay.json()['data'], first.json()['data'])
        listing = self.owner_client.get(self.treatments_url).json()['data']
        event, = listing
        self.assertEqual(event['hora_efectiva'], hour)
        self.assertEqual(event['fecha_efectiva'], (self.today - timedelta(days=1)).isoformat())

        url = f'{self.treatments_url}{event["id"]}/corrections/'
        corrected = self.owner_client.post(url, {'operation_id': str(uuid4()), 'base_version': 1,
            'hora_efectiva': None, 'motivo': 'No se conoce la hora exacta'}, format='json')
        self.assertEqual(corrected.status_code, 200, corrected.content)
        self.assertIsNone(corrected.json()['data']['hora_efectiva'])
        self.assertIsNone(HealthApplication.objects.get().effective_offset_minutes)

    def test_legacy_hour_uses_only_a_supported_calendar_day(self):
        vet, vet_client = self.member('PRIVATE_VET', '+12025550142')
        self.accredit(vet, self.owner, self.ranch, uuid4())
        product = self.product(vet_client).json()['data']
        self.treatment(self.owner_client, product)
        day = self.today - timedelta(days=1)
        instance = HealthApplication.objects.get()
        instance.effective_time = datetime.combine(day, time.fromisoformat('12:15:00Z'))
        instance.save(update_fields=['effective_time'])
        self.assertEqual(self.owner_client.get(self.treatments_url).json()['data'][0]['hora_efectiva'], '12:15:00Z')
        instance.effective_time += timedelta(days=1)
        instance.save(update_fields=['effective_time'])
        self.assertIsNone(self.owner_client.get(self.treatments_url).json()['data'][0]['hora_efectiva'])

    def test_isolation_and_reintegration_keep_treatments_and_permission_boundaries(self):
        vet, vet_client = self.member('PRIVATE_VET', '+12025550142')
        self.accredit(vet, self.owner, self.ranch, uuid4())
        worker, worker_client = self.member('WORKER', '+12025550143', ['isolation.capture'])
        product = self.product(vet_client).json()['data']
        recorded = self.treatment(vet_client, product, retiro_carne_dias=7)
        self.assertEqual(recorded.status_code, 201, recorded.content)
        before = self.owner_client.get(self.treatments_url).json()
        animal_url = self.treatments_url.removesuffix('treatments/')
        command = {'fecha_efectiva': self.today.isoformat(), 'hora_efectiva': '12:00:00-06:00',
                   'responsable_id': str(self.owner.public_id), 'motivo': 'Captura factual de ensayo'}
        blocked = worker_client.post(f'{animal_url}isolations/', {
            **command, 'operation_id': str(uuid4()), 'photo': None,
        }, format='json')
        self.assertEqual(blocked.status_code, 400, blocked.content)
        for route, kind in (('isolations', 'ISOLATION'), ('reintegrations', 'REINTEGRATION')):
            response = worker_client.post(f'{animal_url}{route}/', {
                **command, 'operation_id': str(uuid4()),
            }, format='json')
            self.assertEqual(response.status_code, 201, response.content)
            result = response.json()['data']
            self.assertEqual(result['tipo'], kind)
            self.assertEqual(result['hora_efectiva'], command['hora_efectiva'])
            self.assertEqual(result['responsable_id'], str(self.owner.public_id))
            self.assertEqual(result['actor_id'], str(worker.public_id))
        after = self.owner_client.get(self.treatments_url).json()
        self.assertEqual(after['data'], before['data'])
        self.assertEqual(after['meta']['retiro'], before['meta']['retiro'])
        correction = worker_client.post(f'{self.treatments_url}{recorded.json()["data"]["id"]}/corrections/', {
            'operation_id': str(uuid4()), 'base_version': 1, 'retiro_carne_dias': 0,
            'motivo': 'Corregir retiro del ensayo',
        }, format='json')
        self.assertEqual(correction.status_code, 403, correction.content)

    def test_isolation_and_reintegration_must_precede_a_known_time_of_death(self):
        animal_url = self.treatments_url.removesuffix('treatments/')
        command = {'fecha_efectiva': self.today.isoformat(), 'responsable_id': str(self.owner.public_id)}
        death = self.owner_client.post(f'{animal_url}deaths/', {
            **command, 'operation_id': str(uuid4()), 'hora_efectiva': '10:00:00-06:00',
        }, format='json')
        self.assertEqual(death.status_code, 201, death.content)
        for route in ('isolations', 'reintegrations'):
            rejected = self.owner_client.post(f'{animal_url}{route}/', {
                **command, 'operation_id': str(uuid4()), 'hora_efectiva': '12:00:00-06:00',
                'motivo': 'Captura factual de ensayo',
            }, format='json')
            self.assertEqual(rejected.status_code, 409, rejected.content)
        earlier = self.owner_client.post(f'{animal_url}isolations/', {
            **command, 'operation_id': str(uuid4()), 'hora_efectiva': '08:00:00-06:00',
            'motivo': 'Aislamiento anterior consignado en el ensayo',
        }, format='json')
        self.assertEqual(earlier.status_code, 201, earlier.content)
        death_id = death.json()['data']['id']
        retroactive = self.owner_client.post(f'{animal_url}deaths/{death_id}/corrections/', {
            'fecha_efectiva': command['fecha_efectiva'], 'operation_id': str(uuid4()),
            'base_version': 1, 'hora_efectiva': '07:00:00-06:00',
            'motivo': 'Corrección retroactiva de ensayo',
        }, format='json')
        self.assertEqual(retroactive.status_code, 409, retroactive.content)
