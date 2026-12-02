import hashlib
import json
from datetime import timedelta
from uuid import uuid4

from django.test import TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.models import SesionDispositivo
from apps.accounts.services import SESSION_TTL, _issue_session_tokens
from apps.accounts.test_helpers import authenticate_client
from apps.animals.models import Animal, Medicion
from apps.associations.models import Afiliacion, Association
from apps.auditing.retention import apply_retention
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo
from apps.storage.models import EvidenceFile, EvidenceLink

from .download_models import OfflineDownload


@override_settings(ALLOWED_HOSTS=['testserver'])
class OfflineDownloadsTests(TransactionTestCase):
    root = '/api/v1/offline/downloads/'

    def setUp(self):
        self.owner, self.ranch = seed_owner()
        self.animal, self.stay = seed_animal(self.owner, self.ranch, entry=timezone.localdate() - timedelta(days=1))
        self.client = APIClient()
        self.session = authenticate_client(self.client, self.owner)
        authorization = self.client.post('/api/v1/sync/authorization/', {
            'ranch_ids': [str(self.ranch.pk)], 'device_id': str(self.session.device_id),
            'sections': ['IDENTIFICATION', 'INVENTORY'],
        }, format='json')
        self.assertEqual(authorization.status_code, 201, authorization.content)
        self.selection = {'operation_id': str(uuid4()), 'ranch_id': str(self.ranch.pk),
                          'device_id': str(self.session.device_id), 'authorization_id': authorization.json()['data']['id'],
                          'sections': ['IDENTIFICATION'], 'animal_ids': [str(self.animal.pk)], 'include_photos': False}

    def prepare(self):
        response = self.client.post(self.root, self.selection, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()['data']

    def test_package_is_frozen_and_sha_matches_downloaded_bytes(self):
        manifest = self.prepare()
        self.assertEqual(manifest['coverage']['IDENTIFICATION']['state'], 'PARTIAL')
        self.assertEqual(manifest['counts']['IDENTIFICATION'], 1)
        self.assertEqual(manifest['parts'][0]['record_count'], 1)
        Animal.objects.filter(pk=self.animal.pk).update(breed_code='CAMBIA')

        part = self.client.get(f'{self.root}{manifest["download_id"]}/parts/1/')
        self.assertEqual(part.status_code, 200, part.content)
        self.assertIn('no-store', part['Cache-Control'])
        self.assertIn('X-Request-ID', part)
        self.assertEqual(hashlib.sha256(part.content).hexdigest(), manifest['parts'][0]['sha256'])
        self.assertEqual(len(part.content), manifest['parts'][0]['size_bytes'])
        records = json.loads(part.content)['records']
        self.assertEqual(records[0]['id'], str(self.animal.pk))
        self.assertEqual(records[0]['raza_codigo'], 'PELIBUEY')
        self.assertNotIn('sanidad', records[0])
        self.assertEqual(self.prepare(), manifest)

    def test_other_device_and_other_account_do_not_find_package(self):
        manifest = self.prepare()
        url = f'{self.root}{manifest["download_id"]}/'
        for account in (self.owner, seed_owner()[0]):
            client = APIClient()
            authenticate_client(client, account)
            self.assertEqual(client.get(url).status_code, 404)
            self.assertEqual(client.get(f'{url}parts/1/').status_code, 404)

    def test_changes_in_current_permission_invalidate_manifest_parts_and_confirmation(self):
        manifest = self.prepare()
        url = f'{self.root}{manifest["download_id"]}/'
        Vinculo.objects.filter(user=self.owner, ranch=self.ranch).update(access_revision=2)
        for route in (url, f'{url}parts/1/'):
            response = self.client.get(route)
            self.assertEqual(response.status_code, 409, response.content)
            self.assertEqual(response.json()['error']['code'], 'STATE_CONFLICT')
        self.assertEqual(self.client.post(f'{url}confirm/', {'operation_id': str(uuid4())}, format='json').status_code, 409)
        self.assertEqual(self.client.post(self.root, self.selection, format='json').status_code, 409)

    def test_confirmation_is_idempotent_and_expiry_does_not_regenerate_snapshot(self):
        manifest = self.prepare()
        url = f'{self.root}{manifest["download_id"]}/'
        payload = {'operation_id': str(uuid4())}
        first = self.client.post(f'{url}confirm/', payload, format='json')
        self.assertEqual(first.status_code, 200, first.content)
        self.assertIsNotNone(first.json()['data']['confirmed_at'])
        self.assertEqual(first.json()['data'], self.client.post(f'{url}confirm/', payload, format='json').json()['data'])
        self.assertEqual(self.client.get(f'{url}parts/2/').status_code, 404)
        OfflineDownload.objects.filter(pk=manifest['download_id']).update(expires_at=timezone.now())
        self.assertEqual(self.client.get(url).status_code, 409)
        self.assertEqual(self.client.post(self.root, self.selection, format='json').status_code, 409)
        self.assertEqual(OfflineDownload.objects.count(), 1)
        apply_retention()
        row = OfflineDownload.objects.get()
        self.assertFalse(row.manifest)
        self.assertFalse(row.parts.exists())
        self.assertEqual(self.client.post(self.root, self.selection, format='json').status_code, 409)

    def test_cross_ranch_animal_and_unissued_section_are_rejected(self):
        other, ranch = seed_owner()
        other_animal, _ = seed_animal(other, ranch, entry=timezone.localdate() - timedelta(days=1))
        response = self.client.post(self.root, {**self.selection, 'animal_ids': [str(other_animal.pk)]}, format='json')
        self.assertEqual(response.status_code, 404, response.content)
        response = self.client.post(self.root, {**self.selection, 'sections': ['HEALTH']}, format='json')
        self.assertEqual(response.status_code, 403, response.content)
        self.assertFalse(OfflineDownload.objects.exists())

    def test_web_admin_requires_current_institutional_field_grants_and_affiliation(self):
        admin, _ = seed_owner()
        now = timezone.now()
        association = Association.objects.create(name='Asociación QA')
        affiliation = Afiliacion.objects.create(ranch=self.ranch, association=association, status='ACTIVE',
            requested_by=self.owner, requested_at=now - timedelta(days=2), active_from=now - timedelta(days=1),
            shared_sections=['IDENTIFICATION', 'INVENTORY', 'BIRTHS', 'FILIATION', 'PROCEDURES'], terms_version='1.0')
        Vinculo.objects.create(user=admin, scope_type='ASSOCIATION', association=association, status='ACTIVE',
            profile='ASSOCIATION_ADMIN', profile_version='1.1', valid_from=now - timedelta(days=1),
            permissions=['animal.read', 'affiliation.read_shared'])
        session = SesionDispositivo.objects.create(user=admin, device_id=uuid4(), client_type='WEB', started_at=now,
                                                  absolute_expires_at=now + SESSION_TTL, last_user_activity_at=now)
        access, _, _ = _issue_session_tokens(session, now)
        client = APIClient()
        client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        sections = ['IDENTIFICATION', 'HEALTH']
        issued = client.post('/api/v1/sync/authorization/', {'ranch_ids': [str(self.ranch.pk)],
                             'device_id': str(session.device_id), 'sections': sections}, format='json')
        self.assertEqual(issued.status_code, 201, issued.content)
        data = {**self.selection, 'device_id': str(session.device_id), 'authorization_id': issued.json()['data']['id']}
        self.assertEqual(client.post(self.root, {**data, 'sections': sections}, format='json').status_code, 403)
        downloaded = client.post(self.root, data, format='json')
        self.assertEqual(downloaded.status_code, 201, downloaded.content)
        Afiliacion.objects.filter(pk=affiliation.pk).update(status='ENDED', ended_at=timezone.now())
        url = f'{self.root}{downloaded.json()["data"]["download_id"]}/'
        self.assertEqual(client.get(url).status_code, 409)

    def test_photos_reference_only_the_selected_resource_and_detect_replacement(self):
        now, file_id = timezone.now(), uuid4()
        photo = EvidenceFile.objects.create(id=file_id, ranch=self.ranch, uploader=self.owner, purpose='ANIMAL',
            status='AVAILABLE', content_type='image/jpeg', input_sha256='a' * 64, stored_sha256='b' * 64,
            size_bytes=100, confirmed_at=now, object_key='synthetic/photo-v1', object_version='synthetic-version')
        link = EvidenceLink.objects.create(file=photo, ranch=self.ranch, purpose='ANIMAL', animal=self.animal, linked_at=now)
        self.selection['include_photos'] = True
        manifest = self.prepare()
        self.assertEqual(manifest['files'], [{'file_id': str(file_id), 'version': 1, 'size_bytes': 100, 'sha256': 'b' * 64}])
        url = f'{self.root}{manifest["download_id"]}/parts/1/'
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        refs = [record for record in json.loads(response.content)['records'] if record.get('tipo') == 'PHOTO_REFERENCE']
        self.assertEqual([ref['animal_id'] for ref in refs], [str(self.animal.pk)])
        self.assertNotIn(b'synthetic-version', response.content)
        EvidenceLink.objects.filter(pk=link.pk).update(unlinked_at=timezone.now())
        self.assertEqual(self.client.get(url).status_code, 409)

    def test_parts_contain_at_most_one_hundred_exact_records(self):
        Medicion.objects.bulk_create([Medicion(animal=self.animal, stay=self.stay, type='WEIGHT', unit='kg',
            effective_date=timezone.localdate(), value=30 + index / 100, responsible=self.owner) for index in range(105)])
        self.selection['sections'] = ['INVENTORY']
        manifest = self.prepare()
        self.assertEqual(manifest['counts']['INVENTORY'], 106)
        self.assertEqual([part['record_count'] for part in manifest['parts']], [100, 6])
        for part in manifest['parts']:
            received = self.client.get(f'{self.root}{manifest["download_id"]}/parts/{part["part_number"]}/')
            self.assertEqual(received.status_code, 200, received.content)
            self.assertEqual(hashlib.sha256(received.content).hexdigest(), part['sha256'])
            self.assertEqual(len(json.loads(received.content)['records']), part['record_count'])
