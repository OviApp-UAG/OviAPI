from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client

from apps.core.models import Auditoria, Operacion, Ranch, RanchOwnerInvitation, Vinculo


RANCHES = '/api/v1/ranches/'
INVITATIONS = '/api/v1/invitations/'
GRANTS = ['ranch.read', 'vinculo.invite_co_owner', 'vinculo.revoke_co_owner']


def ranch_values(**overrides):
    return {
        'nombre': 'Rancho sintético', 'pais': 'MX', 'estado': 'Jalisco', 'municipio': 'Municipio QA',
        'localidad': 'Localidad QA', 'ubicacion_descriptiva': 'Ubicación de prueba',
        'timezone': 'America/Mexico_City', 'upp': '00012',
        'direccion': 'Dirección privada', 'latitude': 20.4, 'longitude': -103.2, **overrides,
    }


class RanchLifecycleTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user = get_user_model()
        cls.official = user.objects.create_user(nombre='Responsable ficticio', phone='+12025550141', phone_verified=True)
        cls.partner = user.objects.create_user(nombre='Codueño ficticio', phone='+12025550142', phone_verified=True)
        cls.outsider = user.objects.create_user(nombre='Cuenta ajena', phone='+12025550143', phone_verified=True)

    def setUp(self):
        self.client = APIClient()
        authenticate_client(self.client, self.official)

    def post(self, url, status=200, **data):
        data.setdefault('operation_id', str(uuid4()))
        response = self.client.post(url, data, format='json')
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def create_ranch(self, **overrides):
        return self.post(RANCHES, 201, **ranch_values(**overrides))['data']

    def invite(self, ranch, phone=None, status=201, **data):
        values = {'telefono': phone or self.partner.phone, 'profile': 'OWNER', 'permissions': GRANTS, **data}
        return self.post(f'{RANCHES}{ranch["id"]}/invitations/', status, **values)

    def act(self, invitation, action='accept', status=200, **data):
        values = {'base_version': invitation['version'], **data}
        return self.post(f'{INVITATIONS}{invitation["id"]}/{action}/', status, **values)

    def test_create_independent_is_atomic_and_replay_returns_same_result(self):
        payload = ranch_values(operation_id=str(uuid4()))
        first = self.post(RANCHES, 201, **payload)
        second = self.post(RANCHES, 201, **payload)
        self.assertEqual(first['data'], second['data'])
        self.assertEqual(first['meta']['warnings'], [])
        self.assertIsNone(first['data']['affiliation'])
        self.assertEqual(first['data']['official_owner_id'], str(self.official.public_id))
        ranch = Ranch.objects.get()
        self.assertEqual(ranch.official_owner, self.official)
        self.assertEqual(Vinculo.objects.get(ranch=ranch).user, self.official)
        self.assertEqual(Auditoria.objects.filter(operation__operation_id=payload['operation_id']).count(), 2)
        changed = self.post(RANCHES, 409, **{**payload, 'nombre': 'Otra versión'})
        self.assertEqual(changed['error']['code'], 'IDEMPOTENCY_CONFLICT')

    def test_duplicate_warns_without_identifying_foreign_ranch(self):
        existing = self.create_ranch()
        authenticate_client(self.client, self.outsider)
        for values in (
            ranch_values(nombre='Otro predio', localidad='Otra localidad'),
            ranch_values(upp=None, nombre='RANCHO SINTÉTICO'),
        ):
            result = self.post(RANCHES, 201, **values)
            self.assertEqual([item['code'] for item in result['meta']['warnings']], ['POSSIBLE_RANCH_MATCH'])
            self.assertNotIn(existing['id'], str(result))
        self.assertEqual(Ranch.objects.count(), 3)
        self.assertEqual(self.client.get(f'{RANCHES}{existing["id"]}/').status_code, 404)
        own = self.client.get(RANCHES).json()['data']
        self.assertEqual(len(own), 2)
        self.assertTrue(all('direccion' not in item and 'latitude' not in item for item in own))

    def test_inputs_and_optimistic_edit_are_strict(self):
        for override in ({'pais': 'ZZ'}, {'timezone': 'CST'}, {'latitude': '20.4'}, {'latitude': None},
                         {'official_owner_id': str(self.partner.public_id)}):
            self.post(RANCHES, 400, **ranch_values(**override))
        ranch = self.create_ranch(estado='X' * 120, ubicacion_descriptiva='Y' * 1000)
        url = f'{RANCHES}{ranch["id"]}/'
        payload = {'operation_id': str(uuid4()), 'base_version': 1, 'nombre': 'Nuevo nombre'}
        res = self.client.patch(url, payload, format='json')
        self.assertEqual(res.status_code, 200, res.content)
        self.assertEqual(res.json()['data']['version'], 2)
        self.assertEqual(self.client.patch(url, payload, format='json').json()['data'], res.json()['data'])
        stale = self.client.patch(url, {**payload, 'operation_id': str(uuid4())}, format='json')
        self.assertEqual(stale.json()['error']['code'], 'VERSION_CONFLICT')

    def test_invitation_requires_verified_phone_and_live_issuer_permission(self):
        ranch = self.create_ranch()
        authenticate_client(self.client, self.outsider)
        self.invite(ranch, status=404)
        authenticate_client(self.client, self.official)
        invitation = self.invite(ranch)['data']
        self.assertEqual(Vinculo.objects.count(), 1)
        authenticate_client(self.client, self.outsider)
        self.act(invitation, status=404)
        authenticate_client(self.client, self.partner)
        get_user_model().objects.filter(pk=self.partner.pk).update(phone_verified=False)
        self.act(invitation, status=403)
        get_user_model().objects.filter(pk=self.partner.pk).update(phone_verified=True)
        Vinculo.objects.filter(user=self.official).update(permissions=['ranch.read'])
        self.act(invitation, status=403)
        self.assertEqual(Vinculo.objects.count(), 1)

    def test_only_official_revokes_and_history_is_preserved(self):
        ranch = self.create_ranch()
        invitations = [self.invite(ranch)['data'], self.invite(ranch, self.outsider.phone)['data']]
        authenticate_client(self.client, self.partner)
        partner_link = self.act(invitations[0])['data']['membership']
        authenticate_client(self.client, self.outsider)
        outsider_link = self.act(invitations[1])['data']['membership']

        def revoke(ranch_id, link, status, **data):
            return self.post(
                f'{RANCHES}{ranch_id}/members/{link["id"]}/revoke/', status,
                base_version=link['version'], motivo='Finalizó la colaboración.', **data,
            )

        authenticate_client(self.client, self.partner)
        revoke(ranch['id'], outsider_link, 403)
        official_session = authenticate_client(self.client, self.official)
        other = self.create_ranch(nombre='Segundo rancho', upp=None)
        revoke(other['id'], partner_link, 404)
        operation_id = str(uuid4())
        from unittest.mock import patch
        from apps.accounts.sensitive_action_policy import ActingIdentity, ReinforcedEvidence, Factor, EvidenceOrigin, Freshness
        evidence = ReinforcedEvidence(
            ActingIdentity(self.official.public_id, official_session.pk),
            Factor.AUTHENTICATOR_TOTP, EvidenceOrigin.REAUTHENTICATION, Freshness.CURRENT,
        )
        # Simulate only the trusted MFA attestation; JWT, permissions and writes are real.
        with patch('apps.accounts.session_adapters.evidence_for_sensitive_policy', return_value=evidence):
            first = revoke(ranch['id'], partner_link, 200, operation_id=operation_id)
        replay = revoke(ranch['id'], partner_link, 200, operation_id=operation_id)
        self.assertEqual(first['data'], replay['data'])
        self.assertEqual(first['data']['status'], 'REVOKED')
        self.assertIsNotNone(first['data']['valid_until'])
        self.assertEqual(Vinculo.objects.get(pk=partner_link['id']).created_by_id, self.partner.pk)
        self.assertEqual(Auditoria.objects.filter(resource_id=partner_link['id'], action='REVOKE').count(), 1)
        authenticate_client(self.client, self.partner)
        self.assertEqual(self.client.get(f'{RANCHES}{ranch["id"]}/').status_code, 404)

    def test_change_member_permissions_is_versioned_audited_and_idempotent(self):
        ranch = self.create_ranch()
        invitation = self.invite(ranch)['data']
        authenticate_client(self.client, self.partner)
        link = self.act(invitation)['data']['membership']
        authenticate_client(self.client, self.official)
        url = f'{RANCHES}{ranch["id"]}/members/{link["id"]}/permissions/'
        payload = {
            'base_version': link['version'], 'operation_id': str(uuid4()),
            'permissions': ['ranch.read'], 'motivo': 'Se ajustaron las responsabilidades.',
        }

        response = self.client.patch(url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        updated = response.json()['data']
        self.assertEqual(updated['permissions'], ['ranch.read'])
        self.assertEqual(updated['version'], link['version'] + 1)
        self.assertEqual(updated['access_revision'], link['access_revision'] + 1)
        confirmed = response.json()['meta']['receipt']
        self.assertEqual(confirmed['operation_id'], payload['operation_id'])
        self.assertEqual(confirmed['status'], 'CONFIRMED')
        self.assertEqual(confirmed['resource_id'], link['id'])
        self.assertEqual(confirmed['resource_version'], updated['version'])
        replay = self.client.patch(url, payload, format='json')
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay.json()['data'], updated)
        self.assertEqual(replay.json()['meta']['receipt'], confirmed)
        changed = self.client.patch(url, {**payload, 'permissions': []}, format='json')
        self.assertEqual(changed.status_code, 409, changed.content)
        self.assertEqual(changed.json()['error']['code'], 'IDEMPOTENCY_CONFLICT')
        stale_payload = {**payload, 'operation_id': str(uuid4())}
        stale = self.client.patch(url, stale_payload, format='json')
        self.assertEqual(stale.status_code, 409, stale.content)
        self.assertEqual(stale.json()['error']['code'], 'VERSION_CONFLICT')
        conflict = stale.json()['meta']['receipt']
        self.assertEqual(conflict['status'], 'CONFLICT')
        self.assertEqual(conflict['operation_id'], stale_payload['operation_id'])
        stale_replay = self.client.patch(url, stale_payload, format='json')
        self.assertEqual(stale_replay.status_code, 409, stale_replay.content)
        self.assertEqual(stale_replay.json()['meta']['receipt'], conflict)
        stale_receipt = self.client.get(f'/api/v1/sync/operations/{stale_payload["operation_id"]}/')
        self.assertEqual(stale_receipt.status_code, 200, stale_receipt.content)
        self.assertEqual(stale_receipt.json()['data'], conflict)
        audit = Auditoria.objects.get(resource_id=link['id'], action='CHANGE_PERMISSIONS')
        self.assertEqual(audit.reason, payload['motivo'])
        self.assertEqual(str(audit.operation.operation_id), payload['operation_id'])
        receipt = self.client.get(f'/api/v1/sync/operations/{payload["operation_id"]}/')
        self.assertEqual(receipt.status_code, 200, receipt.content)
        self.assertEqual(receipt.json()['data']['status'], 'CONFIRMED')

        cleared = self.client.patch(url, {
            **payload, 'base_version': updated['version'], 'operation_id': str(uuid4()), 'permissions': [],
        }, format='json')
        self.assertEqual(cleared.status_code, 200, cleared.content)
        self.assertEqual(cleared.json()['data']['permissions'], [])
        self.assertEqual(Vinculo.objects.get(pk=link['id']).permissions, [])

    def test_change_member_permissions_is_scoped_and_limits_delegation(self):
        ranch = self.create_ranch()
        other = self.create_ranch(nombre='Otro rancho', upp=None)
        coowner_invitation = self.invite(ranch, permissions=[*GRANTS, 'vinculo.manage_workers'])['data']
        worker_invitation = self.invite(
            ranch, self.outsider.phone, profile='WORKER', permissions=['ranch.read'],
        )['data']
        authenticate_client(self.client, self.outsider)
        worker = self.act(worker_invitation)['data']['membership']
        authenticate_client(self.client, self.partner)
        partner = self.act(coowner_invitation)['data']['membership']
        official_link = Vinculo.objects.get(ranch_id=ranch['id'], user=self.official)

        def change(member_id, version, status, *, ranch_id=ranch['id'], **kwargs):
            response = self.client.patch(f'{RANCHES}{ranch_id}/members/{member_id}/permissions/', {
                'operation_id': str(uuid4()), 'base_version': version,
                'permissions': ['ranch.read'], 'motivo': 'Cambio de responsabilidades.', **kwargs,
            }, format='json')
            self.assertEqual(response.status_code, status, response.content)
            return response.json()

        change(official_link.pk, official_link.version, 403)
        change(partner['id'], partner['version'], 403)
        change(worker['id'], worker['version'], 403, permissions=['animal.capture'])
        authenticate_client(self.client, self.outsider)
        change(partner['id'], partner['version'], 403)
        change(uuid4(), 1, 403)
        authenticate_client(self.client, self.official)
        change(worker['id'], worker['version'], 404, ranch_id=other['id'])
        change(worker['id'], worker['version'], 403, permissions=['vinculo.invite_co_owner'])
        change(worker['id'], worker['version'], 400, permissions=['ranch.read', 'ranch.read'])
        Vinculo.objects.filter(pk=worker['id']).update(valid_until=timezone.now())
        inactive = change(worker['id'], worker['version'], 409)
        self.assertEqual(inactive['error']['code'], 'STATE_CONFLICT')
        self.assertEqual(inactive['meta']['receipt']['status'], 'CONFLICT')
        self.assertFalse(Auditoria.objects.filter(action='CHANGE_PERMISSIONS').exists())

    def test_expiry_resend_and_cancel(self):
        ranch = self.create_ranch()
        invitation = self.invite(ranch)['data']
        RanchOwnerInvitation.objects.update(expires_at=timezone.now() - timedelta(seconds=1))
        authenticate_client(self.client, self.partner)
        page = self.client.get(f'{INVITATIONS}?status=EXPIRED').json()
        self.assertEqual(page['data'][0]['id'], invitation['id'])
        self.act(invitation, status=409)
        authenticate_client(self.client, self.official)
        url = f'{RANCHES}{ranch["id"]}/invitations/{invitation["id"]}/'
        resent = self.post(url + 'resend/', base_version=1)['data']
        self.assertEqual(resent['status'], 'PENDING')
        self.assertEqual(resent['version'], 2)
        cancelled = self.post(url + 'cancel/', base_version=2, motivo='Invitación retirada.')['data']
        self.assertEqual(cancelled['status'], 'CANCELLED')

    def test_worker_cannot_escalate_and_precise_location_remains_private(self):
        ranch = self.create_ranch()
        Vinculo.objects.create(
            ranch_id=ranch['id'], user=self.partner, scope_type='RANCH', profile='WORKER',
            permissions=GRANTS, valid_from=timezone.now(),
        )
        authenticate_client(self.client, self.partner)
        self.invite(ranch, status=403)
        response = self.client.get(f'{RANCHES}{ranch["id"]}/')
        self.assertEqual(response.status_code, 200, response.content)
        for field in ('direccion', 'latitude', 'longitude', 'official_owner_id'):
            self.assertNotIn(field, response.json()['data'])

    def test_recycled_verified_phone_does_not_inherit_bound_invitation(self):
        ranch = self.create_ranch()
        invitation = self.invite(ranch)['data']
        user = get_user_model()
        user.objects.filter(pk=self.partner.pk).update(phone_verified=False)
        user.objects.filter(pk=self.outsider.pk).update(phone=self.partner.phone)
        authenticate_client(self.client, self.outsider)
        self.assertEqual(self.client.get(INVITATIONS).json()['data'], [])
        self.act(invitation, status=404)

    def test_invitation_to_unregistered_number_is_available_after_verification(self):
        ranch = self.create_ranch()
        invitation = self.invite(ranch, '+12025550144')['data']
        user = get_user_model()
        recipient = user.objects.create_user(phone='+12025550144')
        authenticate_client(self.client, recipient)
        self.assertEqual(self.client.get(INVITATIONS).status_code, 403)
        user.objects.filter(pk=recipient.pk).update(phone_verified=True)
        self.assertEqual(self.act(invitation, 'reject')['data']['status'], 'REJECTED')
        self.assertFalse(Vinculo.objects.filter(user=recipient).exists())

    def test_replay_retains_invitation_without_copying_phone_to_operation(self):
        ranch = self.create_ranch()
        operation_id = str(uuid4())
        first = self.invite(ranch, operation_id=operation_id)['data']
        self.assertEqual(self.invite(ranch, operation_id=operation_id)['data'], first)
        self.assertNotIn('telefono', Operacion.objects.get(operation_id=operation_id).response_data)
        authenticate_client(self.client, self.partner)
        accept_id = str(uuid4())
        accepted = self.act(first, operation_id=accept_id)['data']
        self.assertEqual(self.act(first, operation_id=accept_id)['data'], accepted)
        self.assertNotIn('telefono', Operacion.objects.get(operation_id=accept_id).response_data['invitation'])


