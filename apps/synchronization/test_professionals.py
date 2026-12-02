from datetime import timedelta
from uuid import uuid4

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.access_policy import PermissionCode as P
from apps.accounts.credentials import ProfessionalAccreditation
from apps.core.models import Afiliacion, Association, Vinculo, TreatmentBatch
from apps.core.test_integrated_domains import seed_owner
from apps.health.models import HealthApplication
from .models import AutorizacionOffline, Operacion
from . import test_dispatch as fixtures


@override_settings(ALLOWED_HOSTS=['testserver'])
class ProfessionalOfflineTests(APITestCase):
    make_session = fixtures.OfflineDispatchTests.make_session
    authorize = fixtures.OfflineDispatchTests.authorize
    envelope = fixtures.OfflineDispatchTests.envelope
    event = fixtures.OfflineDispatchTests.event
    treatment = fixtures.OfflineDispatchTests.treatment
    send = fixtures.OfflineDispatchTests.send

    def setUp(self):
        fixtures.OfflineDispatchTests.setUp(self)
        self.link.profile = 'PRIVATE_VET'
        self.link.permissions = [P.RANCH_READ.value, P.HEALTH_READ.value, P.HEALTH_CAPTURE.value,
                                 P.HEALTH_VALIDATE_CLINICAL.value]
        self.link.save(update_fields=['profile', 'permissions'])

    def accredit(self, **overrides):
        values = {'user': self.user, 'ranch': self.ranch, 'verified_by': self.other,
            'reference': 'Synthetic verified professional', 'valid_from': timezone.now()-timedelta(days=1)}
        values.update(overrides)
        return ProfessionalAccreditation.objects.create(**values)

    def request_authorization(self):
        return self.client.post('/api/v1/sync/authorization/', {
            'device_id': str(self.session.device_id), 'ranch_ids': [str(self.ranch.pk)],
            'sections': ['HEALTH']}, format='json')

    def test_accredited_private_vet_can_authorize_and_apply_factual_capture(self):
        self.accredit()
        self.auth = self.authorize()
        self.assertIn(P.HEALTH_CAPTURE.value, self.auth.effective_permissions[str(self.ranch.pk)])
        data = self.envelope('TREATMENT_CREATE', self.treatment())
        result = self.send(data)
        self.assertEqual(result.status_code, 201, result.data)
        self.assertEqual(result.data['data']['status'], 'CONFIRMED')
        self.assertIsNotNone(result.data['data']['resource_id'])
        self.assertIsNone(HealthApplication.objects.get().withdrawal_verified_by_id)
        self.assertEqual(self.send(data).status_code, 201)
        self.assertEqual(HealthApplication.objects.count(), 1)

    def test_missing_inactive_expired_future_or_foreign_accreditation_does_not_grant(self):
        before = AutorizacionOffline.objects.count()
        self.assertEqual(self.request_authorization().status_code, 403)
        _, foreign = seed_owner()
        for state in ({'active': False}, {'valid_until': timezone.now()-timedelta(minutes=1)},
                      {'valid_from': timezone.now()+timedelta(days=1)}, {'ranch': foreign}):
            with self.subTest(state=state):
                self.accredit(**state)
                response = self.request_authorization()
                self.assertEqual(response.status_code, 403, response.data)
                self.assertEqual(AutorizacionOffline.objects.count(), before)

    def test_accreditation_never_grants_capture_permission_by_itself(self):
        self.accredit()
        self.link.permissions = [P.RANCH_READ.value, P.HEALTH_READ.value]
        self.link.save(update_fields=['permissions'])
        self.auth = self.authorize()
        self.assertNotIn(P.HEALTH_CAPTURE.value, self.auth.effective_permissions[str(self.ranch.pk)])
        data = self.envelope('TREATMENT_CREATE', self.treatment())
        response = self.send(data)
        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(HealthApplication.objects.exists())
        self.assertFalse(Operacion.objects.filter(operation_id=data['operation_id']).exists())

    def test_revoked_accreditation_prevents_application_and_redacts_existing_receipt(self):
        accreditation = self.accredit()
        self.auth = self.authorize()
        data = self.envelope('TREATMENT_CREATE', self.treatment())
        first = self.send(data)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertIsNotNone(first.data['data']['resource_id'])
        accreditation.active = False
        accreditation.save(update_fields=['active'])
        self.assertEqual(self.request_authorization().status_code, 403)
        replay = self.send(data)
        lookup = self.client.get(f"/api/v1/sync/operations/{data['operation_id']}/")
        self.assertEqual((replay.status_code, lookup.status_code), (201, 200))
        for result in (replay, lookup):
            self.assertNotIn('result', result.data['data'])
            self.assertNotIn('resource_id', result.data['data'])
            self.assertTrue(result.data['data']['purge_local_copy'])
        data['operation_id'] = str(uuid4())
        review = self.send(data)
        self.assertEqual(review.status_code, 202, review.data)
        self.assertEqual(review.data['data']['status'], 'UNDER_REVIEW')
        self.assertTrue(review.data['data']['purge_local_copy'])
        self.assertEqual(HealthApplication.objects.count(), 1)

    def test_accreditation_expiration_signals_purge_on_receipt_recovery(self):
        accreditation = self.accredit()
        self.auth = self.authorize()
        data = self.envelope('TREATMENT_CREATE', self.treatment())
        first = self.send(data)
        self.assertEqual(first.status_code, 201, first.data)
        self.assertNotIn('purge_local_copy', first.data['data'])

        accreditation.valid_until = self.auth.issued_at
        accreditation.save(update_fields=['valid_until'])
        replay = self.send(data)
        lookup = self.client.get(f"/api/v1/sync/operations/{data['operation_id']}/")
        self.assertEqual((replay.status_code, lookup.status_code), (201, 200))
        for result in (replay, lookup):
            self.assertEqual(set(result.data['data']), {
                'operation_id', 'status', 'received_at', 'restricted_channel', 'purge_local_copy',
            })
            self.assertTrue(result.data['data']['purge_local_copy'])
        self.assertEqual(HealthApplication.objects.count(), 1)

    def test_association_vet_requires_active_affiliation_and_professional_accreditation(self):
        self.link.profile = 'ASSOCIATION_VET'
        self.link.save(update_fields=['profile'])
        association = Association.objects.create(name='Synthetic veterinary association')
        institutional = Vinculo.objects.create(user=self.user, scope_type='ASSOCIATION', association=association,
            profile='ASSOCIATION_VET', permissions=self.link.permissions,
            valid_from=timezone.now()-timedelta(days=1))
        institutional.delegated_ranches.add(self.ranch)
        affiliation = Afiliacion.objects.create(ranch=self.ranch, association=association, status='ACTIVE',
            shared_sections=['HEALTH'], terms_version='1.0', requested_by=self.other,
            requested_at=timezone.now()-timedelta(days=1), active_from=timezone.now()-timedelta(days=1))
        self.accredit()
        self.auth = self.authorize()
        first = self.send(self.envelope('TREATMENT_CREATE', self.treatment()))
        self.assertEqual(first.status_code, 201, first.data)
        affiliation.status, affiliation.ended_at = 'ENDED', timezone.now()
        affiliation.save(update_fields=['status', 'ended_at'])
        self.assertEqual(self.request_authorization().status_code, 403)
        reference = affiliation.ended_at - timedelta(seconds=1)
        AutorizacionOffline.objects.filter(pk=self.auth.pk).update(
            issued_at=reference, server_reference_at=reference)
        self.auth.refresh_from_db()
        data = self.envelope('TREATMENT_CREATE', self.treatment())
        data['capture_context']['declared_at'] = (reference + timedelta(seconds=1)).isoformat()
        historical = self.send(data)
        self.assertEqual(historical.status_code, 202, historical.data)
        pending = Operacion.objects.get(operation_id=historical.data['data']['operation_id'])
        self.assertEqual(pending.temporal_review_reason, 'PERMISSION_CUTOFF_CROSSED')
        self.assertIsNotNone(pending.capture_window_start_at)
        self.assertIsNotNone(pending.capture_window_end_at)
        self.assertIsNone(pending.capture_contrastada_at)
        self.assertIsNone(pending.accepted_at)
        self.assertEqual(HealthApplication.objects.count(), 1)

    def test_offline_capture_cannot_confirm_professional_withdrawals(self):
        self.accredit()
        self.auth = self.authorize()
        values = self.treatment(retiro_carne_dias=3)
        single = self.envelope('TREATMENT_CREATE', values)
        batch = self.envelope('TREATMENT_BATCH_CREATE', {**values, 'animal_ids': [str(self.animal.pk)]}, resource=False)
        for data in (single, batch):
            with self.subTest(kind=data['kind']):
                result = self.send(data)
                self.assertEqual(result.status_code, 400, result.data)
                self.assertFalse(Operacion.objects.filter(operation_id=data['operation_id']).exists())
        self.assertFalse(HealthApplication.objects.exists())
        self.assertFalse(TreatmentBatch.objects.exists())
        online = self.client.post(f'/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/treatments/',
            {'operation_id': single['operation_id'], **values}, format='json')
        self.assertEqual(online.status_code, 201, online.data)
        self.assertEqual(HealthApplication.objects.get().withdrawal_verified_by_id, self.user.pk)
        replay = self.send(single)
        self.assertEqual(replay.status_code, 201, replay.data)
        self.assertEqual(replay.data['data']['status'], 'CONFIRMED')
        self.assertEqual(HealthApplication.objects.count(), 1)
