"""Regression tests for the private delivery of already-declared photos."""
from uuid import uuid4

from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.animals.models import Animal, EstanciaAnimal
from apps.core.domain import ranch_today
from apps.synchronization.models import Operacion

from . import almacen_memoria
from .models import EvidenceFile, EvidenceLink
from .test_evidencias import Escenario, RUTA_ARCHIVOS, crear_cuenta, crear_rancho, cliente_de, huella, jpeg


@override_settings(EVIDENCE_STORAGE_BACKEND=almacen_memoria.RUTA)
class HistoricalEvidenceTests(Escenario, TestCase):
    def setUp(self):
        self.preparar()
        self.worker, self.link, _ = self.miembro(['animal.capture'])
        self.client = APIClient()
        self.session = authenticate_client(self.client, self.worker)
        self.photo = jpeg()
        self.file_id, self.parent_id, self.upload_id = uuid4(), uuid4(), uuid4()
        self.url = f'/api/v1/sync/operations/{self.parent_id}/evidence/'

    def capture(self, *, after_revocation=False):
        auth = self.client.post('/api/v1/sync/authorization/', {'device_id': str(self.session.device_id),
            'ranch_ids': [str(self.ranch.pk)], 'sections': ['INVENTORY']}, format='json')
        self.assertEqual(auth.status_code, 201, auth.content)
        grant = auth.json()['data']
        day = ranch_today(self.ranch)
        entry = {'folio': 'CAPTURA-HISTORICA', 'sexo': 'FEMALE', 'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO',
            'fecha_ingreso': day.isoformat(), 'propietario_id': str(self.owner.public_id), 'motivo_ingreso': 'PURCHASE',
            'fecha_nacimiento': '2024-01-01', 'peso_actual_kg': 32, 'fecha_peso': day.isoformat(),
            'faltantes': [{'field': 'evidence_ids', 'motivo': 'Foto pendiente por conectividad',
                           'responsable_id': str(self.worker.public_id)}]}
        envelope = {'operation_id': str(self.parent_id), 'authorization_id': grant['id'],
            'device_id': str(self.session.device_id), 'ranch_id': str(self.ranch.pk), 'kind': 'ANIMAL_CREATE',
            'resource_id': None, 'base_version': None, 'fecha_efectiva': day.isoformat(), 'payload': entry,
            'declared_evidence': [{'file_id': str(self.file_id), 'sha256': huella(self.photo)}],
            'capture_context': {'declared_at': grant['server_reference_at'], 'server_reference_at': grant['server_reference_at'],
                'monotonic_elapsed_ms': 0, 'boot_context_id': str(uuid4()), 'time_confidence': 'CONTRASTABLE'}}
        if after_revocation:
            self.revoke()
        response = self.client.post('/api/v1/sync/operations/', envelope, format='json')
        self.assertEqual(response.status_code, 202 if after_revocation else 201, response.content)
        return envelope, Operacion.objects.get(author=self.worker, operation_id=self.parent_id)

    def revoke(self):
        self.link.status, self.link.valid_until = 'REVOKED', timezone.now()
        self.link.save(update_fields=['status', 'valid_until'])

    def upload(self, *, client=None, file_id=None, photo=None):
        return (client or self.client).post(self.url, {'operation_id': str(self.upload_id),
            'file_id': str(file_id or self.file_id), 'file': SimpleUploadedFile('qa.jpg', photo or self.photo,
                content_type='image/jpeg')}, format='multipart')

    def test_file_is_not_a_read_grant_and_receipt_is_durable(self):
        envelope, capture = self.capture()
        self.assertEqual(self.upload().status_code, 404)
        self.revoke()

        changed = {**envelope, 'declared_evidence': [{'file_id': str(self.file_id), 'sha256': 'a' * 64}]}
        conflict = self.client.post('/api/v1/sync/operations/', changed, format='json')
        self.assertEqual(conflict.status_code, 409, conflict.content)
        self.assertEqual(self.upload(file_id=uuid4()).status_code, 404)
        self.assertEqual(self.upload(photo=jpeg(color=(40, 40, 150))).status_code, 400)
        self.assertFalse(EvidenceFile.objects.filter(pk=self.file_id).exists())
        self.assertEqual(self.upload(client=cliente_de(crear_cuenta('Otra cuenta QA'))).status_code, 404)
        self.assertEqual(self.upload(client=cliente_de(self.worker)).status_code, 404)

        almacen_memoria.AlmacenMemoria.fallos_al_guardar = 1
        unavailable = self.upload()
        self.assertEqual(unavailable.status_code, 503, unavailable.content)
        self.assertFalse(EvidenceLink.objects.filter(file_id=self.file_id).exists())
        self.assertFalse(Operacion.objects.filter(author=self.worker, operation_id=self.upload_id).exists())

        first, repeated = self.upload(), self.upload()
        self.assertEqual((first.status_code, repeated.status_code), (201, 201), first.content)
        receipt = first.json()['meta']['receipt']
        self.assertEqual(first.json()['data'], receipt)
        self.assertEqual(repeated.json()['data'], receipt)
        self.assertEqual(set(receipt), {'operation_id', 'status', 'received_at', 'restricted_channel', 'purge_local_copy'})
        self.assertEqual(receipt['status'], 'CONFIRMED')
        self.assertTrue(receipt['purge_local_copy'])
        self.assertEqual(EvidenceLink.objects.get(file_id=self.file_id).animal_id, capture.resource_id)
        self.assertEqual(almacen_memoria.AlmacenMemoria.escrituras, 1)
        self.assertEqual(self.client.get(f'/api/v1/sync/operations/{self.upload_id}/').json()['data'], receipt)
        denied = self.client.post(f'{RUTA_ARCHIVOS}{self.file_id}/download/', {}, format='json')
        self.assertEqual(denied.status_code, 404, denied.content)

    def test_receipt_of_online_upload_is_recovered_when_response_was_lost(self):
        _, capture = self.capture()
        online = self.subir(self.photo, capture.resource_id, 'PURCHASE', file_id=self.file_id,
                            operation_id=self.upload_id, client=self.client)
        self.assertEqual(online.status_code, 201, online.content)
        self.revoke()
        historical = self.upload()
        self.assertEqual(historical.status_code, 201, historical.content)
        receipt = historical.json()['data']
        self.assertEqual(receipt['operation_id'], str(self.upload_id))
        self.assertNotIn('resource_id', receipt)
        self.assertEqual(self.client.get(f'/api/v1/sync/operations/{self.upload_id}/').json()['data'], receipt)
        self.assertEqual(almacen_memoria.AlmacenMemoria.escrituras, 1)

    def test_upload_started_online_can_finish_with_original_identity_after_revocation(self):
        _, capture = self.capture()
        almacen_memoria.AlmacenMemoria.perder_respuesta = True
        interrupted = self.subir(self.photo, capture.resource_id, 'ANIMAL', file_id=self.file_id,
                                 operation_id=self.upload_id, client=self.client)
        self.assertEqual(interrupted.status_code, 503, interrupted.content)
        self.assertEqual(EvidenceFile.objects.get(pk=self.file_id).status, 'UPLOADING')
        self.revoke()

        finished = self.upload()
        self.assertEqual(finished.status_code, 201, finished.content)
        self.assertEqual(EvidenceLink.objects.get(file_id=self.file_id).animal_id, capture.resource_id)
        self.assertEqual(almacen_memoria.AlmacenMemoria.escrituras, 1)

    def test_historical_attachment_after_transfer_preserves_the_current_animal(self):
        _, capture = self.capture()
        animal = Animal.objects.get(pk=capture.resource_id)
        original_version = animal.version
        self.revoke()
        day = ranch_today(self.ranch)
        EstanciaAnimal.objects.filter(animal=animal, ranch=self.ranch).update(status='CLOSED', exit_date=day)
        owner, destination = crear_rancho('Destino sintético')
        EstanciaAnimal.objects.create(animal=animal, ranch=destination, custodian=owner, entry_date=day,
                                      entry_reason='TRANSFER')

        uploaded = self.upload()
        self.assertEqual(uploaded.status_code, 201, uploaded.content)
        animal.refresh_from_db()
        self.assertEqual(animal.version, original_version)
        self.assertFalse(animal.evidence.exists())
        link = EvidenceLink.objects.get(file_id=self.file_id)
        self.assertEqual((link.ranch_id, link.animal_id), (self.ranch.pk, animal.pk))
        self.assertEqual(self.upload().json()['data'], uploaded.json()['data'])
        parent = self.client.get(f'/api/v1/sync/operations/{self.parent_id}/')
        self.assertEqual(parent.json()['data']['status'], 'CONFIRMED')

    def test_history_is_reviewed_before_accepting_bytes(self):
        _, capture = self.capture(after_revocation=True)
        waiting = self.upload()
        self.assertEqual(waiting.status_code, 409, waiting.content)
        self.assertFalse(EvidenceFile.objects.filter(pk=self.file_id).exists())

        reviewer = cliente_de(self.owner)
        decision = reviewer.post(f'/api/v1/sync/reviews/{capture.pk}/resolve/', {
            'operation_id': str(uuid4()), 'base_version': capture.version, 'decision': 'ADMIT',
            'reason': 'Captura contrastada antes de retirar el acceso.',
        }, format='json')
        self.assertEqual(decision.status_code, 200, decision.content)
        self.assertEqual(decision.json()['data']['decision'], 'ADMIT')
        capture.refresh_from_db()
        self.assertIsNotNone(capture.resource_id)
        self.assertEqual(Animal.objects.get(pk=capture.resource_id).created_by_id, self.worker.pk)
        uploaded = self.upload()
        self.assertEqual(uploaded.status_code, 201, uploaded.content)
        self.assertNotIn('resource_id', uploaded.json()['data'])
        self.assertEqual(EvidenceLink.objects.get(file_id=self.file_id).animal_id, capture.resource_id)
