"""Domain outcomes for the reviewed sync implementation; not executed in review."""
from datetime import timedelta
from uuid import uuid4

from django.test import override_settings
from rest_framework.test import APITestCase

from apps.animals.models import Corral, Medicion
from apps.animals.capture_models import CorralAssignment
from apps.auditing.services import ambito_rancho, registrar_auditoria
from .models import Operacion
from .test_dispatch import OfflineDispatchTests


@override_settings(ALLOWED_HOSTS=['testserver'])
class ReviewedConcurrencyTests(APITestCase):
    setUp = OfflineDispatchTests.setUp
    make_session = OfflineDispatchTests.make_session
    authorize = OfflineDispatchTests.authorize
    envelope = OfflineDispatchTests.envelope
    event = OfflineDispatchTests.event
    send = OfflineDispatchTests.send

    def corral_capture(self):
        corral = Corral.objects.create(ranch=self.ranch, name='Reviewed corral')
        data = self.envelope('CORRAL_ASSIGNMENT', self.event(corral_id=str(corral.pk)), base_version=1)
        return corral, data

    def test_conflict_resolution_applies_concrete_resource_and_replays_once(self):
        corral, data = self.corral_capture()
        self.animal.version = 2
        self.animal.save(update_fields=['version'])
        conflict = self.send(data)
        self.assertEqual(conflict.status_code, 409, conflict.data)
        operation = Operacion.objects.get(author=self.user, operation_id=data['operation_id'])
        self.assertEqual(operation.status, 'CONFLICT')
        self.assertFalse(CorralAssignment.objects.exists())
        values = {'operation_id': str(uuid4()), 'base_version': operation.version,
                  'resource_version': 2, 'action': 'ACCEPT_PROPOSED',
                  'reason': 'Reviewed current state and proposed corral'}
        route = f'/api/v1/sync/conflicts/{operation.operation_id}/resolve/'
        accepted = self.client.post(route, values, format='json')
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.stay.refresh_from_db()
        self.animal.refresh_from_db()
        self.assertEqual(self.stay.corral_id, corral.pk)
        self.assertEqual(self.animal.version, 3)
        repeated = self.client.post(route, values, format='json')
        self.assertEqual(repeated.status_code, 200, repeated.data)
        self.assertEqual(repeated.data['data'], accepted.data['data'])
        self.assertEqual(CorralAssignment.objects.count(), 1)

    def test_disjoint_version_change_merges_only_with_complete_audit_history(self):
        corral, data = self.corral_capture()
        self.animal.version = 2
        self.animal.save(update_fields=['version'])
        registrar_auditoria(ambito=ambito_rancho(self.ranch), recurso=self.animal,
            accion='UPDATE', actor=self.user, antes={'breed_code': 'PREVIOUS'},
            despues={'breed_code': self.animal.breed_code}, version_antes=1, version_despues=2)
        response = self.send(data)
        self.assertEqual(response.status_code, 200, response.data)
        self.stay.refresh_from_db()
        self.assertEqual(self.stay.corral_id, corral.pk)
        operation = Operacion.objects.get(author=self.user, operation_id=data['operation_id'])
        self.assertEqual(operation.base_version, 1)
        self.assertEqual(operation.resource_version, 3)
        self.assertEqual(self.send(data).status_code, 200)
        self.assertEqual(CorralAssignment.objects.count(), 1)

    def test_protected_event_is_not_confirmed_by_generic_envelope_resolution(self):
        operation = Operacion.objects.create(author=self.user, ranch=self.ranch,
            device_id=self.session.device_id, operation_id=uuid4(), kind='ANIMAL_DEATH',
            normalized_fingerprint='f'*64, status='CONFLICT', received_at=self.auth.issued_at,
            resource_id=self.animal.pk, response_data={'review_data': {'kind': 'DEATH_CREATE'}})
        response = self.client.post(f'/api/v1/sync/conflicts/{operation.operation_id}/resolve/',
            {'operation_id': str(uuid4()), 'base_version': 1, 'resource_version': 1,
             'action': 'ACCEPT_PROPOSED', 'reason': 'Protected facts require their domain review'}, format='json')
        self.assertEqual(response.status_code, 400, response.data)
        operation.refresh_from_db()
        self.assertEqual(operation.status, 'CONFLICT')

    def test_same_field_and_unknown_history_keep_conflict_without_overwriting(self):
        corral, data = self.corral_capture()
        self.animal.version = 2
        self.animal.save(update_fields=['version'])
        response = self.send(data)
        self.assertEqual(response.status_code, 409, response.data)
        self.stay.refresh_from_db()
        self.assertIsNone(self.stay.corral_id)
        self.assertFalse(CorralAssignment.objects.exists())


