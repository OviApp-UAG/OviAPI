from datetime import timedelta
from hashlib import sha256
from uuid import uuid4

from django.contrib.auth.models import Group
from django.db import connection
from django.middleware.csrf import _get_new_csrf_string
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient
from rest_framework_simplejwt.tokens import AccessToken

from apps.associations.models import Association
from apps.ranches.models import Vinculo

from .models import SesionDispositivo, TokenRenovacion, User


class DemoQRAccessTests(TestCase):
    url = '/api/v1/auth/demo-access/'
    code = 'A' * 43

    def setUp(self):
        self.current = timezone.now()
        self.deadline = self.current + timedelta(minutes=7)
        self.user = User.objects.create_user(email='mariana.salcedo@example.test', phone='+12025550100',
                                             nombre='Mariana de prueba', email_verified=True, phone_verified=True)
        self.association = Association.objects.create(name='Asociación ficticia QR', created_by=self.user,
                                                       created_by_rule='seed_demo_integral')
        self.link = Vinculo.objects.create(user=self.user, scope_type='ASSOCIATION', association=self.association,
                                          profile='ASSOCIATION_ADMIN', valid_from=self.current)
        self.config = {
            'DEMO_QR_DATABASE': connection.settings_dict['NAME'],
            'DEMO_QR_SHA256': sha256(self.code.encode('ascii')).hexdigest(),
            'DEMO_QR_EXPIRES_AT': self.deadline.isoformat(),
        }

    def redeem(self, *, code=None, csrf=True):
        client = APIClient(enforce_csrf_checks=True)
        token = _get_new_csrf_string()
        client.cookies['csrftoken'] = token
        return client.post(self.url, {'code': code or self.code, 'device_id': str(uuid4())}, format='json',
                           **({'HTTP_X_CSRFTOKEN': token} if csrf else {}))

    def test_same_demo_code_opens_separate_short_web_sessions_without_reauthentication(self):
        with self.settings(**self.config):
            for _ in range(2):
                response = self.redeem()
                self.assertEqual(response.status_code, 200, response.content)
                data = response.json()['data']
                self.assertLessEqual(data['expires_in'], 420)
                self.assertNotIn('refresh_token', data)
                self.assertTrue(response.cookies['ovi_refresh_token']['httponly'])
                session = SesionDispositivo.objects.get(pk=data['session_id'])
                self.assertEqual((session.user_id, session.client_type, session.absolute_expires_at),
                                 (self.user.pk, 'WEB', self.deadline))
                self.assertIsNone(session.reauthenticated_at)
                self.assertEqual(TokenRenovacion.objects.get(session=session).expires_at, self.deadline)
                self.assertLessEqual(AccessToken(data['access_token'])['exp'], self.deadline.timestamp())
                authenticated = APIClient()
                authenticated.credentials(HTTP_AUTHORIZATION='Bearer ' + data['access_token'])
                me = authenticated.get('/api/v1/auth/me/')
                self.assertEqual(me.status_code, 200, me.content)
                self.assertEqual(me.json()['data']['email'], self.user.email)
        self.assertEqual(SesionDispositivo.objects.values('device_id').distinct().count(), 2)

    def test_invalid_input_and_non_demo_scope_cannot_create_a_session(self):
        with self.settings(**self.config):
            self.assertEqual(self.redeem(csrf=False).status_code, 403)
            self.assertEqual(self.redeem(code='B' * 43).status_code, 401)
            with self.settings(DEMO_QR_EXPIRES_AT=self.current.isoformat()):
                self.assertEqual(self.redeem().status_code, 401)
            with self.settings(DEMO_QR_DATABASE='base-distinta'):
                self.assertEqual(self.redeem().status_code, 404)
            group = Group.objects.create(name='Grupo fuera del seed')
            self.user.groups.add(group)
            self.assertEqual(self.redeem().status_code, 401)
            self.user.groups.remove(group)
            other = Association.objects.create(name='Otra asociación')
            Vinculo.objects.create(user=self.user, scope_type='ASSOCIATION', association=other,
                                   profile='ASSOCIATION_ADMIN', valid_from=self.current)
            self.assertEqual(self.redeem().status_code, 401)
        self.assertFalse(SesionDispositivo.objects.exists())
