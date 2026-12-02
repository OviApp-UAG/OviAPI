import json
from io import StringIO
from uuid import uuid4

from django.conf import settings
from django.core.management import call_command
from django.db import connection
from django.middleware.csrf import _get_new_csrf_string
from django.test import TestCase, override_settings
from rest_framework.test import APIClient

from apps.accounts.tests import EntregaMemoria


@override_settings(
    CONTACT_VERIFICATION_REQUIRED=True,
    PRIVACY_NOTICE_VERSION='aviso-demo-sintetico',
    AFFILIATION_TERMS_VERSION='afiliacion-demo-sintetica',
    VERIFICATION_DELIVERY_BACKEND='apps.accounts.tests.EntregaMemoria',
)
class DemoPortalTests(TestCase):
    def data(self, response, status):
        self.assertEqual(response.status_code, status, response.content)
        return response.json()['data']

    def test_registered_and_verified_account_can_use_demo_seed_in_both_client_scopes(self):
        EntregaMemoria.clear()
        self.addCleanup(EntregaMemoria.clear)
        email = 'productor.demo@example.test'
        phone = '+12025550123'
        password = 'Frase larga para un caso sintetico de OviAPI'
        mobile = APIClient()
        self.data(mobile.post('/api/v1/auth/register/', {
            'nombre': 'Persona sintética DEMO', 'telefono': phone, 'email': email, 'password': password,
            'privacy_notice_version': settings.PRIVACY_NOTICE_VERSION, 'privacy_accepted': True,
        }, format='json'), 201)
        credentials = {'identifier': email, 'password': password, 'device_id': str(uuid4())}
        access = self.data(mobile.post('/api/v1/auth/login/', {**credentials, 'client_type': 'MOBILE'},
                                      format='json'), 200)['access_token']
        mobile.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        self.assertEqual(mobile.get('/api/v1/ranches/').status_code, 403)
        challenge = self.data(mobile.post('/api/v1/auth/phone-verifications/', {'telefono': phone}, format='json'), 202)
        self.data(mobile.post(f"/api/v1/auth/verifications/{challenge['challenge_id']}/confirm/", {
            'code': EntregaMemoria.last_code(),
        }, format='json'), 200)
        challenge = self.data(mobile.post('/api/v1/auth/email-verifications/', {'email': email}, format='json'), 202)
        self.data(mobile.post(f"/api/v1/auth/verifications/{challenge['challenge_id']}/confirm/", {
            'code': EntregaMemoria.last_code(),
        }, format='json'), 200)

        with connection.cursor() as cursor:
            cursor.execute('SELECT current_database()')
            database, = cursor.fetchone()
        output = StringIO()
        call_command('seed_portal_demo', email=email, database_name=database, confirm_demo=True, stdout=output)
        seed = json.loads(output.getvalue())
        self.assertEqual(seed['resultado'], 'cargado')
        output = StringIO()
        call_command('seed_portal_demo', email=email, database_name=database, confirm_demo=True, stdout=output)
        self.assertEqual(json.loads(output.getvalue())['resultado'], 'ya_cargado')
        own_ranch = seed['rancho_propio']
        ranches = self.data(mobile.get('/api/v1/ranches/'), 200)
        self.assertIn(own_ranch, {item['id'] for item in ranches})
        ranch_url = f'/api/v1/ranches/{own_ranch}'
        self.data(mobile.get(f'{ranch_url}/inventory/'), 200)
        animals = self.data(mobile.get(f'{ranch_url}/animals/'), 200)
        self.assertTrue(animals)
        animal_url = f"{ranch_url}/animals/{animals[0]['id']}"
        self.data(mobile.get(f'{animal_url}/treatments/'), 200)
        self.data(mobile.get(f'{animal_url}/pregnancies/'), 200)
        offline = self.data(mobile.post('/api/v1/sync/authorization/', {
            'ranch_ids': [own_ranch], 'device_id': credentials['device_id'], 'sections': ['INVENTORY'],
        }, format='json'), 201)
        self.assertIn(own_ranch, offline['scopes'])

        web = APIClient(enforce_csrf_checks=True)
        web_credentials = {**credentials, 'device_id': str(uuid4()), 'client_type': 'WEB'}
        self.assertEqual(web.post('/api/v1/auth/login/', web_credentials, format='json').status_code, 403)
        csrf = _get_new_csrf_string()
        web.cookies[settings.CSRF_COOKIE_NAME] = csrf
        login = self.data(web.post('/api/v1/auth/login/', web_credentials, format='json', HTTP_X_CSRFTOKEN=csrf), 200)
        web.credentials(HTTP_AUTHORIZATION=f"Bearer {login['access_token']}")
        north = seed['asociaciones'][0]
        inbox = self.data(web.get(f'/api/v1/associations/{north}/affiliation-requests/'), 200)
        self.assertTrue(inbox)
        shared = self.data(web.get(f'/api/v1/associations/{north}/ranches/'), 200)
        self.assertTrue(shared)
        self.assertNotIn(own_ranch, {item.get('ranch_id', item.get('id')) for item in shared})
        archive = seed['afiliacion_archivada']
        self.data(web.get(f'/api/v1/associations/{north}/archives/{archive}/'), 200)
        self.assertEqual(web.get(f'/api/v1/associations/{seed["asociaciones"][1]}/archives/{archive}/').status_code, 404)
