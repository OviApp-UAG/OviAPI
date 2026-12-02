"""Domain outcomes for the reviewed sync implementation; not executed in review."""
from datetime import timedelta
from uuid import uuid4

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.animals.models import Corral, Medicion
from apps.animals.capture_models import CorralAssignment
from apps.auditing.services import ambito_rancho, registrar_auditoria
from apps.ranches.models import Ranch, Vinculo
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

    def test_conflict_list_can_be_scoped_before_paginating(self):
        visible_other = Ranch.objects.create(name='Otro rancho autorizado', country='MX', state='Jalisco',
            municipality='QA', locality='QA', descriptive_location='Ensayo', official_owner=self.user)
        private_other = Ranch.objects.create(name='Rancho ajeno', country='MX', state='Jalisco',
            municipality='QA', locality='QA', descriptive_location='Ensayo', official_owner=self.other)
        Vinculo.objects.create(user=self.user, ranch=visible_other, scope_type='RANCH', profile='OWNER',
            valid_from=timezone.now() - timedelta(days=1), permissions=['animal.read'])
        for ranch in (self.ranch, visible_other, private_other):
            Operacion.objects.create(author=self.other, ranch=ranch, operation_id=uuid4(), kind='CORRAL_ASSIGNMENT',
                normalized_fingerprint='f' * 64, status='CONFLICT', received_at=self.auth.issued_at, response_data={})

        path = '/api/v1/sync/conflicts/'
        scoped = self.client.get(path, {'ranch_id': str(self.ranch.pk), 'page_size': 1})
        self.assertEqual(scoped.status_code, 200, scoped.data)
        self.assertEqual([item['ranch_id'] for item in scoped.data['data']], [str(self.ranch.pk)])
        self.assertEqual(scoped.data['meta']['pagination']['total_items'], 1)
        legacy = self.client.get(path)
        self.assertEqual({item['ranch_id'] for item in legacy.data['data']}, {str(self.ranch.pk), str(visible_other.pk)})
        self.assertEqual(self.client.get(path, {'ranch_id': str(private_other.pk)}).data['data'], [])
        self.assertEqual(self.client.get(path, {'ranch_id': 'incorrecto'}).status_code, 400)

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
        resolution = Operacion.objects.get(author=self.user, operation_id=values['operation_id'])
        self.assertEqual(resolution.queue_links, {'supersedes_operation_id': data['operation_id']})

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

    def test_out_of_order_dependency_waits_then_replays_without_duplicate(self):
        first = self.envelope('WEIGHT_CREATE', self.event(peso_kg=25))
        second = self.envelope('WEIGHT_CREATE', self.event(peso_kg=26))
        second['depends_on_operation_ids'] = [first['operation_id']]
        response = self.client.post('/api/v1/sync/batches/', {'operations': [second, first]}, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        result = response.data['data']
        self.assertEqual([row['status'] for row in result['results']], ['WAITING', 'CONFIRMED'])
        self.assertEqual(result['waiting'], 1)
        self.assertFalse(result['is_complete'])
        self.assertFalse(Operacion.objects.filter(author=self.user, operation_id=second['operation_id']).exists())
        self.assertEqual(self.send(second).status_code, 201)
        self.assertEqual(self.send(second).status_code, 201)
        changed = self.send({**second, 'depends_on_operation_ids': []})
        self.assertEqual(changed.status_code, 409, changed.data)
        self.assertEqual(changed.data['error']['code'], 'IDEMPOTENCY_CONFLICT')
        self.assertEqual(Medicion.objects.filter(animal=self.animal, type='WEIGHT').count(), 2)

    def test_rejected_dependency_has_durable_rejection_and_correction_has_new_identity(self):
        previous = Operacion.objects.create(author=self.user, ranch=self.ranch,
            device_id=self.session.device_id, operation_id=uuid4(), kind='WEIGHT_CREATE',
            normalized_fingerprint='f'*64, status='REJECTED', received_at=self.auth.issued_at)
        original = self.envelope('WEIGHT_CREATE', self.event(peso_kg=25))
        original['depends_on_operation_ids'] = [str(previous.operation_id)]
        rejected = self.send(original)
        self.assertEqual(rejected.status_code, 400, rejected.data)
        self.assertEqual(rejected.data['meta']['receipt']['status'], 'REJECTED')
        self.assertEqual(self.send(original).data['meta']['receipt'], rejected.data['meta']['receipt'])
        correction = self.envelope('WEIGHT_CREATE', self.event(peso_kg=26))
        correction['supersedes_operation_id'] = original['operation_id']
        self.assertEqual(self.send(correction).status_code, 201)
        self.assertEqual(self.send(correction).status_code, 201)
        self.assertEqual(Operacion.objects.get(operation_id=correction['operation_id']).queue_links,
                         {'supersedes_operation_id': original['operation_id']})
        self.assertEqual(Operacion.objects.get(operation_id=original['operation_id']).status, 'REJECTED')
        self.assertEqual(Medicion.objects.filter(animal=self.animal, type='WEIGHT').count(), 1)

    def test_foreign_predecessor_is_indistinguishable_from_unknown(self):
        previous = Operacion.objects.create(author=self.other, ranch=self.ranch, operation_id=uuid4(),
            kind='WEIGHT_CREATE', normalized_fingerprint='a'*64, status='CONFIRMED',
            received_at=self.auth.issued_at, response_data={})
        capture = self.envelope('WEIGHT_CREATE', self.event(peso_kg=25))
        for key in (previous.operation_id, uuid4()):
            response = self.send({**capture, 'depends_on_operation_ids': [str(key)]})
            self.assertEqual(response.status_code, 409, response.data)
            self.assertEqual(response.data['error']['code'], 'STATE_CONFLICT')
            self.assertNotIn('receipt', response.data['meta'])
        self.assertFalse(Operacion.objects.filter(author=self.user).exists())

    def test_pending_photo_preserves_applied_animal_dependency_but_not_file_dependency(self):
        self.animal.registry_status = 'EVIDENCE_PENDING'
        self.animal.save(update_fields=['registry_status'])
        capture = self.envelope('WEIGHT_CREATE', self.event(peso_kg=25))
        for kind, status, expected in (('FILE_UPLOAD', 'RECEIVED', 409),
                                       ('ANIMAL_PURCHASE', 'EVIDENCE_PENDING', 201)):
            previous = Operacion.objects.create(author=self.user, ranch=self.ranch, operation_id=uuid4(),
                kind=kind, resource_id=self.animal.pk, normalized_fingerprint='a'*64,
                status=status, received_at=self.auth.issued_at, response_data={})
            result = self.send({**capture, 'depends_on_operation_ids': [str(previous.operation_id)]})
            self.assertEqual(result.status_code, expected, result.data)
        self.assertEqual(Medicion.objects.filter(animal=self.animal, type='WEIGHT').count(), 1)


@override_settings(ALLOWED_HOSTS=['testserver'])
class ReviewedRestrictedDeliveryTests(APITestCase):
    setUp = OfflineDispatchTests.setUp
    make_session = OfflineDispatchTests.make_session
    authorize = OfflineDispatchTests.authorize
    envelope = OfflineDispatchTests.envelope
    event = OfflineDispatchTests.event
    send = OfflineDispatchTests.send

    def test_historical_replay_with_another_authorization_returns_only_private_receipt(self):
        current = self.envelope('WEIGHT_CREATE', self.event(peso_kg=25))
        self.assertEqual(self.send(current).status_code, 201)
        other_auth = self.authorize()
        other_auth.revoked_at = timezone.now()
        other_auth.save(update_fields=['revoked_at'])
        result = self.send({**current, 'authorization_id': str(other_auth.pk)})
        self.assertEqual(result.status_code, 201, result.data)
        self.assertTrue(result.data['data']['restricted_channel'])
        self.assertNotIn('resource_id', result.data['data'])
        self.assertEqual(Medicion.objects.filter(animal=self.animal, type='WEIGHT').count(), 1)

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
        self.assertEqual(repeated.status_code, 202, repeated.data)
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

    def test_restricted_intake_does_not_disclose_whether_resource_exists(self):
        existing = self.envelope('WEIGHT_CREATE', self.event(peso_kg=25))
        unknown = {**existing, 'operation_id': str(uuid4()), 'resource_id': str(uuid4())}
        self.link.status = 'REVOKED'
        self.link.valid_until = timezone.now()
        self.link.save(update_fields=['status', 'valid_until'])
        for data in (existing, unknown):
            response = self.send(data)
            self.assertEqual(response.status_code, 202, response.data)
            self.assertEqual(response.data['data']['status'], 'UNDER_REVIEW')
            self.assertTrue(response.data['data']['purge_local_copy'])
            self.assertNotIn('resource_id', response.data['data'])
        self.assertFalse(Medicion.objects.filter(animal=self.animal, type='WEIGHT').exists())

    def test_global_suspension_cannot_deliver_or_inspect_receipts(self):
        data = self.envelope('WEIGHT_CREATE', self.event(peso_kg=25))
        self.user.status, self.user.is_active = 'SUSPENDED', False
        self.user.save(update_fields=['status', 'is_active'])
        response = self.send(data)
        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.data['error']['code'], 'GLOBAL_SUSPENSION_REQUIRES_SUPPORT')
        self.assertFalse(Operacion.objects.filter(author=self.user).exists())
