"""Consolidation, canonical ancestry and institutional review regression cases.

These cases were written during review and have not been executed by the assistant.
"""
from uuid import uuid4
from django.test import TestCase
from apps.accounts.access_policy import PermissionCode
from apps.associations.models import Association
from apps.core.test_integrated_domains import seed_animal
from apps.ranches.models import Vinculo
from apps.reproduction.test_duplicados import BaseDuplicados, ficha
from apps.reproduction.correction_models import AnimalIdentityAlias, AnimalConsolidationRequest
from apps.animals.domain_models import Parentage
from apps.animals.identities import canonical_id, family_ids
from apps.reproduction.models import Parto
from apps.reproduction.reservation_models import BirthReview
from apps.synchronization.models import Operacion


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

    def test_institutional_consolidation_resolves_only_under_the_active_association(self):
        self.afiliar()
        reviewer, client = self.administradora()
        actual_link = Vinculo.objects.get(user=reviewer, association=self.asociacion)
        other = Association.objects.create(name='Otra asociación QA')
        Vinculo.objects.create(user=reviewer, association=other, scope_type='ASSOCIATION',
            profile='ASSOCIATION_ADMIN', permissions=[PermissionCode.CORRECTION_RESOLVE.value],
            valid_from=actual_link.valid_from)
        creation = self.client.post(f'{self.raiz}/correction-requests/', self.request_body(), format='json')
        self.assertEqual(creation.status_code, 201, creation.content)
        row = creation.json()['data']
        decision = {'decision': 'APPROVE', 'operation_id': str(uuid4()), 'base_version': row['version'],
            'resource_version': self.duplicate.version, 'motivo': 'Se corrobora la ficha animal repetida en la revisión'}
        suffix = f'/ranches/{self.rancho.pk}/correction-requests/{row["id"]}/resolve/'
        wrong = f'/api/v1/associations/{other.pk}{suffix}'
        active = f'/api/v1/associations/{self.asociacion.pk}{suffix}'
        self.assertEqual(client.post(wrong, decision, format='json').status_code, 404)
        self.assertFalse(Operacion.objects.filter(operation_id=decision['operation_id']).exists())
        result = client.post(active, decision, format='json')
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()['data']['status'], 'APPROVED')
        self.assertEqual(AnimalIdentityAlias.objects.count(), 1)


class InstitutionalAdmissionTests(BaseDuplicados, TestCase):
    def setUp(self):
        self.preparar()
        self.afiliar()
        self.admin, self.admin_client = self.administradora()

    def test_institutional_birth_list_and_resolution_validate_association(self):
        capture = self.enviar(self.cuerpo([ficha('QA-CRIA-AMBITO')]))
        self.assertEqual(capture.status_code, 202, capture.content)
        row = capture.json()['data']
        other = Association.objects.create(name='Otra asociación de capturas QA')
        link = Vinculo.objects.get(user=self.admin, association=self.asociacion)
        Vinculo.objects.create(user=self.admin, association=other, scope_type='ASSOCIATION',
            profile='ASSOCIATION_ADMIN', permissions=link.permissions, valid_from=link.valid_from)
        base = f'/api/v1/associations/{self.asociacion.pk}'
        foreign = f'/api/v1/associations/{other.pk}'
        inbox = self.admin_client.get(f'{base}/birth-reviews/')
        self.assertEqual(inbox.status_code, 200, inbox.content)
        self.assertEqual([(item['id'], item['association_id']) for item in inbox.json()['data']],
            [(row['id'], str(self.asociacion.pk))])
        (presented,) = inbox.json()['data']
        self.assertEqual(presented['madre_folio'], 'QA-MADRE-001')
        self.assertEqual(presented['captura']['actor_name'], self.duena.nombre)
        self.assertEqual(self.admin_client.get(f'{foreign}/birth-reviews/').json()['data'], [])
        suffix = f'/ranches/{self.rancho.pk}/birth-reviews/{row["id"]}/resolve/'
        payload = {'base_version': row['version'], 'decision': 'REJECT', 'operation_id': str(uuid4()),
                   'motivo': 'La fecha del expediente no coincide con la captura presentada.'}
        self.assertEqual(self.admin_client.post(f'{foreign}{suffix}', payload, format='json').status_code, 404)
        valid = self.admin_client.post(f'{base}{suffix}', payload, format='json')
        self.assertEqual(valid.status_code, 200, valid.content)
        self.assertEqual(BirthReview.objects.get(pk=row['id']).status, 'REJECTED')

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
