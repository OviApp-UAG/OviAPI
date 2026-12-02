"""Etapa 1 de API-026. Requiere una base PostgreSQL de pruebas aislada."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Event, local
from unittest import skipUnless
from unittest.mock import patch
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.db import connection, connections, transaction
from django.test import TestCase, TransactionTestCase, tag
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PermissionCode
from apps.accounts.test_helpers import authenticate_client
from apps.animals.capture_models import CorralAssignment
from apps.animals.models import Animal, Corral, EstanciaAnimal, FolioEstancia, Medicion
from apps.associations.models import Afiliacion, Association
from apps.auditing.models import Auditoria
from apps.core import domain
from apps.core.exceptions import StateConflict, VersionConflict
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo
from apps.storage.models import EvidenceFile, EvidenceLink
from apps.synchronization.models import Operacion
from . import birth_changes, birth_requests
from .correction_models import AnimalConsolidationRequest, AnimalIdentityAlias, BirthCorrectionRequest
from .models import CriaParto, Parto
from .test_parto_atomico import BaseParto, ficha


class API026Fixture(BaseParto):
    def setUp(self):
        self.preparar()
        self.parto = Parto.objects.get(pk=self.confirmar(self.cuerpo(
            [ficha('QA-026-A'), ficha('QA-026-B')],
        ))['data']['id'])
        self.affiliation = Afiliacion.objects.create(
            ranch=self.rancho, association=Association.objects.create(name='API-026 QA'),
            status='ACTIVE', active_from=timezone.now() - timedelta(days=1),
            requested_at=timezone.now() - timedelta(days=2), requested_by=self.duena,
            terms_version='qa',
        )
        self.reviewer = get_user_model().objects.create_user(
            nombre='Revisor QA 026', phone='+12025550879', phone_verified=True,
        )
        self.reviewer_link = Vinculo.objects.create(
            user=self.reviewer, scope_type='ASSOCIATION',
            association=self.affiliation.association, profile='ASSOCIATION_ADMIN',
            permissions=[PermissionCode.CORRECTION_RESOLVE.value],
            valid_from=timezone.now() - timedelta(days=1),
        )
        self.reviewer_client = APIClient()
        authenticate_client(self.reviewer_client, self.reviewer)
        self.collection = f'{self.raiz}/correction-requests/'

    def birth(self):
        self.parto.refresh_from_db()
        return self.parto

    def proposal(self, birth, changes=None, **fields):
        response = self.client.post(self.collection, {
            'operation_id': str(uuid4()), 'kind': 'BIRTH_CORRECTION',
            'resource_id': str(birth.pk), 'resource_version': birth.version,
            'proposed_changes': changes or [{'field': 'fecha_efectiva', 'value': '2026-11-09'}],
            'motivo': 'Se revisó la libreta del rancho.',
            'sin_evidencia_motivo': 'El registro original no conserva una fotografía.',
            **fields,
        }, format='json')
        return response

    def request(self, birth, changes=None):
        response = self.proposal(birth, changes)
        self.assertEqual(response.status_code, 201, response.content)
        return BirthCorrectionRequest.objects.get(pk=response.json()['data']['id'])

    def decision(self, row, **fields):
        return {
            'operation_id': str(uuid4()), 'base_version': row.version,
            'resource_version': (row.duplicate_version if isinstance(row, AnimalConsolidationRequest)
                                 else row.resource_version),
            'decision': 'APPROVE',
            'motivo': 'Se verificó la propuesta y su documentación.',
            **fields,
        }

    def resolve(self, row, command=None, client=None, collection=None):
        return (client or self.reviewer_client).post(
            f'{collection or self.collection}{row.pk}/resolve/',
            command if command is not None else self.decision(row), format='json',
        )

    def expect_error(self, response, status, code):
        self.assertEqual(response.status_code, status, response.content)
        self.assertEqual(response.json()['error']['code'], code)

    def snapshot(self, birth):
        children = CriaParto.objects.filter(birth=birth)
        animals = Animal.objects.filter(pk__in=children.values('animal_id'))
        stays = EstanciaAnimal.objects.filter(animal__in=animals)
        tables = {
            'birth': Parto.objects.filter(pk=birth.pk), 'children': children,
            'animals': animals, 'stays': stays, 'folios': FolioEstancia.objects.filter(estancia__in=stays),
            'weights': Medicion.objects.filter(animal__in=animals),
            'corral_assignments': CorralAssignment.objects.filter(animal__in=animals),
            'requests': BirthCorrectionRequest.objects.filter(birth=birth),
            'audit': Auditoria.objects.all(), 'operations': Operacion.objects.all(),
        }
        return {name: list(query.order_by('pk').values()) for name, query in tables.items()}

    def annulment(self, child):
        return [{'field': 'anular_crias', 'value': [
            {'animal_id': str(child.pk), 'base_version': child.version},
        ]}]

    def assign_corral(self, child, corral=None):
        response = self.client.post(f'{self.raiz}/animals/{child.pk}/corral-assignments/', {
            'operation_id': str(uuid4()), 'base_version': child.version,
            'fecha_efectiva': '2026-11-10', 'responsable_id': str(self.duena.public_id),
            'corral_id': str(corral.pk) if corral else None,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        child.refresh_from_db()

    def capture_later_weight(self, child, operation_id):
        return self.client.post(f'{self.raiz}/animals/{child.pk}/weights/', {
            'operation_id': str(operation_id), 'fecha_efectiva': '2026-11-11',
            'responsable_id': str(self.duena.public_id), 'peso_kg': 4,
        }, format='json')

    def annul_child(self, birth):
        link = birth.crias.order_by('pk').first()
        child_id = link.animal_id
        folio = FolioEstancia.objects.get(estancia__animal_id=child_id)
        row = self.request(birth, self.annulment(link.animal))
        response = self.resolve(row)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data']['resource']['nacidos_vivos'], 1)
        self.assertEqual(Animal.objects.get(pk=child_id).registry_status, 'ANNULLED')
        self.assertTrue(birth.crias.filter(pk=link.pk, animal_id=child_id).exists())
        folio.refresh_from_db()
        self.assertEqual(folio.status, 'ANNULLED')
        self.assertEqual(folio.estancia.status, 'ANNULLED')
        return folio

    def purchase(self, folio, ranch=None, owner=None, client=None):
        return (client or self.client).post(f'/api/v1/ranches/{(ranch or self.rancho).pk}/animals/', {
            'operation_id': str(uuid4()), 'folio': folio,
            'sexo': 'FEMALE', 'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO',
            'fecha_ingreso': '2026-11-10', 'fecha_nacimiento': '2025-11-10',
            'propietario_id': str((owner or self.duena).public_id), 'motivo_ingreso': 'PURCHASE',
            'peso_actual_kg': 30, 'fecha_peso': '2026-11-10',
            'faltantes': [{'field': 'evidence_ids', 'motivo': 'No se dispone de la imagen histórica.',
                           'responsable_id': str((owner or self.duena).public_id)}],
        }, format='json')

    def capture_reusing_folio(self, folio):
        # Fixture de ámbito independiente como en el caso de salida de API-013.
        Afiliacion.objects.filter(pk=self.affiliation.pk).update(
            status='ENDED', ended_at=timezone.now(),
        )
        return self.enviar(self.cuerpo([ficha(folio.folio.lower())], fecha_efectiva='2026-11-11'))


class API026ResolutionTests(API026Fixture, TestCase):
    def test_rejection_leaves_resources_intact_and_terminal(self):
        birth = self.birth()
        row = self.request(birth)
        before = self.snapshot(birth)
        command = self.decision(row, decision='REJECT')
        response = self.resolve(row, command)
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()
        self.assertIsNone(result['data']['resource'])
        self.assertEqual(result['data']['request']['status'], 'REJECTED')
        self.assertEqual(result['meta']['receipt']['status'], 'CONFIRMED')
        after = self.snapshot(birth)
        for table in ('birth', 'children', 'animals', 'stays', 'folios', 'weights'):
            self.assertEqual(before[table], after[table], table)
        row.refresh_from_db()
        self.assertEqual(row.resolved_by_id, self.reviewer.pk)
        self.assertEqual(row.decision_reason, command['motivo'])
        self.expect_error(self.resolve(row), 409, 'STATE_CONFLICT')
        self.assertEqual(self.snapshot(birth), after)

    def test_invalid_reason_and_stale_request_leave_no_writes(self):
        birth = self.birth()
        row = self.request(birth)
        before = self.snapshot(birth)
        self.expect_error(self.resolve(row, self.decision(row, motivo='Breve')), 400, 'VALIDATION_ERROR')
        self.expect_error(self.resolve(row, self.decision(row, base_version=row.version + 1)), 409, 'VERSION_CONFLICT')
        self.assertEqual(self.snapshot(birth), before)

    def test_replay_and_changed_fingerprint_do_not_repeat_audit(self):
        birth = self.birth()
        row = self.request(birth)
        command = self.decision(row)
        first = self.resolve(row, command)
        self.assertEqual(first.status_code, 200, first.content)
        after = self.snapshot(birth)
        replay = self.resolve(row, command)
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay.json()['data'], first.json()['data'])
        self.assertEqual(replay.json()['meta']['receipt'], first.json()['meta']['receipt'])
        self.expect_error(self.resolve(row, {**command, 'decision': 'REJECT'}), 409, 'IDEMPOTENCY_CONFLICT')
        self.expect_error(self.resolve(row), 409, 'STATE_CONFLICT')
        self.assertEqual(self.snapshot(birth), after)
        operation = Operacion.objects.get(operation_id=command['operation_id'])
        audit = Auditoria.objects.get(operation=operation, resource_id=row.pk, action='RESOLVE')
        self.assertEqual((audit.actor_id, audit.before_version, audit.after_version), (self.reviewer.pk, 1, 2))
        self.assertEqual(audit.reason, command['motivo'])
        self.assertTrue(audit.changes)

    def test_cancellation_is_terminal(self):
        birth = self.birth()
        row = self.request(birth)
        response = self.client.post(f'{self.collection}{row.pk}/cancel/', {
            'operation_id': str(uuid4()), 'base_version': row.version,
            'motivo': 'Se cancela la solicitud tras revisar el expediente.',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data']['status'], 'CANCELLED')
        before = self.snapshot(birth)
        self.expect_error(self.resolve(row), 409, 'STATE_CONFLICT')
        self.assertEqual(self.snapshot(birth), before)

    def test_unauthed_owner_revoked_reviewer_and_wrong_association_cannot_write(self):
        birth = self.birth()
        row = self.request(birth)
        other = Association.objects.create(name='Asociación ajena 026')
        foreign = f'/api/v1/associations/{other.pk}/ranches/{self.rancho.pk}/correction-requests/'
        before = self.snapshot(birth)
        self.assertEqual(self.resolve(row, client=APIClient()).status_code, 401)
        self.assertIn(self.resolve(row, client=self.client).status_code, (403, 404))
        self.assertEqual(self.resolve(row, collection=foreign).status_code, 404)
        Vinculo.objects.filter(pk=self.reviewer_link.pk).update(status='REVOKED')
        self.assertIn(self.resolve(row).status_code, (403, 404))
        self.assertEqual(self.snapshot(birth), before)

    def test_same_account_with_institutional_grant_cannot_approve_own_proposal(self):
        birth = self.birth()
        row = self.request(birth)
        Vinculo.objects.create(
            user=self.duena, scope_type='ASSOCIATION', association=self.affiliation.association,
            profile='ASSOCIATION_ADMIN', permissions=[PermissionCode.CORRECTION_RESOLVE.value],
            valid_from=timezone.now() - timedelta(days=1),
        )
        before = self.snapshot(birth)
        self.assertEqual(self.resolve(row, client=self.client).status_code, 403)
        self.assertEqual(self.snapshot(birth), before)

    def test_consolidation_rejects_without_marking_animals_or_creating_alias(self):
        first, _ = seed_animal(self.duena, self.rancho, 'QA-026-CANON')
        second, _ = seed_animal(self.duena, self.rancho, 'QA-026-DUP')
        created = self.client.post(self.collection, {
            'operation_id': str(uuid4()), 'kind': 'ANIMAL_CONSOLIDATION',
            'resource_id': str(second.pk), 'resource_version': second.version,
            'proposed_changes': {'canonical_animal_id': str(first.pk), 'duplicate_animal_id': str(second.pk),
                                 'canonical_version': first.version, 'duplicate_version': second.version},
            'motivo': 'El expediente propone una identidad canónica.',
            'sin_evidencia_motivo': 'Las fichas históricas no conservan fotos.',
        }, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        row = AnimalConsolidationRequest.objects.get(pk=created.json()['data']['id'])
        animals = Animal.objects.filter(pk__in=(first.pk, second.pk)).order_by('pk')
        before = list(animals.values())
        command = self.decision(row, resource_version=second.version, decision='REJECT')
        response = self.resolve(row, command)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data']['status'], 'REJECTED')
        self.assertEqual(list(animals.values()), before)
        self.assertFalse(AnimalIdentityAlias.objects.filter(resolution=row).exists())
        operation = Operacion.objects.get(operation_id=command['operation_id'])
        self.assertEqual(Auditoria.objects.filter(operation=operation, resource_id=row.pk).count(), 1)
        self.expect_error(self.resolve(
            row, self.decision(row, resource_version=second.version),
        ), 409, 'STATE_CONFLICT')

    def test_annulled_birth_folio_does_not_block_same_normalized_folio_in_other_ranch(self):
        folio = self.annul_child(self.birth())
        owner, ranch = seed_owner()
        client = APIClient()
        authenticate_client(client, owner)
        response = self.purchase(folio.folio.lower(), ranch, owner, client)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertTrue(FolioEstancia.objects.filter(
            ranch=ranch, folio_normalizado=folio.folio_normalizado,
        ).exists())
        self.assertTrue(FolioEstancia.objects.filter(pk=folio.pk, status='ANNULLED').exists())

    def test_annulled_child_leaves_inventory_and_cannot_receive_new_weight(self):
        birth = self.birth()
        folio = self.annul_child(birth)
        child_id = folio.estancia.animal_id
        inventory = self.client.get(f'{self.raiz}/inventory/')
        self.assertEqual(inventory.status_code, 200, inventory.content)
        self.assertNotIn(str(child_id), inventory.json()['data']['animales'])
        before = self.snapshot(birth)
        response = self.client.post(f'{self.raiz}/animals/{child_id}/weights/', {
            'operation_id': str(uuid4()), 'fecha_efectiva': '2026-11-11',
            'responsable_id': str(self.duena.public_id), 'peso_kg': 4,
        }, format='json')
        self.expect_error(response, 404, 'NOT_FOUND')
        self.assertEqual(self.snapshot(birth), before)

    def test_annulment_cannot_remove_the_last_remaining_child(self):
        birth = self.birth()
        self.annul_child(birth)
        birth.refresh_from_db()
        remaining = birth.crias.exclude(animal__registry_status='ANNULLED').get().animal
        row = self.request(birth, self.annulment(remaining))
        before = self.snapshot(birth)
        self.expect_error(self.resolve(row), 400, 'VALIDATION_ERROR')
        self.assertEqual(self.snapshot(birth), before)

    def test_explicit_child_version_conflicts_after_real_corral_assignment(self):
        birth = self.birth()
        child = birth.crias.order_by('pk').first().animal
        row = self.request(birth, [{'field': 'crias', 'value': [{
            'animal_id': str(child.pk), 'base_version': child.version,
            'peso_nacimiento_kg': 3.9,
        }]}])
        self.assign_corral(child)
        before = self.snapshot(birth)
        self.expect_error(self.resolve(row), 409, 'VERSION_CONFLICT')
        self.assertEqual(self.snapshot(birth), before)

    def test_rollback_at_each_stage_restores_rows_and_versions(self):
        birth = self.birth()
        row = self.request(birth)
        before = self.snapshot(birth)
        amend = birth_changes._amend
        audit = birth_requests.audit_changes
        confirm = birth_requests.confirm_operation

        def fail_after_child(actor, record, changes, trail):
            amend(actor, record, changes, trail)
            if isinstance(record, Animal):
                raise RuntimeError('Injected after child write')

        def fail_after_audit(*args, **kwargs):
            audit(*args, **kwargs)
            raise RuntimeError('Injected after audit write')

        def fail_after_receipt(*args, **kwargs):
            confirm(*args, **kwargs)
            raise RuntimeError('Injected after receipt write')

        for module, name, fault in (
            (birth_changes, '_amend', fail_after_child),
            (birth_requests, 'audit_changes', fail_after_audit),
            (birth_requests, 'confirm_operation', fail_after_receipt),
        ):
            with self.subTest(stage=name), patch.object(module, name, side_effect=fault):
                with self.assertRaisesRegex(RuntimeError, 'Injected'):
                    self.resolve(row)
                self.assertEqual(self.snapshot(birth), before)

    def test_other_request_cannot_apply_against_old_birth_version(self):
        birth = self.birth()
        first = self.request(birth)
        second = self.request(birth, [{'field': 'hora_efectiva', 'value': '20:00:00Z'}])
        response = self.resolve(first)
        self.assertEqual(response.status_code, 200, response.content)
        before = self.snapshot(birth)
        self.expect_error(self.resolve(second), 409, 'VERSION_CONFLICT')
        self.assertEqual(self.snapshot(birth), before)

    def test_annulment_rejects_later_weight_and_preserves_history(self):
        birth = self.birth()
        child = birth.crias.order_by('pk').first().animal
        row = self.request(birth, self.annulment(child))
        recorded = self.capture_later_weight(child, uuid4())
        self.assertEqual(recorded.status_code, 201, recorded.content)
        before = self.snapshot(birth)
        self.expect_error(self.resolve(row), 409, 'STATE_CONFLICT')
        self.assertEqual(self.snapshot(birth), before)

    def test_new_linked_proposal_requires_fresh_evidence_and_keeps_previous_resolution(self):
        birth = self.birth()
        original = self.request(birth)
        response = self.resolve(original)
        self.assertEqual(response.status_code, 200, response.content)
        birth.refresh_from_db()
        original.refresh_from_db()
        before = self.snapshot(birth)
        rejected = self.proposal(birth, previous_request_id=str(original.pk))
        self.expect_error(rejected, 400, 'VALIDATION_ERROR')
        self.assertEqual(self.snapshot(birth), before)

        # Fixtures de metadatos confirmados. No se carga ni descarga un archivo.
        evidence = EvidenceFile.objects.create(
            ranch=self.rancho, uploader=self.duena, purpose='CORRECTION',
            status='AVAILABLE', size_bytes=64, input_sha256='a' * 64,
            stored_sha256='b' * 64, object_key=f'qa/{uuid4()}',
            confirmed_at=timezone.now(),
        )
        EvidenceLink.objects.create(
            file=evidence, ranch=self.rancho, purpose='CORRECTION',
            birth=birth, linked_at=timezone.now(),
        )
        fields = {'previous_request_id': str(original.pk), 'evidence_ids': [str(evidence.pk)]}
        stale = self.proposal(birth, resource_version=birth.version - 1, **fields)
        self.expect_error(stale, 409, 'VERSION_CONFLICT')
        response = self.proposal(
            birth, [{'field': 'fecha_efectiva', 'value': '2026-11-10'}], **fields,
        )
        self.assertEqual(response.status_code, 201, response.content)
        row = BirthCorrectionRequest.objects.get(pk=response.json()['data']['id'])
        self.assertEqual((row.previous_request_id, row.resource_version, row.status),
                         (original.pk, birth.version, 'PENDING'))
        after = self.snapshot(birth)
        self.assertIn(before['requests'][0], after['requests'])
        self.assertEqual(before['birth'], after['birth'])
        self.assertTrue(all(entry in after['audit'] for entry in before['audit']))


@tag('api026_characterization')
class API026CharacterizationTests(API026Fixture, TestCase):
    def test_annulment_after_corral_assignment_keeps_the_assignment_on_the_annulled_stay(self):
        birth = self.birth()
        child = birth.crias.order_by('pk').first().animal
        corral = Corral.objects.create(ranch=self.rancho, name='Corral QA 026')
        self.assign_corral(child, corral)
        event = CorralAssignment.objects.get(animal=child, corral=corral)

        response = self.resolve(self.request(birth, self.annulment(child)))
        self.assertEqual(response.status_code, 200, response.content)
        child.refresh_from_db()
        event.refresh_from_db()
        self.assertEqual((child.registry_status, event.stay.status), ('ANNULLED', 'ANNULLED'))
        self.assertEqual(event.corral_id, corral.pk)
        self.assertTrue(birth.crias.filter(animal=child).exists())

    def test_purchase_keeps_the_original_annulled_folio(self):
        folio = self.annul_child(self.birth())
        response = self.purchase(folio.folio.lower())
        self.expect_error(response, 409, 'ANIMAL_FOLIO_CONFLICT')
        self.assertEqual(FolioEstancia.objects.filter(
            ranch=self.rancho, folio_normalizado=folio.folio_normalizado,
        ).count(), 1)
        self.assertTrue(FolioEstancia.objects.filter(pk=folio.pk, status='ANNULLED').exists())

    def test_birth_capture_keeps_the_original_annulled_folio(self):
        folio = self.annul_child(self.birth())
        response = self.capture_reusing_folio(folio)
        self.expect_error(response, 409, 'ANIMAL_FOLIO_CONFLICT')
        self.assertEqual(FolioEstancia.objects.filter(
            ranch=self.rancho, folio_normalizado=folio.folio_normalizado,
        ).count(), 1)

    def test_date_only_changes_a_child_when_the_reviewed_version_is_current(self):
        birth = self.birth()
        child = birth.crias.order_by('pk').first().animal
        original = self.snapshot(birth)
        self.assign_corral(child)
        previous_version = child.version
        row = self.request(birth)
        self.assertEqual(Parto.objects.get(pk=birth.pk).version, row.resource_version)
        before = self.snapshot(birth)
        response = self.resolve(row)
        self.assertEqual(response.status_code, 200, response.content)
        after = self.snapshot(birth)
        child.refresh_from_db()
        self.assertEqual(child.birth_date.isoformat(), '2026-11-09')
        self.assertEqual(child.version, previous_version + 1)
        self.assertGreater(after['birth'][0]['version'], original['birth'][0]['version'])
        self.assertEqual(after['requests'][0]['status'], 'APPROVED')
        self.assertNotEqual(before['stays'], after['stays'])
        self.assertNotEqual(before['weights'], after['weights'])
        self.assertEqual(len(after['operations']), len(before['operations']) + 1)
        self.assertGreater(len(after['audit']), len(before['audit']))


@tag('api026_known_defect')
class API026ContractRegressions(API026Fixture, TestCase):
    """Regresiones de A-13 y A-14."""

    def test_srs_reserves_annulled_folio_for_purchase(self):
        folio = self.annul_child(self.birth())
        self.expect_error(self.purchase(folio.folio.lower()), 409, 'ANIMAL_FOLIO_CONFLICT')

    def test_srs_reserves_annulled_folio_for_birth_capture(self):
        folio = self.annul_child(self.birth())
        self.expect_error(self.capture_reusing_folio(folio), 409, 'ANIMAL_FOLIO_CONFLICT')

    def test_srs_disallows_applying_an_unreviewed_child_version(self):
        birth = self.birth()
        row = self.request(birth)
        self.assign_corral(birth.crias.order_by('pk').first().animal)
        before = self.snapshot(birth)
        self.expect_error(self.resolve(row), 409, 'VERSION_CONFLICT')
        self.assertEqual(self.snapshot(birth), before)


    def test_legacy_date_request_can_be_cancelled_and_resubmitted_for_review(self):
        birth = self.birth()
        row = self.request(birth)
        type(row).objects.filter(pk=row.pk).update(reviewed_date_versions=None)
        before = self.snapshot(birth)
        self.expect_error(self.resolve(row), 409, 'VERSION_CONFLICT')
        self.assertEqual(self.snapshot(birth), before)
        response = self.client.post(f'{self.collection}{row.pk}/cancel/', {
            'operation_id': str(uuid4()), 'base_version': row.version,
            'motivo': 'Se volverá a presentar con versiones verificadas.',
        }, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.resolve(self.request(birth)).status_code, 200)


@skipUnless(connection.vendor == 'postgresql', 'Requiere PostgreSQL para bloqueos de fila.')
class API026ConcurrencyTests(API026Fixture, TransactionTestCase):
    def race(self, first, second):
        """El ganador toma el rancho antes de que el contendiente intente tomarlo."""
        ranch_taken = Event()
        contender_arrived = Event()
        role = local()
        lock_ranch = birth_requests.lock_ranch

        def coordinated_lock(ranch_id):
            if role.first:
                ranch = lock_ranch(ranch_id)
                ranch_taken.set()
                if not contender_arrived.wait(5):
                    raise TimeoutError('El contendiente no llegó al lock del rancho')
                return ranch
            contender_arrived.set()
            return lock_ranch(ranch_id)

        def worker(is_first, operation):
            role.first = is_first
            try:
                if not is_first and not ranch_taken.wait(5):
                    raise TimeoutError('El ganador no tomó el lock del rancho')
                with transaction.atomic():
                    with connections['default'].cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '8s'")
                        cursor.execute("SET LOCAL statement_timeout = '10s'")
                    return operation()
            except (StateConflict, VersionConflict) as error:
                return error.default_code
            finally:
                connections.close_all()

        with (patch.object(birth_requests, 'lock_ranch', side_effect=coordinated_lock),
              patch.object(domain, 'lock_ranch', side_effect=coordinated_lock)):
            with ThreadPoolExecutor(max_workers=2) as pool:
                winner = pool.submit(worker, True, first)
                loser = pool.submit(worker, False, second)
                return winner.result(timeout=16), loser.result(timeout=16)

    def compete(self, winner='APPROVE', loser='APPROVE', separate_requests=False):
        birth = self.birth()
        first = self.request(birth)
        second = self.request(
            birth, [{'field': 'hora_efectiva', 'value': '20:00:00Z'}],
        ) if separate_requests else first

        def job(row, decision):
            cancel = decision == 'CANCEL'
            actor = self.duena if cancel else self.reviewer
            values = self.decision(row, decision=decision)
            values['operation_id'] = UUID(values['operation_id'])
            if cancel:
                del values['decision'], values['resource_version']

            def decide():
                birth_requests.decide(actor, self.rancho.pk, row.pk, values, uuid4(), cancel=cancel)

            return values['operation_id'], decide

        winner_id, first_job = job(first, winner)
        loser_id, second_job = job(second, loser)
        initial = self.snapshot(birth)
        self.assertEqual(self.race(first_job, second_job),
                         (None, 'VERSION_CONFLICT' if separate_requests else 'STATE_CONFLICT'))
        first.refresh_from_db()
        birth.refresh_from_db()
        self.assertEqual(first.status, {'APPROVE': 'APPROVED', 'REJECT': 'REJECTED', 'CANCEL': 'CANCELLED'}[winner])
        self.assertEqual((first.version, birth.version), (2, 2 if winner == 'APPROVE' else 1))
        operation = Operacion.objects.get(operation_id=winner_id)
        self.assertEqual((operation.resource_id, operation.resource_version, operation.status), (first.pk, 2, 'CONFIRMED'))
        self.assertFalse(Operacion.objects.filter(operation_id=loser_id).exists())
        self.assertEqual(Auditoria.objects.filter(operation=operation, resource_id=first.pk).count(), 1)
        if separate_requests:
            second.refresh_from_db()
            self.assertEqual((second.status, second.version), ('PENDING', 1))
        final = self.snapshot(birth)
        for table in ('children', 'folios'):
            self.assertEqual(initial[table], final[table], table)
        for table in ('animals', 'stays', 'weights'):
            if winner == 'APPROVE':
                self.assertNotEqual(initial[table], final[table], table)
            else:
                self.assertEqual(initial[table], final[table], table)

    def test_two_approvals(self):
        self.compete()

    def test_approval_wins_over_rejection(self):
        self.compete(loser='REJECT')

    def test_rejection_wins_over_approval(self):
        self.compete(winner='REJECT')

    def test_approval_wins_over_cancellation(self):
        self.compete(loser='CANCEL')

    def test_cancellation_wins_over_approval(self):
        self.compete(winner='CANCEL')

    def test_two_requests_for_same_birth(self):
        self.compete(separate_requests=True)

    def compete_with_weight(self, *, weight_first):
        birth = self.birth()
        child = birth.crias.order_by('pk').first().animal
        row = self.request(birth, self.annulment(child))
        resolution = self.decision(row)
        weight_id = uuid4()

        def capture_weight():
            return self.capture_later_weight(child, weight_id)

        def annul():
            return self.resolve(row, resolution)

        if weight_first:
            weight_response, annul_response = self.race(capture_weight, annul)
            self.assertEqual(weight_response.status_code, 201, weight_response.content)
            self.expect_error(annul_response, 409, 'STATE_CONFLICT')
            winner_id, loser_id = weight_id, resolution['operation_id']
        else:
            annul_response, weight_response = self.race(annul, capture_weight)
            self.assertEqual(annul_response.status_code, 200, annul_response.content)
            self.expect_error(weight_response, 404, 'NOT_FOUND')
            winner_id, loser_id = resolution['operation_id'], weight_id

        self.assertFalse(Operacion.objects.filter(operation_id=loser_id).exists())
        operation = Operacion.objects.get(operation_id=winner_id, status='CONFIRMED')
        row.refresh_from_db()
        child.refresh_from_db()
        self.assertEqual((row.status, row.version), ('PENDING', 1) if weight_first else ('APPROVED', 2))
        self.assertEqual(child.registry_status == 'ANNULLED', not weight_first)
        weights = child.mediciones.exclude(created_by_rule='create_birth_atomic')
        self.assertEqual(weights.count(), int(weight_first))
        audited_resource = weights.get().pk if weight_first else row.pk
        self.assertEqual(Auditoria.objects.filter(operation=operation, resource_id=audited_resource).count(), 1)

    def test_later_weight_wins_over_annulment(self):
        self.compete_with_weight(weight_first=True)

    def test_annulment_wins_over_later_weight(self):
        self.compete_with_weight(weight_first=False)
