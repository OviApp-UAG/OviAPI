"""Regresiones de aceptación API-014; ejecutar únicamente en la integración final."""
from datetime import timedelta
from uuid import uuid4
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied
from apps.accounts.access_policy import PROFILE_CATALOG
from apps.ranches.models import Ranch, Vinculo
from apps.synchronization.models import Operacion
from .models import Association, Afiliacion
from .member_models import InstitutionalInvitation
from .members import invite, change_invitation, edit_member


class InstitutionalMemberManagementTests(TestCase):
    def setUp(self):
        self.admin = get_user_model().objects.create_user(email='admin-institution@example.test')
        self.recipient = get_user_model().objects.create_user(email='recipient-institution@example.test',
            phone='+12025550146', phone_verified=True)
        self.association = Association.objects.create(name='Institutional QA')
        self.link = Vinculo.objects.create(user=self.admin, scope_type='ASSOCIATION',
            association=self.association, profile='ASSOCIATION_ADMIN', profile_version='1.1',
            permissions=sorted(p.value for p in PROFILE_CATALOG['1.1']['ASSOCIATION_ADMIN'].max_permissions),
            valid_from=timezone.now() - timedelta(days=1))
        self.ranch = Ranch.objects.create(name='QA', country='MX', state='Jalisco', municipality='QA',
            locality='QA', descriptive_location='QA', official_owner=self.admin)
        Afiliacion.objects.create(ranch=self.ranch, association=self.association, status='ACTIVE',
            terms_version='qa-v1', requested_by=self.admin, requested_at=timezone.now(), active_from=timezone.now())

    def invitation(self):
        return invite(self.admin, self.association.pk, {'operation_id': uuid4(),
            'telefono': self.recipient.phone, 'profile': 'EVALUATOR_TECH', 'ranch_ids': [self.ranch.pk]})

    def test_invitation_is_internal_and_acceptance_never_creates_a_ranch_membership(self):
        body, op = self.invitation()
        self.assertFalse(Vinculo.objects.filter(user=self.recipient).exists())
        self.assertNotIn('telefono', body)
        self.assertEqual(op.association_id, self.association.pk)
        self.assertIsNone(op.ranch_id)
        accepted, receipt = change_invitation(self.recipient, body['id'],
            {'operation_id': uuid4(), 'base_version': 1}, 'ACCEPT')
        member = Vinculo.objects.get(pk=accepted['membership']['id'])
        self.assertEqual(member.scope_type, 'ASSOCIATION')
        self.assertEqual(set(member.delegated_ranches.all()), {self.ranch})
        self.assertFalse(Vinculo.objects.filter(user=self.recipient, scope_type='RANCH').exists())
        self.assertEqual(receipt.status, 'CONFIRMED')

    def test_acceptance_rechecks_sender_permissions(self):
        body, _ = self.invitation()
        self.link.permissions.remove('correction.resolve')
        self.link.save()
        with self.assertRaises(PermissionDenied):
            change_invitation(self.recipient, body['id'], {'operation_id': uuid4(), 'base_version': 1}, 'ACCEPT')
        self.assertFalse(Vinculo.objects.filter(user=self.recipient).exists())
        self.assertEqual(InstitutionalInvitation.objects.get(pk=body['id']).status, 'PENDING')

    def test_new_contact_cannot_accept_an_invitation_for_someone_else(self):
        body, _ = self.invitation()
        stranger = get_user_model().objects.create_user(email='other-institution@example.test',
            phone='+12025550147', phone_verified=True)
        with self.assertRaises(NotFound):
            change_invitation(stranger, body['id'], {'operation_id': uuid4(), 'base_version': 1}, 'ACCEPT')

    def test_assignments_cannot_include_an_unaffiliated_ranch_and_revocation_is_replayable(self):
        body, _ = self.invitation()
        accepted, _ = change_invitation(self.recipient, body['id'],
            {'operation_id': uuid4(), 'base_version': 1}, 'ACCEPT')
        member_id = accepted['membership']['id']
        with self.assertRaises(NotFound):
            edit_member(self.admin, self.association.pk, member_id,
                {'operation_id': uuid4(), 'base_version': 1, 'motivo': 'Asignación fuera del ámbito',
                 'ranch_ids': [uuid4()]}, 'ASSIGN')
        values = {'operation_id': uuid4(), 'base_version': 1, 'motivo': 'Retiro institucional solicitado'}
        result, op = edit_member(self.admin, self.association.pk, member_id, values, 'REVOKE')
        replay, replay_op = edit_member(self.admin, self.association.pk, member_id, values, 'REVOKE')
        self.assertEqual(result, replay)
        self.assertEqual(op.pk, replay_op.pk)
        self.assertEqual(Operacion.objects.filter(author=self.admin, operation_id=values['operation_id']).count(), 1)
        self.recipient.refresh_from_db()
        self.assertTrue(self.recipient.is_active)