class RanchCreateConcurrencyTests(TransactionTestCase):
    def test_concurrent_retries_and_independent_matches(self):
        first, second = [get_user_model().objects.create_user(
            nombre=name, email=f'producer-{index}@example.com', email_verified=True,
        ) for index, name in enumerate(('Productor A', 'Productor B'))]
        payload = ranch_values(operation_id=str(uuid4()))
        barrier = Barrier(3)

        def create(actor, data):
            client = APIClient()
            try:
                authenticate_client(client, actor)
                barrier.wait(timeout=10)
                response = client.post(RANCHES, data, format='json')
                return response.status_code, response.json()
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=3) as workers:
            futures = [
                workers.submit(create, first, payload),
                workers.submit(create, first, payload),
                workers.submit(create, second, {**payload, 'operation_id': str(uuid4())}),
            ]
            (status1, result1), (status2, replay), (status3, result2) = [future.result(timeout=20) for future in futures]

        self.assertEqual([status1, status2, status3], [201, 201, 201])
        self.assertEqual(result1['data'], replay['data'])
        self.assertNotEqual(result1['data']['id'], result2['data']['id'])
        self.assertEqual(sorted(len(item['meta']['warnings']) for item in (result1, result2)), [0, 1])
        self.assertEqual(Ranch.objects.count(), 2)
        self.assertEqual(Operacion.objects.count(), 2)
