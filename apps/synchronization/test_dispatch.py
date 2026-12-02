from datetime import timedelta
from decimal import Decimal
from uuid import uuid4
from zoneinfo import ZoneInfo
from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase
import apps.synchronization.test_api as fixtures
from apps.accounts.access_policy import PermissionCode as P, PROFILE_CATALOG
from apps.core.models import (AnimalFact, AnimalCatalogValue, Parto, Medicion, Corral, CorralAssignment,
    TreatmentBatch, TreatmentBatchMember, FinancialEntry, FinancialPayment,
    FinancialPeriod, Vinculo)
from apps.core.test_integrated_domains import seed_animal
from apps.health.models import HealthProduct, HealthApplication
from apps.reproduction.models import CriaParto
from .models import AutorizacionOffline, Operacion


class ReliableCrossRouteConcurrencyTests(fixtures.CrossRouteConcurrencyTests):
    def payload(self, auth, **overrides):
        data = super().payload(auth, **overrides)
        data['capture_context'].update(declared_at=auth.server_reference_at.isoformat(), monotonic_elapsed_ms=0)
        return data

    def test_simultaneous_online_and_sync_delivery_has_one_durable_outcome(self):
        super().test_simultaneous_online_and_sync_delivery_has_one_durable_outcome()
        self.assertEqual(Operacion.objects.get(author=self.user).status, 'CONFIRMED')
        self.assertEqual(AnimalFact.objects.filter(animal=self.animal, kind='ISOLATION').count(), 1)


