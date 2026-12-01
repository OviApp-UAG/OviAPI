from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from queue import Queue
from threading import Event
from time import monotonic
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import revoke_vinculo
from apps.accounts.credentials import ProfessionalAccreditation
from apps.accounts.test_helpers import authenticate_client
from apps.ranches.models import Ranch, RanchOwnerInvitation, Vinculo

from .models import Afiliacion, Association


READ_MEMBERS = 'vinculo.read'


class AssociationMembersTests(TestCase):
    @classmethod
    def setUpTestData(cls):
        cls.association = Association.objects.create(name='QA A')
        cls.other = Association.objects.create(name='QA B')
        cls.admin = get_user_model().objects.create_user(
            nombre='QA administrator', email='admin@example.test', email_verified=True,
        )
        cls.member = get_user_model().objects.create_user(
            nombre='QA evaluator', email='private@example.test', phone='+12025550141',
            email_verified=True, phone_verified=True,
        )
        cls.admin_link = cls.link(cls.admin, cls.association, permissions=[READ_MEMBERS])
        cls.member_link = cls.link(cls.member, cls.association, profile='EVALUATOR_TECH', permissions=[
            'animal.read', 'finance.read',
        ])

    @classmethod
    def link(cls, user, association, **overrides):
        return Vinculo.objects.create(**{
            'user': user, 'association': association, 'scope_type': 'ASSOCIATION',
            'profile': 'ASSOCIATION_ADMIN', 'valid_from': timezone.now() - timedelta(days=2),
            **overrides,
        })

    def setUp(self):
        self.client = APIClient()
        authenticate_client(self.client, self.admin)
        self.url = self.members_url(self.association.pk)

    @staticmethod
    def members_url(association_id):
        return f'/api/v1/associations/{association_id}/members/'

    def assert_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response.json()['error']['code'], code)

    def test_authorized_administrator_receives_only_public_member_fields(self):
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 200, response.content)
        members = {item['id']: item for item in response.json()['data']}
        row = members[str(self.member_link.pk)]
        self.assertEqual(set(row), {
            'id', 'version', 'created_at', 'updated_at', 'user_id', 'profile', 'permissions',
            'status', 'valid_from', 'valid_until', 'ranch_ids', 'ranch_names', 'nombre',
        })
        self.assertEqual(row['user_id'], str(self.member.public_id))
        self.assertEqual(row['nombre'], self.member.nombre)
        self.assertEqual(row['ranch_names'], {})
        self.assertEqual(row['profile'], 'EVALUATOR')
        self.assertEqual(row['permissions'], ['animal.read'])
        self.assertNotContains(response, self.member.phone)
        self.assertNotContains(response, self.member.email)

    def test_assignments_show_ranch_names_only_within_the_visible_affiliation(self):
        now = timezone.now()
        affiliations = []
        for association, name in ((self.association, 'Rancho afiliado'), (self.other, 'Rancho de otra asociación')):
            ranch = Ranch.objects.create(
                name=name, country='MX', state='Jalisco', municipality='QA',
                locality='QA', descriptive_location='QA', official_owner=self.admin,
            )
            affiliations.append(Afiliacion.objects.create(
                ranch=ranch, association=association, status='ACTIVE', terms_version='1',
                requested_by=self.admin, requested_at=now, active_from=now,
            ))
        visible, other = affiliations
        self.member_link.delegated_ranches.add(visible.ranch, other.ranch)

        response = self.client.get(self.url, {'profile': 'EVALUATOR'})
        self.assertEqual(response.status_code, 200, response.content)
        row, = response.json()['data']
        self.assertEqual(row['ranch_names'], {str(visible.ranch_id): visible.ranch.name})

        Afiliacion.objects.filter(pk=visible.pk).update(status='ENDED', ended_at=now)
        response = self.client.get(self.url, {'profile': 'EVALUATOR'})
        self.assertEqual(response.status_code, 200, response.content)
        row, = response.json()['data']
        self.assertEqual(row['ranch_names'], {})

    def test_missing_and_invalid_credentials_are_rejected(self):
        anonymous = APIClient()
        self.assert_error(anonymous.get(self.url), 401, 'AUTHENTICATION_REQUIRED')
        anonymous.credentials(HTTP_AUTHORIZATION='Bearer invalid')
        self.assert_error(anonymous.get(self.url), 401, 'AUTHENTICATION_REQUIRED')

    def test_inactive_account_is_rejected_even_with_an_existing_jwt(self):
        for status, active in [('SUSPENDED', True), ('CLOSED', True), ('ACTIVE', False)]:
            with self.subTest(status=status, active=active):
                get_user_model().objects.filter(pk=self.admin.pk).update(status=status, is_active=active)
                self.assert_error(self.client.get(self.url), 401, 'AUTHENTICATION_REQUIRED')

    def test_revoked_central_session_is_rejected(self):
        session = authenticate_client(self.client, self.admin)
        type(session).objects.filter(pk=session.pk).update(status='REVOKED')
        self.assert_error(self.client.get(self.url), 401, 'AUTHENTICATION_REQUIRED')

    def test_no_membership_and_unknown_association_are_hidden(self):
        hidden = self.client.get(self.members_url(self.other.pk))
        missing = self.client.get(self.members_url(uuid4()))
        invalid_filter = self.client.get(self.members_url(self.other.pk), {'profile': 'invalid'})
        bodies = []
        for response in (hidden, missing, invalid_filter):
            self.assert_error(response, 404, 'NOT_FOUND')
            body = response.json()
            body['meta'].pop('request_id')
            bodies.append(body)
        self.assertEqual(bodies[0], bodies[1])
        self.assertEqual(bodies[0], bodies[2])
        outsider = get_user_model().objects.create_user(email='outsider@example.test', email_verified=True)
        authenticate_client(self.client, outsider)
        self.assert_error(self.client.get(self.url), 404, 'NOT_FOUND')

    def test_revoked_or_expired_membership_is_hidden(self):
        Vinculo.objects.filter(pk=self.admin_link.pk).update(status='REVOKED')
        self.assert_error(self.client.get(self.url), 404, 'NOT_FOUND')
        Vinculo.objects.filter(pk=self.admin_link.pk).update(
            status='ACTIVE', valid_until=timezone.now() - timedelta(days=1),
        )
        self.assert_error(self.client.get(self.url), 404, 'NOT_FOUND')

    def test_technical_and_veterinary_profiles_cannot_list_members(self):
        authenticate_client(self.client, self.member)
        self.assert_error(self.client.get(self.url), 403, 'PERMISSION_DENIED')
        Vinculo.objects.filter(pk=self.member_link.pk).update(
            profile='ASSOCIATION_VET', permissions=[READ_MEMBERS],
        )
        self.assert_error(self.client.get(self.url), 403, 'PERMISSION_DENIED')

    def test_permission_from_one_association_does_not_authorize_another(self):
        self.link(self.admin, self.other, permissions=[])
        self.assert_error(self.client.get(self.members_url(self.other.pk)), 403, 'PERMISSION_DENIED')
        self.assertEqual(self.client.get(self.url).status_code, 200)

    def test_public_profile_and_status_filters(self):
        revoked_evaluator = self.link(self.member, self.association, profile='EVALUATOR_TECH', status='REVOKED')
        revoked_vet = self.link(self.member, self.association, profile='ASSOCIATION_VET', status='REVOKED')
        self.link(self.member, self.other, profile='EVALUATOR_TECH', status='REVOKED')
        cases = (
            ({'profile': 'EVALUATOR'}, [self.member_link, revoked_evaluator]),
            ({'status': 'REVOKED'}, [revoked_evaluator, revoked_vet]),
            ({'profile': 'EVALUATOR', 'status': 'REVOKED'}, [revoked_evaluator]),
            ({'profile': 'ASSOCIATION_VETERINARIAN', 'status': 'REVOKED'}, [revoked_vet]),
        )
        for filters, expected in cases:
            with self.subTest(filters=filters):
                ids = set()
                for page in range(1, len(expected) + 1):
                    response = self.client.get(self.url, {**filters, 'page_size': 1, 'page': page})
                    self.assertEqual(response.status_code, 200, response.content)
                    body = response.json()
                    self.assertEqual(body['meta']['pagination']['total_items'], len(expected))
                    self.assertEqual(body['meta']['pagination']['total_pages'], len(expected))
                    ids.add(body['data'][0]['id'])
                self.assertEqual(ids, {str(link.pk) for link in expected})

    def test_effective_permissions_follow_validity_without_rewriting_grants(self):
        now = timezone.now()
        grants = ['animal.read', 'finance.read']
        cases = (
            ('ACTIVE', now - timedelta(days=2), None, ['animal.read']),
            ('REVOKED', now - timedelta(days=2), None, []),
            ('ACTIVE', now - timedelta(days=2), now - timedelta(days=1), []),
            ('ACTIVE', now + timedelta(days=1), None, []),
        )
        for status, valid_from, valid_until, expected in cases:
            with self.subTest(status=status, valid_from=valid_from, valid_until=valid_until):
                Vinculo.objects.filter(pk=self.member_link.pk).update(
                    status=status, valid_from=valid_from, valid_until=valid_until, permissions=grants,
                )
                response = self.client.get(self.url, {'profile': 'EVALUATOR'})
                self.assertEqual(response.status_code, 200, response.content)
                row, = response.json()['data']
                self.assertEqual(row['status'], status)
                self.assertEqual(row['permissions'], expected)
                self.assertEqual(row['nombre'], self.member.nombre if expected else None)
                self.assertEqual(row['valid_from'], valid_from.isoformat().replace('+00:00', 'Z'))
                self.assertEqual(row['valid_until'], valid_until.isoformat().replace('+00:00', 'Z') if valid_until else None)
                self.member_link.refresh_from_db()
                self.assertEqual(self.member_link.permissions, grants)

    def test_malformed_persisted_permissions_deny_access_and_serialize_safely(self):
        for value in (READ_MEMBERS, {READ_MEMBERS: True}, [READ_MEMBERS, {'nested': True}],
                      [READ_MEMBERS, ['nested']], 7):
            with self.subTest(value=value):
                Vinculo.objects.filter(pk=self.admin_link.pk).update(permissions=value)
                self.assert_error(self.client.get(self.url), 403, 'PERMISSION_DENIED')
                Vinculo.objects.filter(pk=self.admin_link.pk).update(permissions=[READ_MEMBERS])
                Vinculo.objects.filter(pk=self.member_link.pk).update(permissions=value)
                response = self.client.get(self.url, {'profile': 'EVALUATOR'})
                self.assertEqual(response.status_code, 200, response.content)
                row, = response.json()['data']
                self.assertEqual(row['permissions'], [])
                self.member_link.refresh_from_db()
                self.assertEqual(self.member_link.permissions, value)

    def test_invalid_filters(self):
        for query in ['profile=EVALUATOR_TECH', 'status=UNKNOWN', 'profile=', 'status=ACTIVE&status=REVOKED',
                      'search=QA', 'ordering=email', 'page_size=101']:
            with self.subTest(query=query):
                self.assert_error(self.client.get(f'{self.url}?{query}'), 400, 'VALIDATION_ERROR')

    def test_pagination_counts_only_visible_members(self):
        self.link(self.member, self.other, profile='EVALUATOR_TECH')
        ids = set()
        for page in (1, 2):
            response = self.client.get(self.url, {'page': page, 'page_size': 1})
            self.assertEqual(response.status_code, 200, response.content)
            body = response.json()
            self.assertEqual(body['meta']['pagination']['total_items'], 2)
            self.assertEqual(body['meta']['pagination']['total_pages'], 2)
            ids.add(body['data'][0]['id'])
        self.assertEqual(ids, {str(self.admin_link.pk), str(self.member_link.pk)})
        self.assert_error(self.client.get(self.url, {'page': 3, 'page_size': 1}), 404, 'NOT_FOUND')

    def test_empty_filtered_list_has_zero_visible_members(self):
        self.link(self.member, self.other, profile='ASSOCIATION_VET', status='REVOKED')
        response = self.client.get(self.url, {'profile': 'ASSOCIATION_VETERINARIAN', 'status': 'REVOKED'})
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual(body['data'], [])
        self.assertEqual(body['meta']['pagination']['total_items'], 0)
        self.assertEqual(body['meta']['pagination']['total_pages'], 1)

    def test_institutional_vet_needs_owner_invitation_and_accreditation_to_create_ranch_link(self):
        ranch = Ranch.objects.create(
            name='QA ranch', country='MX', state='Jalisco', municipality='QA',
            locality='QA', descriptive_location='QA', official_owner=self.admin,
        )
        current = timezone.now()
        Afiliacion.objects.create(
            ranch=ranch, association=self.association, status='ACTIVE', terms_version='1',
            requested_by=self.admin, requested_at=current, active_from=current,
        )
        Vinculo.objects.create(
            user=self.admin, ranch=ranch, scope_type='RANCH', profile='OWNER', principal=True,
            permissions=['vinculo.manage_vets'], valid_from=current,
        )
        Vinculo.objects.filter(pk=self.member_link.pk).update(profile='ASSOCIATION_VET')
        ranch_links = Vinculo.objects.filter(ranch=ranch, user=self.member)
        self.assertFalse(ranch_links.exists())

        response = self.client.post(f'/api/v1/ranches/{ranch.pk}/invitations/', {
            'operation_id': str(uuid4()), 'telefono': self.member.phone,
            'profile': 'ASSOCIATION_VETERINARIAN', 'permissions': ['ranch.read'],
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        invitation = RanchOwnerInvitation.objects.get(pk=response.json()['data']['id'])
        self.assertFalse(ranch_links.exists())

        sent = self.client.get(f'/api/v1/ranches/{ranch.pk}/invitations/')
        self.assertEqual(sent.status_code, 200, sent.content)
        row, = sent.json()['data']
        self.assertTrue(row['phone_hint'].endswith(self.member.phone[-2:]))
        self.assertNotEqual(row['phone_hint'], self.member.phone)

        authenticate_client(self.client, self.member)
        inbox = self.client.get('/api/v1/invitations/')
        self.assertEqual(inbox.status_code, 200, inbox.content)
        row, = inbox.json()['data']
        self.assertEqual(row['ranch_name'], ranch.name)
        url = f'/api/v1/invitations/{invitation.pk}/accept/'
        response = self.client.post(url, {
            'operation_id': str(uuid4()), 'base_version': invitation.version,
        }, format='json')
        self.assert_error(response, 403, 'PERMISSION_DENIED')
        self.assertFalse(ranch_links.exists())

        ProfessionalAccreditation.objects.create(
            user=self.member, ranch=ranch, reference='QA accreditation',
            verified_by=self.admin, valid_from=current,
        )
        response = self.client.post(url, {
            'operation_id': str(uuid4()), 'base_version': invitation.version,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        invitation.refresh_from_db()
        self.assertEqual(invitation.status, 'ACCEPTED')
        self.assertEqual(invitation.accepted_link_id, ranch_links.get(profile='ASSOCIATION_VET').pk)


class AssociationMembersConcurrencyTests(TransactionTestCase):
    @skipUnlessDBFeature('has_select_for_update')
    def test_waiting_listing_denies_access_after_api009_revocation(self):
        if connection.vendor != 'postgresql':
            self.skipTest('PostgreSQL blocking introspection is required')
        association = Association.objects.create(name='QA concurrency')
        user_model = get_user_model()
        reader = user_model.objects.create_user(email='reader@example.test', email_verified=True)
        revoker = user_model.objects.create_user(email='revoker@example.test', email_verified=True)
        reader_link = AssociationMembersTests.link(reader, association, permissions=[READ_MEMBERS])
        AssociationMembersTests.link(revoker, association, permissions=['vinculo.manage_institutional_members'])
        client = APIClient()
        authenticate_client(client, reader)
        url = AssociationMembersTests.members_url(association.pk)
        self.assertEqual(client.get(url).status_code, 200)

        worker_pid = Queue(maxsize=1)
        poll = Event()

        def request_members():
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '15s'")
                    cursor.execute('SELECT pg_backend_pid()')
                    worker_pid.put(cursor.fetchone()[0])
                return client.get(url)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                revoke_vinculo(revoker, reader_link, reason='QA concurrent revocation')
                with connection.cursor() as cursor:
                    cursor.execute('SELECT pg_backend_pid()')
                    holder_pid = cursor.fetchone()[0]
                    pending = pool.submit(request_members)
                    pid = worker_pid.get(timeout=10)
                    deadline = monotonic() + 10
                    while True:
                        cursor.execute('SELECT pg_blocking_pids(%s)', [pid])
                        if holder_pid in cursor.fetchone()[0]:
                            break
                        if pending.done() or monotonic() >= deadline:
                            self.fail('The listing did not wait for the revocation transaction')
                        poll.wait(0.02)
                self.assertFalse(pending.done())
            response = pending.result(timeout=10)
        self.assertEqual(response.status_code, 404, response.content)
        self.assertEqual(response.json()['error']['code'], 'NOT_FOUND')
        self.assertNotIn('data', response.json())
