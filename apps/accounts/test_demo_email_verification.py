"""Confirmación de un clic en una base exclusiva de demostración."""
from uuid import uuid4

from django.conf import settings
from django.db import connection
from django.middleware.csrf import _get_new_csrf_string
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.auditing.models import Auditoria

from .models import DesafioVerificacion, User


@override_settings(CONTACT_VERIFICATION_REQUIRED=False)
class DemoEmailVerificationTests(TestCase):
    password = 'Contraseña sintética de la demo'
    profile_path = '/api/v1/auth/me/'
    verification_path = '/api/v1/auth/demo-email-verification/'

    @classmethod
    def setUpTestData(cls):
        cls.user = User.objects.create_user(
            nombre='Invitada de prueba', email='demo@example.test', password=cls.password,
            phone='+12025550183', phone_verified=True, phone_verified_at=timezone.now(),
        )
        cls.other = User.objects.create_user(
            nombre='Otra cuenta de prueba', email='other@example.test', password=cls.password,
            phone='+12025550184',
        )

    def setUp(self):
        self.demo_settings = {
            'DEMO_EMAIL_VERIFICATION_DB_NAME': connection.settings_dict['NAME'],
        }
        self.secret = _get_new_csrf_string()
        self.csrf = {'HTTP_X_CSRFTOKEN': self.secret}

    def login(self, *, user=None, email=False, client_type='WEB', expected=200):
        user = user or self.user
        client = APIClient(enforce_csrf_checks=True)
        client.cookies[settings.CSRF_COOKIE_NAME] = self.secret
        response = client.post('/api/v1/auth/login/', {
            'identifier': user.email if email else user.phone,
            'password': self.password, 'client_type': client_type, 'device_id': str(uuid4()),
        }, format='json', **self.csrf)
        self.assertEqual(response.status_code, expected, response.content)
        if expected == 200:
            client.credentials(HTTP_AUTHORIZATION=f"Bearer {response.json()['data']['access_token']}")
        return client

    def profile(self, client):
        response = client.get(self.profile_path)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['data']

    def verify(self, client, expected):
        response = client.post(self.verification_path, {}, format='json', **self.csrf)
        self.assertEqual(response.status_code, expected, response.content)

    def test_verifies_own_email_without_sending_code_and_allows_email_login(self):
        self.login(email=True, expected=401)
        with self.settings(**self.demo_settings):
            client = self.login()
            profile = self.profile(client)
            self.assertEqual(profile['id'], str(self.user.public_id))
            self.assertIs(profile['demo_email_verification_available'], True)
            self.assertIs(profile['email_verified'], False)

            self.verify(client, 204)
            self.verify(client, 204)
            self.user.refresh_from_db()
            self.assertTrue(self.user.email_verified)
            self.assertTrue(self.user.phone_verified)
            self.assertIsNotNone(self.user.email_verified_at)
            self.assertEqual(self.user.version, 2)
            self.assertFalse(DesafioVerificacion.objects.filter(user=self.user).exists())
            event = Auditoria.objects.get(action='DEMO_EMAIL_VERIFIED')
            self.assertEqual(event.actor_id, self.user.pk)
            self.assertEqual((event.before_version, event.after_version), (1, 2))
            self.assertNotIn(self.user.email, str(event.changes))
            profile = self.profile(client)
            self.assertIs(profile['email_verified'], True)
            self.assertIs(profile['demo_email_verification_available'], False)

        self.assertEqual(self.profile(self.login(email=True))['id'], str(self.user.public_id))

    def test_disables_the_demo_action_for_strict_mode_or_a_different_database(self):
        client = self.login()
        cases = {
            'CONTACT_VERIFICATION_REQUIRED': True,
            'DEMO_EMAIL_VERIFICATION_DB_NAME': 'other_database',
        }
        for name, value in cases.items():
            with self.subTest(name=name), self.settings(**(self.demo_settings | {name: value})):
                self.assertIs(self.profile(client)['demo_email_verification_available'], False)
                self.verify(client, 404)
        self.verify(client, 404)

        self.user.refresh_from_db()
        self.assertFalse(self.user.email_verified)

    def test_each_demo_account_can_only_verify_its_own_email(self):
        with self.settings(**self.demo_settings):
            client = self.login(user=self.other, email=True)
            self.assertIs(self.profile(client)['demo_email_verification_available'], True)
            response = client.post(self.verification_path, {
                'id': str(self.user.public_id),
            }, format='json', **self.csrf)
            self.assertEqual(response.status_code, 400, response.content)
            self.verify(client, 204)
            self.assertIs(self.profile(client)['email_verified'], True)
            self.assertIs(self.profile(client)['phone_verified'], False)
            first = self.login()
            self.assertIs(self.profile(first)['email_verified'], False)
            self.verify(first, 204)

        self.user.refresh_from_db()
        self.other.refresh_from_db()
        self.assertTrue(self.user.email_verified)
        self.assertTrue(self.other.email_verified)
        self.assertFalse(self.other.phone_verified)

    def test_requires_a_web_session_csrf_and_an_empty_body(self):
        with self.settings(**self.demo_settings):
            self.verify(APIClient(), 401)
            mobile = self.login(client_type='MOBILE')
            self.assertIs(self.profile(mobile)['demo_email_verification_available'], False)
            self.verify(mobile, 404)
            client = self.login()
            self.assertEqual(client.post(self.verification_path, {}, format='json').status_code, 403)
            response = client.post(self.verification_path, {'email': self.other.email}, format='json', **self.csrf)
            self.assertEqual(response.status_code, 400, response.content)
            User.objects.filter(pk=self.user.pk).update(email='')
            self.assertIs(self.profile(client)['demo_email_verification_available'], False)
            self.verify(client, 404)
        self.assertFalse(User.objects.get(pk=self.user.pk).email_verified)

    def test_preserves_the_existing_verified_owner_of_the_email(self):
        User.objects.filter(pk=self.other.pk).update(
            email='DeMo@example.test', email_verified=True, email_verified_at=timezone.now(),
        )
        with self.settings(**self.demo_settings):
            self.verify(self.login(), 409)
        self.user.refresh_from_db()
        self.other.refresh_from_db()
        self.assertFalse(self.user.email_verified)
        self.assertTrue(self.other.email_verified)
        self.assertFalse(Auditoria.objects.filter(action='DEMO_EMAIL_VERIFIED').exists())

    def test_rejects_email_already_declared_by_another_active_account(self):
        User.objects.filter(pk=self.other.pk).update(email='DeMo@example.test')
        with self.settings(**self.demo_settings):
            self.verify(self.login(), 409)
        self.user.refresh_from_db()
        self.other.refresh_from_db()
        self.assertFalse(self.user.email_verified)
        self.assertFalse(self.other.email_verified)
