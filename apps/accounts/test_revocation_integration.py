"""Real JWT/session, API-009 grants, HTTP receipts and API-055 atomic audit."""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.db import close_old_connections, connection, connections
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.auditing.models import Auditoria
from apps.core.test_integrated_domains import seed_owner
from apps.ranches.models import Vinculo
from apps.synchronization.models import Operacion
from .models import SesionDispositivo, User
from .revocation_adapters import RanchRevocationContext
from .sensitive_action_policy import ActingIdentity, Scope, ScopeKind, SensitiveAction, SensitiveOperation
from .test_helpers import authenticate_client


class RevocationFixtures:
    def setUp(self):
        if connection.vendor != 'postgresql':
            self.skipTest('La integración de revocaciones requiere PostgreSQL.')
        self.owner, self.ranch = seed_owner()
        self.worker = User.objects.create_user(phone='+13125550143', phone_verified=True)
        self.target = Vinculo.objects.create(
            user=self.worker, ranch=self.ranch, scope_type='RANCH', profile='WORKER',
            permissions=['ranch.read'], valid_from=timezone.now()-timedelta(days=1),
        )
        self.client = APIClient()
        self.session = authenticate_client(self.client, self.owner)
        self.url = f'/api/v1/ranches/{self.ranch.pk}/members/{self.target.pk}/revoke/'
        self.body = {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Finalizó la colaboración de prueba.'}

    def post(self, body=None):
        return self.client.post(self.url, body or self.body, format='json')


class RevocationIntegrationTests(RevocationFixtures, TestCase):
    def test_real_session_revokes_worker_and_links_one_receipt_to_one_audit(self):
        response = self.post()
        self.assertEqual(response.status_code, 200, response.content)
        self.target.refresh_from_db()
        self.worker.refresh_from_db()
        operation = Operacion.objects.get(operation_id=self.body['operation_id'])
        audit = Auditoria.objects.get(resource_id=self.target.pk, action='REVOKE')
        self.assertEqual((self.target.status, self.target.version), ('REVOKED', 2))
        self.assertEqual(operation.response_data, response.json()['data'])
        self.assertEqual(audit.operation_id, operation.pk)
        self.assertEqual(str(audit.request_id), response.json()['meta']['request_id'])
        self.assertEqual(self.worker.status, 'ACTIVE')
        self.assertEqual(self.ranch.official_owner_id, self.owner.pk)

    def test_equal_retry_replays_and_modified_retry_conflicts(self):
        first = self.post()
        replay = self.post()
        self.assertEqual((first.status_code, replay.status_code), (200, 200))
        self.assertEqual(first.json()['data'], replay.json()['data'])
        changed = self.post({**self.body, 'motivo': 'Otro motivo diferente para el mismo identificador.'})
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(Operacion.objects.count(), 1)
        self.assertEqual(Auditoria.objects.filter(action='REVOKE').count(), 1)

    def test_stale_version_leaves_membership_and_operation_untouched(self):
        response = self.post({**self.body, 'base_version': 2})
        self.assertEqual(response.status_code, 409, response.content)
        self.target.refresh_from_db()
        self.assertEqual((self.target.status, self.target.version), ('ACTIVE', 1))
        self.assertFalse(Operacion.objects.exists())

    def test_permission_for_the_target_profile_is_required(self):
        Vinculo.objects.filter(user=self.owner, ranch=self.ranch).update(permissions=['ranch.read', 'vinculo.manage_vets'])
        response = self.post()
        self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(Operacion.objects.exists())

    def test_worker_cannot_escalate_management_permissions(self):
        self.target.permissions = ['ranch.read', 'vinculo.manage_workers']
        self.target.save(update_fields=['permissions'])
        authenticate_client(self.client, self.worker)
        response = self.post()
        self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(Operacion.objects.exists())

    def test_other_ranch_target_is_hidden(self):
        _, other = seed_owner()
        response = self.client.post(
            f'/api/v1/ranches/{other.pk}/members/{self.target.pk}/revoke/', self.body, format='json',
        )
        self.assertEqual(response.status_code, 404)

    def test_revoked_and_idle_sessions_cannot_mutate(self):
        SesionDispositivo.objects.filter(pk=self.session.pk).update(status='REVOKED')
        self.assertEqual(self.post().status_code, 401)
        session = authenticate_client(self.client, self.owner)
        SesionDispositivo.objects.filter(pk=session.pk).update(
            client_type='WEB', last_user_activity_at=timezone.now()-timedelta(minutes=31),
        )
        self.assertEqual(self.post().status_code, 401)
        self.assertFalse(Operacion.objects.exists())

    def test_context_rejects_an_identity_from_another_session(self):
        context = RanchRevocationContext(SimpleNamespace(user=self.owner, auth=self.session), link_id=self.target.pk)
        identity = ActingIdentity(self.owner.public_id, uuid4())
        self.assertIsNone(context.user_pk_for(identity))
        self.assertFalse(context.can_manage_members(identity, self.ranch.pk))
        real = ActingIdentity(self.owner.public_id, self.session.pk)
        self.assertEqual(context.user_pk_for(real), self.owner.pk)
        self.assertTrue(context.can_manage_members(real, self.ranch.pk))

    def test_vet_revocation_uses_vet_permission(self):
        self.target.profile = 'PRIVATE_VET'
        self.target.save(update_fields=['profile'])
        Vinculo.objects.filter(user=self.owner, ranch=self.ranch).update(permissions=['ranch.read', 'vinculo.manage_workers'])
        self.assertEqual(self.post().status_code, 403)
        Vinculo.objects.filter(user=self.owner, ranch=self.ranch).update(permissions=['ranch.read', 'vinculo.manage_vets'])
        response = self.post()
        self.assertEqual(response.status_code, 200, response.content)

    def test_coowner_requires_mfa_and_target_bound_grant(self):
        self.target.profile = 'OWNER'
        self.target.save(update_fields=['profile'])
        SesionDispositivo.objects.filter(pk=self.session.pk).update(reauthenticated_at=timezone.now())
        context = RanchRevocationContext(SimpleNamespace(user=self.owner, auth=self.session), link_id=self.target.pk)
        identity = ActingIdentity(self.owner.public_id, self.session.pk)
        operation = SensitiveOperation(SensitiveAction.CHANGE_OWNER, Scope(ScopeKind.RANCH, self.ranch.pk), self.target.pk)
        self.assertIsNotNone(context.grant_for(identity, operation))
        foreign = SensitiveOperation(SensitiveAction.CHANGE_OWNER, operation.scope, uuid4())
        self.assertIsNone(context.grant_for(identity, foreign))
        # A recent password never manufactures an independent TOTP factor.
        response = self.post()
        self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(Operacion.objects.exists())

    def test_official_owner_cannot_be_removed(self):
        link = Vinculo.objects.get(user=self.owner, ranch=self.ranch)
        response = self.client.post(
            f'/api/v1/ranches/{self.ranch.pk}/members/{link.pk}/revoke/', self.body, format='json',
        )
        self.assertEqual(response.status_code, 409)
        link.refresh_from_db()
        self.assertEqual(link.status, 'ACTIVE')

    def test_audit_failure_rolls_back_both_mutation_and_receipt(self):
        with patch('apps.accounts.account_lifecycle.registrar_auditoria', side_effect=RuntimeError('audit unavailable')):
            with self.assertRaises(RuntimeError):
                self.post()
        self.target.refresh_from_db()
        self.assertEqual((self.target.status, self.target.version), ('ACTIVE', 1))
        self.assertFalse(Operacion.objects.exists())
        self.assertFalse(Auditoria.objects.exists())

    @override_settings(CONTACT_VERIFICATION_REQUIRED=False)
    def test_demo_contact_setting_does_not_disable_membership_authorization(self):
        User.objects.filter(pk=self.owner.pk).update(phone_verified=False, email_verified=False)
        response = self.post()
        self.assertEqual(response.status_code, 200, response.content)
        self.owner.refresh_from_db()
        self.assertFalse(self.owner.phone_verified)


class ConcurrentRevocationIntegrationTests(RevocationFixtures, TransactionTestCase):
    def race(self, same_operation):
        barrier = Barrier(2)
        clients = [APIClient(), APIClient()]
        for client in clients:
            authenticate_client(client, self.owner)

        def revoke(client):
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '15s'")
                barrier.wait(timeout=10)
                body = self.body if same_operation else {**self.body, 'operation_id': str(uuid4())}
                response = client.post(self.url, body, format='json')
                return response.status_code, response.json()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(revoke, clients))
        self.assertEqual(Operacion.objects.count(), 1)
        self.assertEqual(Auditoria.objects.filter(action='REVOKE').count(), 1)
        return results

    def test_concurrent_same_operation_replays_one_revocation(self):
        results = self.race(True)
        self.assertEqual([status for status, _ in results], [200, 200])
        self.assertEqual(results[0][1]['data'], results[1][1]['data'])

    def test_concurrent_versions_allow_only_one_mutation(self):
        results = self.race(False)
        self.assertEqual(sorted(status for status, _ in results), [200, 409])
