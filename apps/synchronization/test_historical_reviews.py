from datetime import datetime, timedelta
from unittest.mock import patch
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.test import override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.access_policy import PermissionCode as P, PROFILE_CATALOG
from apps.auditing.models import Auditoria
from apps.core.models import Afiliacion, Association, Gestacion, Medicion, Parto, Vinculo
from .models import Operacion
from . import test_dispatch as fixtures


@override_settings(ALLOWED_HOSTS=['testserver'])
class HistoricalReviewTests(APITestCase):
    setUp = fixtures.OfflineDispatchTests.setUp
    make_session = fixtures.OfflineDispatchTests.make_session
    authorize = fixtures.OfflineDispatchTests.authorize
    envelope = fixtures.OfflineDispatchTests.envelope
    event = fixtures.OfflineDispatchTests.event
    send = fixtures.OfflineDispatchTests.send

    def receive(self, data):
        self.link.status, self.link.valid_until = 'REVOKED', timezone.now()
        self.link.save(update_fields=['status', 'valid_until'])
        response = self.send(data)
        self.assertEqual(response.status_code, 202, response.data)
        return Operacion.objects.get(author=self.user, operation_id=data['operation_id'])

    def review_as_owner(self):
        link = Vinculo.objects.get(user=self.other, ranch=self.ranch)
        link.permissions = [p.value for p in PROFILE_CATALOG['1.0']['OWNER'].max_permissions]
        link.save(update_fields=['permissions'])
        _, token = self.make_session(self.other)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')

    def decision(self, operation, **overrides):
        values = {'operation_id': str(uuid4()), 'base_version': 1, 'decision': 'ADMIT',
            'reason': 'La autoridad contrastó la captura con el registro de campo.', **overrides}
        return self.client.post(f'/api/v1/sync/reviews/{operation.pk}/resolve/', values, format='json')

    def test_historical_weight_has_original_actor_and_responsible_and_resolver_audit(self):
        data = self.envelope('WEIGHT_CREATE', self.event(peso_kg=37))
        op = self.receive(data)
        self.assertIn(self.decision(op).status_code, (403, 404))
        self.review_as_owner()
        listed = self.client.get('/api/v1/sync/reviews/', {'ranch_id': str(self.ranch.pk)})
        self.assertEqual(listed.status_code, 200, listed.data)
        self.assertEqual([item['review_id'] for item in listed.data['data']], [str(op.pk)])
        decision_id = str(uuid4())
        first = self.decision(op, operation_id=decision_id)
        self.assertEqual(first.status_code, 200, first.data)
        self.assertEqual(first.data['data']['status'], 'CONFIRMED')
        self.assertEqual(self.decision(op, operation_id=decision_id).data['data'], first.data['data'])
        self.assertEqual(self.decision(op, operation_id=decision_id, decision='REJECT').status_code, 409)
        self.assertEqual(self.decision(op).status_code, 409)
        result = Medicion.objects.get(animal=self.animal, type='WEIGHT')
        self.assertEqual((result.created_by_id, result.responsible_id), (self.user.pk, self.user.pk))
        self.assertTrue(Auditoria.objects.filter(resource_id=op.pk, action='RESOLVE', actor=self.other).exists())
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.token}')
        replay = self.send(data)
        self.assertEqual(replay.status_code, 201, replay.data)
        self.assertTrue(replay.data['data']['restricted_channel'])
        self.assertNotIn('resource_id', replay.data['data'])
        self.link.refresh_from_db()
        self.assertEqual(self.link.status, 'REVOKED')

    def test_uncertain_capture_requires_verified_time_without_admitting_a_later_instant(self):
        data = self.envelope('WEIGHT_CREATE', self.event(peso_kg=30))
        data['capture_context']['server_reference_at'] = (self.auth.issued_at - timedelta(hours=1)).isoformat()
        op = self.receive(data)
        self.review_as_owner()
        self.assertEqual(self.decision(op).status_code, 400)
        self.assertEqual(self.decision(op, verified_capture_at=self.link.valid_until.isoformat()).status_code, 400)
        self.assertFalse(Medicion.objects.filter(animal=self.animal, type='WEIGHT').exists())
        accepted = self.decision(op, verified_capture_at=self.auth.issued_at.isoformat())
        self.assertEqual(accepted.status_code, 200, accepted.data)
        self.assertEqual(Medicion.objects.filter(animal=self.animal, type='WEIGHT').count(), 1)

    def test_reject_is_durable_and_unknown_resource_was_never_registered(self):
        data = {**self.envelope('WEIGHT_CREATE', self.event(peso_kg=31)), 'resource_id': str(uuid4())}
        op = self.receive(data)
        self.review_as_owner()
        self.assertEqual(self.decision(op, base_version=2).status_code, 409)
        self.assertEqual(self.decision(op).status_code, 404)
        self.assertEqual(self.decision(op, decision='REJECT').status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.token}')
        repeated = self.send(data)
        self.assertEqual(repeated.status_code, 400, repeated.data)
        self.assertEqual(repeated.data['meta']['receipt']['status'], 'REJECTED')
        self.assertFalse(Medicion.objects.filter(animal=self.animal, type='WEIGHT').exists())

    def test_manifest_is_immutable_and_birth_admission_is_atomic_and_attributed(self):
        child = {'client_ref': str(uuid4()), 'folio': 'HIST-1', 'sexo': 'FEMALE',
            'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO', 'condicion_nacimiento': 'LIVE',
            'peso_nacimiento_kg': 3.5, 'padre': {
                'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Se desconoce la filiación paterna.'}}
        data = self.envelope('BIRTH_CREATE', self.event(madre_id=str(self.animal.pk),
            motivo_sin_gestacion='Regularización sin gestación previa.', crias=[child]))
        item = {'file_id': str(uuid4()), 'sha256': 'b' * 64}
        data['declared_evidence'] = [item]
        op = self.receive(data)
        self.assertEqual(op.declared_evidence, [item])
        self.assertEqual(self.send({**data, 'declared_evidence': [{**item, 'sha256': 'c' * 64}]}).status_code, 409)
        self.assertEqual(self.send({**data, 'declared_evidence': [item, item]}).status_code, 400)
        self.review_as_owner()
        decision_id = str(uuid4())
        result = self.decision(op, operation_id=decision_id)
        self.assertEqual(result.status_code, 200, result.data)
        self.assertEqual(result.data['data']['status'], 'EVIDENCE_PENDING')
        self.assertEqual(self.decision(op, operation_id=decision_id).status_code, 200)
        birth = Parto.objects.get(mother=self.animal)
        self.assertEqual(birth.crias.count(), 1)
        self.assertEqual((birth.created_by_id, birth.responsible_id), (self.user.pk, self.user.pk))
        op.refresh_from_db()
        self.assertEqual(op.resource_id, birth.pk)

    def test_prior_capture_cannot_describe_a_future_event_or_original_account_under_suspension(self):
        data = self.envelope('WEIGHT_CREATE', self.event(
            fecha_efectiva=(self.day + timedelta(days=1)).isoformat(), peso_kg=30))
        op = self.receive(data)
        self.review_as_owner()
        self.assertEqual(self.decision(op).status_code, 400)
        self.user.status = 'SUSPENDED'
        self.user.save(update_fields=['status'])
        reply = self.decision(op)
        self.assertEqual(reply.data['error']['code'], 'GLOBAL_SUSPENSION_REQUIRES_SUPPORT')
        op.refresh_from_db()
        self.assertEqual(op.status, 'UNDER_REVIEW')

    def birth_capture(self, **extra):
        child = {'client_ref': str(uuid4()), 'folio': 'HIST-CUT', 'sexo': 'FEMALE',
            'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO', 'condicion_nacimiento': 'LIVE',
            'peso_nacimiento_kg': 3.5, 'padre': {
                'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Se desconoce la filiación paterna.'}}
        return self.envelope('BIRTH_CREATE', self.event(madre_id=str(self.animal.pk),
            motivo_sin_gestacion='Regularización sin gestación previa.', crias=[child], **extra))

    def test_birth_manifest_requires_offline_right_to_attach_and_birth_section(self):
        self.link.profile = 'WORKER'
        self.link.permissions = [P.BIRTH_CAPTURE.value, P.BIRTH_READ.value, P.RANCH_READ.value]
        self.link.save(update_fields=['profile', 'permissions'])
        self.auth = self.authorize()
        candidate = self.birth_capture()
        candidate['declared_evidence'] = [{'file_id': str(uuid4()), 'sha256': 'b' * 64}]
        response = self.send(candidate)
        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(Operacion.objects.filter(operation_id=candidate['operation_id']).exists())
        self.link.permissions.append(P.BIRTH_ATTACH_EVIDENCE.value)
        self.link.save(update_fields=['permissions'])
        limited = self.client.post('/api/v1/sync/authorization/', {
            'ranch_ids': [str(self.ranch.pk)], 'sections': ['INVENTORY'],
            'device_id': str(self.session.device_id)}, format='json')
        self.assertEqual(limited.status_code, 201, limited.data)
        self.assertNotIn(P.BIRTH_ATTACH_EVIDENCE.value, limited.data['data']['effective_permissions'][str(self.ranch.pk)])

    def test_affiliated_birth_with_pregnancy_uses_capture_month_and_keeps_uncertain_cutoff_in_review(self):
        association = Association.objects.create(name='Asociación de prueba')
        Afiliacion.objects.create(ranch=self.ranch, association=association, status='ACTIVE', shared_sections=[],
            terms_version='1.0', requested_by=self.other, requested_at=self.auth.issued_at - timedelta(days=1),
            active_from=self.auth.issued_at - timedelta(days=1))
        pregnancy = Gestacion.objects.create(mother=self.animal, ranch=self.ranch, status='CONFIRMED')
        data = self.birth_capture(gestacion_id=str(pregnancy.pk))
        op = self.receive(data)
        self.review_as_owner()
        next_month = (self.day.replace(day=28) + timedelta(days=4)).replace(day=1)
        with patch('apps.reproduction.births.ranch_today', return_value=next_month):
            answer = self.decision(op)
        self.assertEqual(answer.status_code, 200, answer.data)
        self.assertEqual(answer.data['data']['status'], 'EVIDENCE_PENDING')
        self.assertTrue(Parto.objects.filter(pregnancy=pregnancy).exists())
        from .validation import crosses_birth_cutoff
        midnight = datetime(2026, 12, 1, tzinfo=ZoneInfo(self.ranch.timezone))
        self.assertTrue(crosses_birth_cutoff('BIRTH_CREATE', self.ranch, (midnight-timedelta(seconds=1), midnight)))
