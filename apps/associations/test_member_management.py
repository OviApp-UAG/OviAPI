"""Regresiones de aceptación API-014; ejecutar únicamente en la integración final."""
from datetime import timedelta
from uuid import uuid4
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.test import APIClient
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

    def test_sender_can_resend_expired_invitation_then_cancel_idempotently(self):
        body, _ = self.invitation()
        invitation = InstitutionalInvitation.objects.get(pk=body['id'])
        invitation.expires_at = timezone.now() - timedelta(seconds=1)
        invitation.save(update_fields=['expires_at'])
        url = f'/api/v1/associations/{self.association.pk}/member-invitations/{invitation.pk}/'
        client = APIClient()
        client.force_authenticate(user=self.admin)
        page = client.get(f'/api/v1/associations/{self.association.pk}/member-invitations/')
        self.assertEqual(page.status_code, 200, page.content)
        self.assertEqual([(row['id'], row['status']) for row in page.json()['data']], [(str(invitation.pk), 'EXPIRED')])
        resent = client.post(url + 'resend/', {'operation_id': str(uuid4()), 'base_version': 1}, format='json')
        self.assertEqual(resent.status_code, 200, resent.content)
        self.assertEqual(resent.json()['data']['status'], 'PENDING')
        self.assertNotIn('telefono', resent.json()['data'])
        values = {'operation_id': str(uuid4()), 'base_version': 2, 'motivo': 'El emisor retiró la invitación.'}
        first = client.post(url + 'cancel/', values, format='json')
        retry = client.post(url + 'cancel/', values, format='json')
        self.assertEqual((first.status_code, retry.status_code), (200, 200), first.content)
        self.assertEqual(first.json()['data']['status'], 'CANCELLED')
        self.assertEqual(first.json()['meta']['receipt'], retry.json()['meta']['receipt'])
        with self.assertRaises(NotFound):
            change_invitation(self.recipient, invitation.pk, {'operation_id': uuid4(), 'base_version': 3}, 'ACCEPT')

    def test_new_contact_cannot_accept_an_invitation_for_someone_else(self):
        body, _ = self.invitation()
        stranger = get_user_model().objects.create_user(email='other-institution@example.test',
            phone='+12025550147', phone_verified=True)
        with self.assertRaises(NotFound):
            change_invitation(stranger, body['id'], {'operation_id': uuid4(), 'base_version': 1}, 'ACCEPT')

    def test_reassigned_phone_does_not_inherit_resolved_invitation(self):
        body, _ = self.invitation()
        values = {'operation_id': uuid4(), 'base_version': 1}
        _, original = change_invitation(self.recipient, body['id'], values, 'ACCEPT')
        phone = self.recipient.phone
        get_user_model().objects.filter(pk=self.recipient.pk).update(phone='+12025550147')
        self.recipient.refresh_from_db()
        holder = get_user_model().objects.create_user(email='later-holder@example.test', phone=phone, phone_verified=True)
        client = APIClient()
        for user, expected in ((self.recipient, {str(body['id'])}), (holder, set())):
            client.force_authenticate(user=user)
            result = client.get('/api/v1/invitations/')
            self.assertEqual(result.status_code, 200, result.content)
            self.assertEqual({row['id'] for row in result.json()['data']}, expected)
        with self.assertRaises(NotFound):
            change_invitation(holder, body['id'], values, 'ACCEPT')
        _, replay = change_invitation(self.recipient, body['id'], values, 'ACCEPT')
        self.assertEqual(replay.pk, original.pk)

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

    def test_assignment_cannot_extend_permissions_no_longer_held_by_delegator(self):
        invitation, _ = self.invitation()
        accepted, _ = change_invitation(self.recipient, invitation['id'],
            {'operation_id': uuid4(), 'base_version': 1}, 'ACCEPT')
        member = Vinculo.objects.get(pk=accepted['membership']['id'])
        other_ranch = Ranch.objects.create(name='Otro rancho QA', country='MX', state='Jalisco', municipality='QA',
            locality='QA', descriptive_location='QA', official_owner=self.admin)
        Afiliacion.objects.create(ranch=other_ranch, association=self.association, status='ACTIVE',
            terms_version='qa-v1', requested_by=self.admin, requested_at=timezone.now(), active_from=timezone.now())
        self.link.permissions.remove('correction.resolve')
        self.link.save(update_fields=['permissions'])
        values = {'operation_id': uuid4(), 'base_version': 1, 'motivo': 'Actualizar ámbito del miembro'}

        with self.assertRaises(PermissionDenied):
            edit_member(self.admin, self.association.pk, member.pk,
                {**values, 'ranch_ids': [self.ranch.pk, other_ranch.pk]}, 'ASSIGN')
        self.assertEqual(set(member.delegated_ranches.all()), {self.ranch})

        edit_member(self.admin, self.association.pk, member.pk, {**values, 'ranch_ids': []}, 'ASSIGN')
        self.assertFalse(member.delegated_ranches.exists())
