from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.db import connection
from django.middleware.csrf import _get_new_csrf_string
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.associations.members import invite
from apps.associations.models import Association
from apps.auditing.models import Auditoria
from apps.ranches.models import Vinculo

from .access_policy import PROFILE_CATALOG
from .models import DesafioVerificacion, User


@override_settings(CONTACT_VERIFICATION_REQUIRED=False, DEMO_PHONE_VERIFICATION_DB_NAME='')
class DemoPhoneVerificationTests(TestCase):
    password = 'Contraseña sintética de la demo'
    profile_path = '/api/v1/auth/me/'
    verification_path = '/api/v1/auth/demo-phone-verification/'
    inbox_path = '/api/v1/invitations/'

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            nombre='Invitada de prueba', email='phone-demo@example.test',
            phone='+12025550183', password=cls.password,
        )
        cls.other = User.objects.create_user(
            nombre='Otra cuenta de prueba', email='phone-other@example.test',
            phone='+12025550184', password=cls.password,
        )
        association = Association.objects.create(name='Asociación demo')
        admin = User.objects.create_user(nombre='Administrador demo', email='admin@example.test')
        Vinculo.objects.create(
            user=admin, scope_type='ASSOCIATION', association=association,
            profile='ASSOCIATION_ADMIN', profile_version='1.1', valid_from=timezone.now() - timedelta(days=1),
            permissions=sorted(code.value for code in PROFILE_CATALOG['1.1']['ASSOCIATION_ADMIN'].max_permissions),
        )
        invitation, _ = invite(
            admin, association.pk, {
                'operation_id': uuid4(), 'telefono': cls.user.phone, 'profile': 'EVALUATOR_TECH', 'ranch_ids': [],
            },
        )
        cls.invitation_id = str(invitation['id'])

    def setUp(self):
        self.demo_database = connection.settings_dict['NAME']
        self.secret = _get_new_csrf_string()
        self.csrf = {'HTTP_X_CSRFTOKEN': self.secret}

    def login(self, user=None, client_type='WEB'):
        user = user or self.user
        client = APIClient(enforce_csrf_checks=True)
        client.cookies[settings.CSRF_COOKIE_NAME] = self.secret
        response = client.post('/api/v1/auth/login/', {
            'identifier': user.email, 'password': self.password,
            'client_type': client_type, 'device_id': str(uuid4()),
        }, format='json', **self.csrf)
        self.assertEqual(response.status_code, 200, response.content)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.json()['data']['access_token']}")
        return client

    def get_data(self, client, url):
        response = client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['data']

    def verify(self, client, expected):
        response = client.post(self.verification_path, {}, format='json', **self.csrf)
        self.assertEqual(response.status_code, expected, response.content)

    def test_verification_persists_and_allows_acceptance_of_the_own_invitation(self):
        with self.settings(DEMO_PHONE_VERIFICATION_DB_NAME=self.demo_database):
            client = self.login()
            self.assertIs(self.get_data(client, self.profile_path)['demo_phone_verification_available'], True)
            self.assertEqual(self.get_data(client, self.inbox_path), [])

            self.verify(client, 204)
            self.verify(client, 204)
            profile = self.get_data(client, self.profile_path)
            self.assertIs(profile['phone_verified'], True)
            self.assertIs(profile['email_verified'], False)
            self.assertIs(profile['demo_phone_verification_available'], False)
            self.assertEqual([item['id'] for item in self.get_data(client, self.inbox_path)], [self.invitation_id])
            self.assertEqual(self.get_data(self.login(self.other), self.inbox_path), [])

            accepted = client.post(f'{self.inbox_path}{self.invitation_id}/accept/', {
                'operation_id': str(uuid4()), 'base_version': 1,
            }, format='json', **self.csrf)
            self.assertEqual(accepted.status_code, 200, accepted.content)
            self.assertEqual(accepted.json()['data']['invitation']['status'], 'ACCEPTED')

        self.user.refresh_from_db()
        self.assertIsNotNone(self.user.phone_verified_at)
        self.assertEqual(self.user.version, 2)
        self.assertFalse(DesafioVerificacion.objects.filter(user=self.user).exists())
        event = Auditoria.objects.get(action='DEMO_PHONE_VERIFIED')
        self.assertEqual((event.actor_id, event.before_version, event.after_version), (self.user.pk, 1, 2))
        self.assertNotIn(self.user.phone, str(event.changes))

    def test_requires_the_phone_specific_demo_database_and_web_csrf(self):
        client = self.login()
        self.verify(client, 404)
        with self.settings(DEMO_EMAIL_VERIFICATION_DB_NAME=self.demo_database):
            self.verify(client, 404)
        with self.settings(DEMO_PHONE_VERIFICATION_DB_NAME='other_database'):
            self.verify(client, 404)
        User.objects.filter(pk=self.other.pk).update(email_verified=True, email_verified_at=timezone.now())
        with self.settings(DEMO_PHONE_VERIFICATION_DB_NAME=self.demo_database, CONTACT_VERIFICATION_REQUIRED=True):
            self.verify(client, 403)
            strict_client = self.login(self.other)
            self.assertIs(self.get_data(strict_client, self.profile_path)['demo_phone_verification_available'], False)
            self.verify(strict_client, 404)
        with self.settings(DEMO_PHONE_VERIFICATION_DB_NAME=self.demo_database):
            self.verify(APIClient(), 401)
            self.verify(self.login(client_type='MOBILE'), 404)
            self.assertEqual(client.post(self.verification_path, {}, format='json').status_code, 403)
            other_phone = client.post(self.verification_path, {'telefono': self.other.phone}, format='json', **self.csrf)
            self.assertEqual(other_phone.status_code, 400, other_phone.content)
        self.assertFalse(User.objects.get(pk=self.user.pk).phone_verified)

    def test_preserves_other_accounts_that_declare_the_same_phone(self):
        User.objects.filter(pk=self.other.pk).update(phone=self.user.phone)
        client = self.login()
        with self.settings(DEMO_PHONE_VERIFICATION_DB_NAME=self.demo_database):
            self.verify(client, 409)
            User.objects.filter(pk=self.other.pk).update(phone_verified=True, phone_verified_at=timezone.now())
            self.verify(client, 409)
        self.user.refresh_from_db()
        self.other.refresh_from_db()
        self.assertFalse(self.user.phone_verified)
        self.assertTrue(self.other.phone_verified)
        self.assertFalse(Auditoria.objects.filter(action='DEMO_PHONE_VERIFIED').exists())