@override_settings(ALLOWED_HOSTS=['testserver'])
class ReviewedBatchTests(APITestCase):
    setUp = OfflineDispatchTests.setUp
    make_session = OfflineDispatchTests.make_session
    authorize = OfflineDispatchTests.authorize
    envelope = OfflineDispatchTests.envelope
    event = OfflineDispatchTests.event
    send = OfflineDispatchTests.send

    def test_eight_confirmed_then_two_new_items_create_exactly_ten_measurements(self):
        items = [self.envelope('WEIGHT_CREATE', self.event(peso_kg=25 + index / 10)) for index in range(10)]
        for item in items[:8]:
            self.assertEqual(self.send(item).status_code, 201)
        response = self.client.post('/api/v1/sync/batches/', {'operations': items}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data['data']['confirmed'], 10)
        self.assertTrue(response.data['data']['is_complete'])
        self.assertEqual(Medicion.objects.filter(animal=self.animal, type='WEIGHT').count(), 10)
        self.assertEqual(Operacion.objects.filter(author=self.user).count(), 10)

    def test_one_invalid_birth_does_not_rollback_an_independent_weight(self):
        weight = self.envelope('WEIGHT_CREATE', self.event(peso_kg=25))
        invalid = self.envelope('BIRTH_CREATE', self.event(madre_id=str(self.animal.pk), crias=[]))
        response = self.client.post('/api/v1/sync/batches/', {'operations': [weight, invalid]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.assertFalse(response.data['data']['is_complete'])
        self.assertEqual(response.data['data']['confirmed'], 1)
        self.assertEqual(response.data['data']['rejected'], 1)
        self.assertEqual(Medicion.objects.filter(animal=self.animal, type='WEIGHT').count(), 1)


@override_settings(ALLOWED_HOSTS=['testserver'])
class ReviewedRestrictedDeliveryTests(APITestCase):
    setUp = OfflineDispatchTests.setUp
    make_session = OfflineDispatchTests.make_session
    authorize = OfflineDispatchTests.authorize
    envelope = OfflineDispatchTests.envelope
    event = OfflineDispatchTests.event
    send = OfflineDispatchTests.send

    def test_revoked_capture_before_cutoff_receives_durable_private_acknowledgement(self):
        data = self.envelope('WEIGHT_CREATE', self.event(peso_kg=25))
        self.auth.revoked_at = self.auth.issued_at + timedelta(seconds=1)
        self.auth.save(update_fields=['revoked_at'])
        response = self.send(data)
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(set(response.data['data']), {'operation_id', 'status', 'received_at',
                                                      'restricted_channel', 'purge_local_copy'})
        self.assertTrue(response.data['data']['purge_local_copy'])
        self.assertNotIn(str(self.ranch.pk), str(response.data))
        self.assertFalse(Medicion.objects.filter(animal=self.animal, type='WEIGHT').exists())
        repeated = self.send(data)
        self.assertEqual(repeated.status_code, 200, repeated.data)
        self.assertEqual(repeated.data['data'], response.data['data'])

    def test_capture_after_cutoff_is_rejected_durably_without_applying_weight(self):
        data = self.envelope('WEIGHT_CREATE', self.event(peso_kg=25))
        self.auth.revoked_at = self.auth.issued_at + timedelta(seconds=1)
        self.auth.save(update_fields=['revoked_at'])
        captured = self.auth.server_reference_at + timedelta(seconds=2)
        data['capture_context'].update(declared_at=captured.isoformat(), monotonic_elapsed_ms=2000)
        response = self.send(data)
        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.data['meta']['receipt']['status'], 'REJECTED')
        self.assertFalse(Medicion.objects.filter(animal=self.animal, type='WEIGHT').exists())
        self.assertEqual(Operacion.objects.get(author=self.user, operation_id=data['operation_id']).status, 'REJECTED')

    def test_global_suspension_cannot_deliver_or_inspect_receipts(self):
        data = self.envelope('WEIGHT_CREATE', self.event(peso_kg=25))
        self.user.status, self.user.is_active = 'SUSPENDED', False
        self.user.save(update_fields=['status', 'is_active'])
        response = self.send(data)
        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.data['error']['code'], 'GLOBAL_SUSPENSION_REQUIRES_SUPPORT')
        self.assertFalse(Operacion.objects.filter(author=self.user).exists())
