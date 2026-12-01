"""Consolidation, canonical ancestry and institutional review regression cases.

These cases were written during review and have not been executed by the assistant.
"""
from uuid import uuid4
from django.test import TestCase
from apps.core.test_integrated_domains import seed_animal
from apps.reproduction.test_duplicados import BaseDuplicados, ficha
from apps.reproduction.correction_models import AnimalIdentityAlias, AnimalConsolidationRequest
from apps.animals.domain_models import Parentage
from apps.animals.identities import canonical_id, family_ids
from apps.reproduction.models import Parto
from apps.reproduction.reservation_models import BirthReview


class CanonicalIdentityTests(BaseDuplicados, TestCase):
    def setUp(self):
        self.preparar()
        self.duplicate, _ = seed_animal(self.duena, self.rancho, 'QA-DUPLICADA')

    def request_body(self):
        return {'operation_id': str(uuid4()), 'kind': 'ANIMAL_CONSOLIDATION',
            'resource_id': str(self.duplicate.pk), 'resource_version': self.duplicate.version,
            'proposed_changes': {'canonical_animal_id': str(self.madre.pk),
                'duplicate_animal_id': str(self.duplicate.pk), 'canonical_version': self.madre.version,
                'duplicate_version': self.duplicate.version},
            'motivo': 'Dos fichas documentan el mismo animal según revisión de campo',
            'sin_evidencia_motivo': 'No se conserva fotografía del registro histórico original'}

    def admit(self):
        creation = self.client.post(f'{self.raiz}/correction-requests/', self.request_body(), format='json')
        self.assertEqual(creation.status_code, 201, creation.content)
        row = creation.json()['data']
        body = {'operation_id': str(uuid4()), 'base_version': row['version'], 'decision': 'APPROVE',
            'resource_version': self.duplicate.version,
            'motivo': 'Identidad única corroborada por el dueño del rancho'}
        result = self.client.post(f'{self.raiz}/correction-requests/{row["id"]}/resolve/', body, format='json')
        self.assertEqual(result.status_code, 200, result.content)
        return result, body, row

    def test_alias_preserves_descendants_and_blocks_new_duplicate_captures(self):
        child, _ = seed_animal(self.duena, self.rancho, 'QA-DESCENDIENTE')
        edge = Parentage.objects.create(animal=child, ranch=self.rancho, role='MOTHER', kind='INTERNAL',
            parent=self.duplicate, certainty='DECLARED', created_by=self.duena)
        self.admit()
        edge.refresh_from_db()
        self.assertEqual(edge.parent_id, self.duplicate.pk)  # Historical FK is preserved.
        self.assertEqual(canonical_id(edge.parent_id), self.madre.pk)
        self.assertIn(self.duplicate.pk, family_ids(self.madre.pk, self.rancho.pk))
        detail = self.client.get(f'{self.raiz}/animals/{self.duplicate.pk}/')
        self.assertEqual(detail.json()['data']['canonical_animal_id'], str(self.madre.pk))
        genealogy = self.client.get(f'{self.raiz}/animals/{child.pk}/genealogy/')
        maternal = next(row for row in genealogy.json()['data']['vinculos'] if row['rol'] == 'MOTHER')
        self.assertEqual(maternal['progenitor_id'], str(self.madre.pk))
        self.assertEqual(maternal['historical_parent_id'], str(self.duplicate.pk))
        rejected = self.enviar(self.cuerpo([ficha('QA-NUEVA')], madre_id=str(self.duplicate.pk)))
        self.assertEqual(rejected.status_code, 409, rejected.content)

    def test_contradictory_identity_and_ancestry_cycle_cannot_be_consolidated(self):
        Parentage.objects.create(animal=self.madre, ranch=self.rancho, role='MOTHER', kind='INTERNAL',
            parent=self.duplicate, certainty='DECLARED', created_by=self.duena)
        created = self.client.post(f'{self.raiz}/correction-requests/', self.request_body(), format='json')
        row = created.json()['data']
        body = {'operation_id': str(uuid4()), 'base_version': 1, 'decision': 'APPROVE',
            'resource_version': 1,
            'motivo': 'Se revisa expresamente la identidad propuesta en este ensayo'}
        result = self.client.post(f'{self.raiz}/correction-requests/{row["id"]}/resolve/', body, format='json')
        self.assertEqual(result.status_code, 400, result.content)
        self.assertFalse(AnimalIdentityAlias.objects.exists())
        self.assertEqual(AnimalConsolidationRequest.objects.get(pk=row['id']).status, 'PENDING')

    def test_resolution_replay_does_not_create_another_alias(self):
        first, body, row = self.admit()
        replay = self.client.post(f'{self.raiz}/correction-requests/{row["id"]}/resolve/', body, format='json')
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(first.json()['data'], replay.json()['data'])
        self.assertEqual(AnimalIdentityAlias.objects.count(), 1)


class InstitutionalAdmissionTests(BaseDuplicados, TestCase):
    def setUp(self):
        self.preparar()
        self.afiliar()
        self.admin, self.admin_client = self.administradora()

    def test_institutional_capture_can_be_admitted_and_replayed_without_another_birth(self):
        body = self.cuerpo([ficha('QA-CRIA-REVISION')])
        capture = self.enviar(body)
        self.assertEqual(capture.status_code, 202, capture.content)
        row = capture.json()['data']
        values = {'operation_id': str(uuid4()), 'base_version': row['version'], 'decision': 'APPROVE',
            'motivo': 'Se admite la captura histórica tras revisar la documentación'}
        result = self.admin_client.post(f'{self.raiz}/birth-reviews/{row["id"]}/resolve/', values, format='json')
        self.assertEqual(result.status_code, 200, result.content)
        replay = self.enviar(body)
        self.assertEqual(replay.status_code, 201, replay.content)
        self.assertEqual(Parto.objects.count(), 1)
        self.assertEqual(replay.json()['meta']['receipt']['status'], 'EVIDENCE_PENDING')
        self.assertEqual(BirthReview.objects.get(pk=row['id']).status, 'CONFIRMED')

    def test_rejected_institutional_capture_keeps_its_rejection_on_retry(self):
        body = self.cuerpo([ficha('QA-CRIA-RECHAZADA')])
        capture = self.enviar(body)
        row = capture.json()['data']
        values = {'operation_id': str(uuid4()), 'base_version': row['version'], 'decision': 'REJECT',
            'motivo': 'La captura no corresponde al expediente documentado del rancho'}
        result = self.admin_client.post(f'{self.raiz}/birth-reviews/{row["id"]}/resolve/', values, format='json')
        self.assertEqual(result.status_code, 200, result.content)
        replay = self.enviar(body)
        self.assertEqual(replay.status_code, 409, replay.content)
        self.assertEqual(replay.json()['meta']['receipt']['status'], 'REJECTED')
        self.assertFalse(Parto.objects.exists())
