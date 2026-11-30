"""Demo access without claiming contact ownership or bypassing ranch permissions."""
from datetime import timedelta
from uuid import uuid4

from django.conf import settings
from django.middleware.csrf import _get_new_csrf_string, _mask_cipher_secret
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.ranches.models import Vinculo
from .models import DesafioVerificacion, SesionDispositivo, User


@override_settings(CONTACT_VERIFICATION_REQUIRED=False, PRIVACY_NOTICE_VERSION='qa-demo-notice')
class DemoContactPolicyTests(TestCase):
    password = 'Contraseña sintética para demo 2026'

    def setUp(self):
        self.client = APIClient()
        response = self.client.post('/api/v1/auth/register/', {
            'nombre': 'Cuenta de demostración', 'telefono': '+12025550100',
            'email': 'demo@example.invalid', 'password': self.password,
            'privacy_notice_version': 'qa-demo-notice', 'privacy_accepted': True,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        self.user = User.objects.get(email='demo@example.invalid')

    def login(self, client=None, web=False, **headers):
        client = client or self.client
        response = client.post('/api/v1/auth/login/', {
            'identifier': self.user.email, 'password': self.password,
            'client_type': 'WEB' if web else 'MOBILE', 'device_id': str(uuid4()),
        }, format='json', **headers)
        self.assertEqual(response.status_code, 200, response.content)
        token = response.json()['data']['access_token']
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {token}')
        return response

    def test_registration_login_and_portal_do_not_verify_or_grant_memberships(self):
        self.login()
        profile = self.client.get('/api/v1/auth/me/')
        self.assertEqual(profile.status_code, 200, profile.content)
        self.assertIs(profile.json()['data']['contact_verification_required'], False)
        self.assertEqual(self.client.get('/api/v1/ranches/').status_code, 200)
        self.user.refresh_from_db()
        self.assertFalse(self.user.phone_verified)
        self.assertFalse(self.user.email_verified)
        self.assertIsNone(self.user.phone_verified_at)
        self.assertIsNone(self.user.email_verified_at)
        self.assertFalse(DesafioVerificacion.objects.exists())
        self.assertFalse(Vinculo.objects.filter(user=self.user).exists())

    def test_foreign_ranch_is_still_inaccessible(self):
        from apps.core.test_integrated_domains import seed_owner
        _, ranch = seed_owner()
        self.login()
        response = self.client.get(f'/api/v1/ranches/{ranch.pk}/animals/')
        self.assertIn(response.status_code, (403, 404), response.content)

    def test_demo_does_not_allow_anonymous_access(self):
        self.assertEqual(self.client.get('/api/v1/ranches/').status_code, 401)

    @override_settings(CONTACT_VERIFICATION_REQUIRED=True)
    def test_strict_mode_keeps_the_original_gate(self):
        self.login()
        self.assertEqual(self.client.get('/api/v1/ranches/').status_code, 403)
        profile = self.client.get('/api/v1/auth/me/')
        self.assertIs(profile.json()['data']['contact_verification_required'], True)

    def test_reenabling_the_gate_restricts_existing_demo_sessions(self):
        self.login()
        self.assertEqual(self.client.get('/api/v1/ranches/').status_code, 200)
        with override_settings(CONTACT_VERIFICATION_REQUIRED=True):
            self.assertEqual(self.client.get('/api/v1/ranches/').status_code, 403)

    def test_web_activity_idle_lock_reauthentication_and_logout(self):
        client = APIClient(enforce_csrf_checks=True)
        secret = _get_new_csrf_string()
        client.cookies[settings.CSRF_COOKIE_NAME] = secret
        csrf = {'HTTP_X_CSRFTOKEN': _mask_cipher_secret(secret)}
        login = self.login(client, web=True, **csrf)
        self.assertEqual(client.post('/api/v1/auth/activity/', {}, format='json', **csrf).status_code, 204)
        # Demo mode never relaxes CSRF, even for a logged-in account.
        self.assertEqual(client.post('/api/v1/auth/activity/', {}, format='json').status_code, 403)
        session_id = login.json()['data']['session_id']
        SesionDispositivo.objects.filter(pk=session_id).update(last_user_activity_at=timezone.now() - timedelta(minutes=31))
        self.assertEqual(client.get('/api/v1/ranches/').status_code, 401)
        reauth = client.post('/api/v1/auth/reauthenticate/', {'password': self.password}, format='json', **csrf)
        self.assertEqual(reauth.status_code, 200, reauth.content)
        refresh = client.post('/api/v1/auth/refresh/', {}, format='json', **csrf)
        self.assertEqual(refresh.status_code, 200, refresh.content)
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {refresh.json()['data']['access_token']}")
        self.assertEqual(client.get('/api/v1/ranches/').status_code, 200)
        self.assertEqual(client.post('/api/v1/auth/logout-all/', {}, format='json', **csrf).status_code, 204)

    def test_wrong_password_is_still_rejected(self):
        response = self.client.post('/api/v1/auth/login/', {
            'identifier': self.user.email, 'password': 'Contraseña equivocada',
            'client_type': 'MOBILE', 'device_id': str(uuid4()),
        }, format='json')
        self.assertEqual(response.status_code, 401)