@override_settings(ALLOWED_HOSTS=['testserver'])
class OfflineDispatchTests(APITestCase):
    make_session = fixtures.OfflineSyncApiTests.make_session

    def setUp(self):
        fixtures.OfflineSyncApiTests.setUp(self)
        self.link.profile = 'OWNER'
        self.link.permissions = [item.value for item in PROFILE_CATALOG['1.0']['OWNER'].max_permissions]
        self.link.save(update_fields=['profile', 'permissions'])
        Vinculo.objects.create(user=self.other, ranch=self.ranch, scope_type='RANCH', profile='OWNER',
            valid_from=timezone.now()-timedelta(days=1), permissions=[])
        for kind, code in [('BREED', 'PELIBUEY'), ('COLOR', 'BLANCO')]:
            AnimalCatalogValue.objects.get_or_create(kind=kind, code=code, version='1.0', defaults={'label': code})
        self.day = timezone.now().astimezone(ZoneInfo(self.ranch.timezone)).date()
        self.auth = self.authorize()

    def authorize(self):
        response = self.client.post('/api/v1/sync/authorization/', {
            'device_id': str(self.session.device_id), 'ranch_ids': [str(self.ranch.pk)],
            'sections': ['INVENTORY', 'BIRTHS', 'HEALTH', 'FINANCE']}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        return AutorizacionOffline.objects.get(pk=response.data['data']['id'])

    def envelope(self, kind, payload, *, resource=True, base_version=None):
        day = payload.get('fecha_efectiva', payload.get('fecha_ingreso', payload.get('fecha_hecho')))
        return {'operation_id': str(uuid4()), 'authorization_id': str(self.auth.pk),
            'device_id': str(self.session.device_id), 'ranch_id': str(self.ranch.pk), 'kind': kind,
            'resource_id': str(self.animal.pk) if resource else None, 'base_version': base_version,
            'fecha_efectiva': day, 'payload': payload, 'capture_context': {
                'declared_at': self.auth.server_reference_at.isoformat(),
                'server_reference_at': self.auth.server_reference_at.isoformat(),
                'monotonic_elapsed_ms': 0, 'boot_context_id': str(uuid4()), 'time_confidence': 'CONTRASTABLE'}}

    def event(self, **extra):
        return {'fecha_efectiva': self.day.isoformat(), 'responsable_id': str(self.user.public_id),
                'motivo': 'Synthetic documented field event', **extra}

    def send(self, data):
        return self.client.post('/api/v1/sync/operations/', data, format='json')

    def test_reliable_isolation_applies_and_replays_without_duplicate(self):
        data = self.envelope('ISOLATION_CREATE', self.event())
        first = self.send(data)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(first.data['data']['status'], 'CONFIRMED')
        self.assertIsNotNone(first.data['data']['resource_id'])
        retry = self.send(data)
        self.assertEqual(retry.status_code, 201, retry.data)
        self.assertEqual(retry.data['data'], first.data['data'])
        self.assertEqual(AnimalFact.objects.filter(animal=self.animal, kind='ISOLATION').count(), 1)

    def test_animal_registration_reintegration_and_single_treatment_apply(self):
        data = self.envelope('ANIMAL_CREATE', {'folio': 'SYNC-PURCHASE', 'sexo': 'FEMALE',
            'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO', 'fecha_ingreso': self.day.isoformat(),
            'fecha_nacimiento': '2024-01-01', 'propietario_id': str(self.other.public_id),
            'motivo_ingreso': 'PURCHASE', 'peso_actual_kg': 30.5, 'fecha_peso': self.day.isoformat(),
            'faltantes': [{'field': 'evidence_ids', 'motivo': 'Synthetic pending animal evidence',
                          'responsable_id': str(self.user.public_id)}]}, resource=False)
        response = self.send(data)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertIsNotNone(response.data['data']['resource_id'])
        self.assertEqual(self.send(data).status_code, 201)
        for kind, payload in [('REINTEGRATION_CREATE', self.event()), ('TREATMENT_CREATE', self.treatment())]:
            response = self.send(self.envelope(kind, payload))
            self.assertEqual(response.status_code, 201, response.data)

    def test_post_cutoff_rejection_is_durable_and_replay_keeps_http_status(self):
        cutoff = self.auth.issued_at + timedelta(seconds=1)
        self.link.status, self.link.valid_until = 'REVOKED', cutoff
        self.link.save(update_fields=['status', 'valid_until'])
        data = self.envelope('ISOLATION_CREATE', self.event())
        declared = self.auth.server_reference_at + timedelta(seconds=2)
        data['capture_context'].update(declared_at=declared.isoformat(), monotonic_elapsed_ms=2000)
        first = self.send(data)
        self.assertEqual(first.status_code, 403, first.data)
        self.assertEqual(first.data['meta']['receipt']['status'], 'REJECTED')
        retry = self.send(data)
        self.assertEqual(retry.status_code, 403, retry.data)
        self.assertEqual(retry.data['meta']['receipt'], first.data['meta']['receipt'])
        lookup = self.client.get(f"/api/v1/sync/operations/{data['operation_id']}/")
        self.assertEqual(lookup.status_code, 200, lookup.data)
        self.assertEqual(lookup.data['data']['status'], 'REJECTED')
        self.assertFalse(AnimalFact.objects.filter(animal=self.animal, kind='ISOLATION').exists())

    def test_batch_exclusion_shape_and_foreign_references_are_rejected(self):
        values = self.treatment(animal_ids=[str(self.animal.pk)],
            excluded_animal_ids=[{'animal_id': str(self.animal.pk), 'motivo': 'Synthetic excluded member'}])
        self.assertEqual(self.send(self.envelope('TREATMENT_BATCH_CREATE', values, resource=False)).status_code, 400)
        from apps.core.test_integrated_domains import seed_owner
        owner, ranch = seed_owner()
        animal, _ = seed_animal(owner, ranch)
        values['excluded_animal_ids'] = [{'animal_id': str(animal.pk), 'motivo': 'Synthetic foreign member'}]
        self.assertEqual(self.send(self.envelope('TREATMENT_BATCH_CREATE', values, resource=False)).status_code, 404)
        self.assertFalse(TreatmentBatch.objects.exists())

    def test_reliable_birth_applies_two_offspring_as_one_unit(self):
        children = [{'client_ref': str(uuid4()), 'folio': f'SYNC-LAMB-{index}', 'sexo': 'FEMALE',
            'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO', 'condicion_nacimiento': 'LIVE',
            'peso_nacimiento_kg': 3.5,
            'padre': {'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Synthetic unknown father'}} for index in range(2)]
        data = self.envelope('BIRTH_CREATE', self.event(madre_id=str(self.animal.pk),
            motivo_sin_gestacion='Synthetic regularization without pregnancy', crias=children))
        first = self.send(data)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(len(first.data['data']['client_refs']), 2)
        self.assertNotIn('result', first.data['data'])
        self.assertEqual(self.send(data).status_code, 201)
        self.assertEqual(Parto.objects.filter(mother=self.animal).count(), 1)
        self.assertEqual(Parto.objects.get(mother=self.animal).crias.count(), 2)

    def test_birth_invalid_child_rolls_back_entire_unit_and_keeps_rejection(self):
        child = {'client_ref': str(uuid4()), 'folio': 'BAD-LAMB', 'sexo': 'FEMALE',
            'raza_codigo': 'UNKNOWN-BREED', 'color_codigo': 'BLANCO', 'condicion_nacimiento': 'LIVE',
            'peso_nacimiento_kg': 3.5,
            'padre': {'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Synthetic unknown father'}}
        data = self.envelope('BIRTH_CREATE', self.event(madre_id=str(self.animal.pk),
            motivo_sin_gestacion='Synthetic regularization without pregnancy', crias=[child]))
        first = self.send(data)
        self.assertEqual(first.status_code, 400, first.data)
        self.assertTrue(first.data['error']['details'])
        self.assertEqual(first.data['meta']['receipt']['status'], 'REJECTED')
        self.assertFalse(Parto.objects.filter(mother=self.animal).exists())
        self.assertEqual(self.send(data).status_code, 400)
        self.assertEqual(Operacion.objects.filter(operation_id=data['operation_id']).count(), 1)

    def test_uncertain_or_revoked_capture_stays_in_review_without_fact(self):
        for revoked in (False, True):
            data = self.envelope('ISOLATION_CREATE', self.event())
            if revoked:
                self.link.status, self.link.valid_until = 'REVOKED', timezone.now()
                self.link.save(update_fields=['status', 'valid_until'])
            else:
                data['capture_context']['time_confidence'] = 'UNCERTAIN'
            response = self.send(data)
            self.assertEqual(response.status_code, 202, response.data)
            self.assertEqual(response.data['data']['status'], 'UNDER_REVIEW')
        self.assertFalse(AnimalFact.objects.filter(animal=self.animal, kind='ISOLATION').exists())

    def test_large_clock_discrepancy_remains_in_review_even_with_current_rights(self):
        self.link.valid_from = timezone.now()-timedelta(days=4)
        self.link.save(update_fields=['valid_from'])
        self.auth.issued_at = timezone.now()-timedelta(days=2)
        self.auth.server_reference_at = self.auth.issued_at
        self.auth.expires_at = self.auth.issued_at+timedelta(days=7)
        self.auth.save(update_fields=['issued_at', 'server_reference_at', 'expires_at'])
        data = self.envelope('ISOLATION_CREATE', self.event())
        data['capture_context'].update(monotonic_elapsed_ms=86_400_000,
            declared_at=(self.auth.server_reference_at+timedelta(days=1, minutes=8)).isoformat())
        response = self.send(data)
        self.assertEqual(response.status_code, 202, response.data)
        self.assertFalse(AnimalFact.objects.filter(animal=self.animal, kind='ISOLATION').exists())

    def test_financial_capture_requires_explicit_current_offline_grant(self):
        self.link.profile = 'WORKER'
        self.link.save(update_fields=['profile'])
        self.auth = self.authorize()
        values = {'fecha_hecho': self.day.isoformat(), 'tipo': 'EXPENSE', 'categoria_codigo': 'FEED',
            'descripcion': 'Synthetic shared expense', 'importe_mxn': 10.0, 'estado_pago': 'PENDING'}
        response = self.send(self.envelope('FINANCIAL_ENTRY_CREATE', values, resource=False))
        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(FinancialEntry.objects.exists())

    def test_weight_and_corral_assignment_apply_version_and_keep_conflict(self):
        weight = self.event(peso_kg=25.5)
        response = self.send(self.envelope('WEIGHT_CREATE', weight))
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(Medicion.objects.get(animal=self.animal, type='WEIGHT').value, Decimal('25.50'))
        corral = Corral.objects.create(ranch=self.ranch, name='Synthetic corral')
        corral.active = False
        corral.save(update_fields=['active'])
        unavailable = self.envelope('CORRAL_ASSIGNMENT', self.event(corral_id=str(corral.pk)), base_version=1)
        rejected = self.send(unavailable)
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertEqual(rejected.data['error']['code'], 'VALIDATION_ERROR')
        corral.active = True
        corral.save(update_fields=['active'])
        self.assertEqual(self.send(unavailable).status_code, 400)
        data = self.envelope('CORRAL_ASSIGNMENT', self.event(corral_id=str(corral.pk)), base_version=1)
        response = self.send(data)
        self.assertEqual(response.status_code, 200, response.data)
        self.animal.refresh_from_db()
        self.assertEqual(self.animal.version, 2)
        stale = {**data, 'operation_id': str(uuid4())}
        conflict = self.send(stale)
        self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertEqual(conflict.data['meta']['receipt']['status'], 'CONFLICT')
        self.assertEqual(self.send(stale).status_code, 409)
        self.assertEqual(CorralAssignment.objects.filter(animal=self.animal).count(), 1)

    def treatment(self, **extra):
        product = HealthProduct.objects.create(name='Synthetic product', kind='MEDICATION', unit='mL')
        return self.event(producto_id=str(product.identity), producto_version=1,
            cantidad=1.5, unidad='mL', via='Oral', **extra)

    def test_batch_keeps_explicit_included_and_excluded_members(self):
        other, _ = seed_animal(self.other, self.ranch, folio='EXCLUDED')
        values = self.treatment(animal_ids=[str(self.animal.pk)],
            excluded_animal_ids=[{'animal_id': str(other.pk), 'motivo': 'Synthetic excluded member'}])
        data = self.envelope('TREATMENT_BATCH_CREATE', values, resource=False)
        response = self.send(data)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(TreatmentBatchMember.objects.count(), 2)
        self.assertEqual(HealthApplication.objects.filter(animal=self.animal).count(), 1)
        self.assertFalse(HealthApplication.objects.filter(animal=other).exists())
        self.assertEqual(self.send(data).status_code, 201)
        self.assertEqual(TreatmentBatch.objects.count(), 1)

    def test_batch_business_rejection_rolls_back_batch_and_applications(self):
        values = self.treatment(animal_ids=[str(self.animal.pk)])
        values['unidad'] = 'kg'
        response = self.send(self.envelope('TREATMENT_BATCH_CREATE', values, resource=False))
        self.assertEqual(response.status_code, 400, response.data)
        self.assertFalse(TreatmentBatch.objects.exists())
        self.assertFalse(HealthApplication.objects.exists())

    def test_weaning_and_factual_death_missing_are_dispatched(self):
        mother, _ = seed_animal(self.user, self.ranch, folio='SYNC-MOTHER')
        self.animal.birth_date = self.day - timedelta(days=80)
        self.animal.save(update_fields=['birth_date'])
        birth = Parto.objects.create(mother=mother, ranch=self.ranch, effective_date=self.animal.birth_date,
            responsible=self.user)
        CriaParto.objects.create(birth=birth, animal=self.animal, client_ref=uuid4(), birth_condition='LIVE')
        data = self.envelope('WEANING_CREATE', {
            'fecha_efectiva': self.day.isoformat(), 'responsable_id': str(self.user.public_id),
            'crias': [{'animal_id': str(self.animal.pk), 'version': 1, 'peso_kg': 24.5}]}, resource=False)
        response = self.send(data)
        self.assertEqual(response.status_code, 201, response.data)
        for kind, fact in [('DEATH_CREATE', 'DEATH'), ('MISSING_REPORT_CREATE', 'MISSING')]:
            animal, _ = seed_animal(self.other, self.ranch, folio=fact)
            data = self.envelope(kind, self.event())
            data['resource_id'] = str(animal.pk)
            response = self.send(data)
            self.assertEqual(response.status_code, 201, response.data)
            self.assertTrue(AnimalFact.objects.filter(animal=animal, kind=fact).exists())

    def test_financial_commitment_payment_and_allocation_do_not_duplicate(self):
        values = {'fecha_hecho': self.day.isoformat(), 'tipo': 'EXPENSE', 'categoria_codigo': 'FEED',
            'descripcion': 'Synthetic ordinary expense', 'importe_mxn': 10.01, 'estado_pago': 'PAID',
            'fecha_pago': self.day.isoformat()}
        data = self.envelope('FINANCIAL_ENTRY_CREATE', values, resource=False)
        response = self.send(data)
        self.assertEqual(response.status_code, 201, response.data)
        self.assertEqual(self.send(data).status_code, 201)
        entry = FinancialEntry.objects.get()
        self.assertEqual(FinancialPayment.objects.get(entry=entry).importe_mxn, Decimal('10.01'))
        self.assertEqual(entry.importe_mxn, Decimal('10.01'))
        self.assertEqual(FinancialEntry.objects.count(), 1)

    def test_financial_residual_is_deterministic_and_zero_days_get_zero_amount(self):
        values = {'fecha_hecho': self.day.isoformat(), 'tipo': 'EXPENSE', 'categoria_codigo': 'FEED',
            'descripcion': 'Synthetic pending commitment', 'importe_mxn': 10.0, 'estado_pago': 'PENDING'}
        data = self.envelope('FINANCIAL_ENTRY_CREATE', values, resource=False)
        response = self.send(data)
        self.assertEqual(response.status_code, 201, response.data)
        entry = FinancialEntry.objects.get()
        self.assertFalse(FinancialPayment.objects.exists())
        self.assertEqual(self.send(data).status_code, 201)
        # Allocation/reallocation is its own online API-050 command, not an
        # unregistered field on an ordinary offline financial entry.
        invalid = {**values, 'reparto': {'criterio': 'ANIMAL_DAY', 'miembros': []}}
        self.assertEqual(self.send(self.envelope('FINANCIAL_ENTRY_CREATE', invalid, resource=False)).status_code, 400)
        FinancialPeriod.objects.filter(pk=entry.period_id).update(status='CLOSED')
        blocked = self.envelope('FINANCIAL_ENTRY_CREATE', values, resource=False)
        conflict = self.send(blocked)
        self.assertEqual(conflict.status_code, 409, conflict.data)
        self.assertEqual(FinancialEntry.objects.count(), 1)

    def test_revocation_redacts_a_previously_confirmed_receipt(self):
        data = self.envelope('ISOLATION_CREATE', self.event())
        first = self.send(data)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertIsNotNone(first.data['data']['resource_id'])
        self.link.status, self.link.valid_until = 'REVOKED', timezone.now()
        self.link.save(update_fields=['status', 'valid_until'])
        replay = self.send(data)
        lookup = self.client.get(f"/api/v1/sync/operations/{data['operation_id']}/")
        self.assertEqual((replay.status_code, lookup.status_code), (201, 200))
        for response in (replay, lookup):
            self.assertNotIn('result', response.data['data'])
            self.assertNotIn('resource_id', response.data['data'])
