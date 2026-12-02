"""Ensayos sintéticos del flujo de dictámenes. Sus registros no son evidencia G-02."""

from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import close_old_connections, IntegrityError, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.credentials import ProfessionalAccreditation
from apps.accounts.test_helpers import authenticate_client
from apps.auditing.models import Auditoria
from apps.core.domain import ranch_today
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo
from apps.reproduction.models import EventoReproductivo, Gestacion
from apps.storage.models import EvidenceFile, EvidenceLink

from .approval_models import NutritionReview
from .models import FormulaComponent, FormulaEvaluation, FormulaVersion, IngredientVersion, NutritionProfileVersion


class EvidenceFixtures:
    def setUp(self):
        super().setUp()
        self.owner, self.ranch = seed_owner()
        self.today = ranch_today(self.ranch)
        self.valid_until = self.today + timedelta(days=10)
        self.root = f'/api/v1/ranches/{self.ranch.pk}'
        self.vet = get_user_model().objects.create_user(nombre='Profesional sintético QA',
                                                       phone='+12025550453', phone_verified=True)
        Vinculo.objects.create(user=self.vet, scope_type='RANCH', ranch=self.ranch, profile='PRIVATE_VET',
                               permissions=[p.value for p in PROFILE_CATALOG['1.0']['PRIVATE_VET'].max_permissions],
                               status='ACTIVE', valid_from=timezone.now() - timedelta(days=1))
        self.accreditation = ProfessionalAccreditation.objects.create(
            user=self.vet, ranch=self.ranch, reference='Acreditación sintética; ensayo', verified_by=self.owner,
            valid_from=timezone.now() - timedelta(days=1),
        )
        self.client_vet = APIClient()
        authenticate_client(self.client_vet, self.vet)
        self.owner_client = APIClient()
        authenticate_client(self.owner_client, self.owner)
        self.profile = self.make_profile()

    def make_profile(self, *, physiological_state='NO_DIAGNOSIS', **kwargs):
        return NutritionProfileVersion.objects.create(
            ranch=self.ranch, name='Perfil sintético', species='OVINO', category='ADULT',
            physiological_state=physiological_state, source='Referencia sintética QA',
            valid_from=self.today, valid_until=self.valid_until,
            limits=[{'nutriente_codigo': 'PROTEINA', 'unidad': 'g/kg', 'base': 'DM', 'minimo': 130, 'maximo': 160}],
            **kwargs,
        )

    def evidence(self, version, *, content_type='application/pdf'):
        formula = isinstance(version, FormulaVersion)
        purpose = 'NUTRITION_FORMULA_REVIEW' if formula else 'NUTRITION_PROFILE_REVIEW'
        file = EvidenceFile.objects.create(
            ranch=self.ranch, uploader=self.vet, purpose=purpose, status='AVAILABLE', content_type=content_type,
            size_bytes=32, input_sha256='a' * 64, stored_sha256='a' * 64, object_key=f'qa/nutricion/{uuid4()}',
            object_version='synthetic-qa', confirmed_at=timezone.now(),
        )
        return EvidenceLink.objects.create(file=file, ranch=self.ranch, purpose=purpose,
                                           linked_at=timezone.now(),
                                           **{'formula_version' if formula else 'profile_version': version})

    def path(self, version, suffix='validate/'):
        collection = 'formulas' if isinstance(version, FormulaVersion) else 'nutrition-profiles'
        return f'{self.root}/{collection}/{version.identity}/{suffix}'

    def request_body(self, version, link, **kwargs):
        return {'operation_id': str(uuid4()), 'base_version': version.revision,
                'evidence_ids': [str(link.file_id)], 'motivo': 'Dictamen sintético exclusivo de pruebas', **kwargs}


class ProfessionalReviewTests(EvidenceFixtures, TestCase):
    def test_exact_version_and_evidence_history_are_bound_to_the_reviewer(self):
        newer = self.make_profile(identity=self.profile.identity, revision=2)
        other_link = self.evidence(newer)
        invalid = self.client_vet.post(self.path(self.profile), self.request_body(self.profile, other_link), format='json')
        self.assertEqual(invalid.status_code, 400, invalid.content)
        link = self.evidence(self.profile)
        payload = self.request_body(self.profile, link)
        approved = self.client_vet.post(self.path(self.profile), payload, format='json')
        self.assertEqual(approved.status_code, 200, approved.content)
        data = approved.json()['data']
        self.assertEqual(data['version'], 1)
        self.assertEqual(data['status'], 'VALIDATED')
        self.assertNotIn('evidence', data)
        review = NutritionReview.objects.get(profile=self.profile)
        self.assertEqual(review.created_by, self.vet)
        self.assertEqual(review.accreditation, self.accreditation)
        self.assertEqual(review.documents.get().link, link)
        self.assertEqual(review.evidence_snapshot, [{'id': str(link.file_id), 'sha256': 'a' * 64}])
        self.assertEqual(len(review.content_sha256), 64)
        newer.refresh_from_db()
        self.assertEqual(newer.status, 'DRAFT')
        history = self.client_vet.get(self.path(self.profile, 'versions/1/review/'))
        self.assertEqual(history.status_code, 200, history.content)
        self.assertEqual(history.json()['data']['id'], str(review.pk))
        self.assertEqual(history.json()['data']['reviewed_by'], str(self.vet.public_id))
        self.assertEqual(history.json()['data']['evidence'], review.evidence_snapshot)
        replay = self.client_vet.post(self.path(self.profile), payload, format='json')
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual(replay.json()['data'], data)
        self.assertEqual(self.client_vet.post(self.path(self.profile), {**payload, 'operation_id': str(uuid4())},
                                            format='json').status_code, 409)
        self.assertEqual(Auditoria.objects.filter(resource_id=review.pk, action='VALIDATE').count(), 1)

    def test_nonprofessional_wrong_document_and_inactive_accreditation_are_rejected(self):
        link = self.evidence(self.profile, content_type='image/png')
        payload = self.request_body(self.profile, link)
        self.assertEqual(self.client_vet.post(self.path(self.profile), payload, format='json').status_code, 400)
        self.assertEqual(self.owner_client.post(self.path(self.profile), payload, format='json').status_code, 403)
        self.assertEqual(self.owner_client.get(self.path(self.profile, 'versions/1/review/')).status_code, 403)
        payload = self.request_body(self.profile, self.evidence(self.profile))
        self.accreditation.active = False
        self.accreditation.save(update_fields=['active'])
        self.assertEqual(self.client_vet.post(self.path(self.profile), payload, format='json').status_code, 403)
        self.assertFalse(NutritionReview.objects.exists())

    def test_review_checks_legacy_or_imported_profile_criteria_again(self):
        invalid = self.make_profile(criteria={'sexo': 'MALE', 'gestacion': 'CONFIRMED'})
        response = self.client_vet.post(self.path(invalid), self.request_body(invalid, self.evidence(invalid)),
                                        format='json')
        self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(NutritionReview.objects.filter(profile=invalid).exists())

    def test_formula_requires_exact_base_evaluation_and_revocation_preserves_evidence(self):
        self.profile = self.make_profile(physiological_state='Gestación y lactancia · QA',
            criteria={'gestacion': 'CONFIRMED', 'lactancia': 'NURSING'})
        more = self.make_profile(restrictions=[])
        profile_link = self.evidence(self.profile)
        approved = self.client_vet.post(self.path(self.profile), self.request_body(self.profile, profile_link), format='json')
        self.assertEqual(approved.status_code, 200, approved.content)
        ingredient = IngredientVersion.objects.create(ranch=self.ranch, name='Insumo QA', purchase_unit='kg',
            kg_per_unit=1, dry_fraction=0.9, source='Análisis sintético', source_date=self.today,
            analysis=[{'nutriente_codigo': 'PROTEINA', 'unidad': 'g/kg', 'base': 'DM', 'valor': 140}])
        formula = FormulaVersion.objects.create(ranch=self.ranch, name='Fórmula sintética', profile=self.profile,
                                                daily_kg=1, valid_from=self.today, valid_until=self.valid_until)
        FormulaComponent.objects.create(formula=formula, ingredient=ingredient, fraction=1)

        def evaluate(profile):
            response = self.client_vet.post(f'{self.root}/formula-evaluations/', {
                'operation_id': str(uuid4()), 'formula_id': str(formula.identity), 'formula_version': 1,
                'perfil_id': str(profile.identity), 'perfil_version': 1,
            }, format='json')
            self.assertEqual(response.status_code, 201, response.content)
            return response.json()['data']

        formula_link = self.evidence(formula)
        mismatched = evaluate(more)
        wrong = self.client_vet.post(self.path(formula), self.request_body(
            formula, formula_link, evaluation_id=mismatched['id'], evaluation_version=mismatched['version']), format='json')
        self.assertEqual(wrong.status_code, 404, wrong.content)
        exact = evaluate(self.profile)
        snapshot = FormulaEvaluation.objects.get(pk=exact['id'])
        legacy = FormulaEvaluation.objects.create(
            ranch=self.ranch, formula=formula, profile=self.profile, evaluated_on=self.today,
            result={key: value for key, value in snapshot.result.items() if key != 'content_sha256'},
        )
        stale = self.client_vet.post(self.path(formula), self.request_body(
            formula, formula_link, evaluation_id=str(legacy.pk), evaluation_version=legacy.version), format='json')
        self.assertEqual(stale.status_code, 409, stale.content)
        self.assertIn('Repite la evaluación', stale.json()['error']['details'][0]['message'])
        result = self.client_vet.post(self.path(formula), self.request_body(
            formula, formula_link, evaluation_id=exact['id'], evaluation_version=exact['version']), format='json')
        self.assertEqual(result.status_code, 200, result.content)
        review = NutritionReview.objects.get(formula=formula)
        self.assertEqual(str(review.evaluation_id), exact['id'])
        animal, stay = seed_animal(self.owner, self.ranch, entry=self.today - timedelta(days=10),
                                   birth=self.today - timedelta(days=700))
        stay.entry_lactation = 'NURSING'
        stay.save(update_fields=['entry_lactation'])
        diagnosis = EventoReproductivo.objects.create(ranch=self.ranch, type='DIAGNOSIS',
            effective_date=self.today, responsible=self.vet)
        Gestacion.objects.create(ranch=self.ranch, mother=animal, status='CONFIRMED', diagnosis_event=diagnosis)
        assignment_url = f'{self.root}/animals/{animal.pk}/diet-assignments/'
        assignment = {'formula_id': str(formula.identity), 'formula_version': 1, 'cantidad_diaria_kg': 1,
                      'fecha_inicio': self.today.isoformat(), 'fecha_fin': self.valid_until.isoformat(),
                      'motivo': 'Asignación sintética de la versión aprobada'}
        conflict = self.owner_client.post(assignment_url, {**assignment, 'operation_id': str(uuid4()),
                                                           'cantidad_diaria_kg': 2}, format='json')
        self.assertEqual(conflict.status_code, 409, conflict.content)
        accepted = self.owner_client.post(assignment_url, {**assignment, 'operation_id': str(uuid4())}, format='json')
        self.assertEqual(accepted.status_code, 201, accepted.content)
        with self.assertRaises(IntegrityError), transaction.atomic():
            FormulaVersion.objects.filter(pk=formula.pk).update(daily_kg=2)
        event = {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Revocación del dictamen sintético'}
        revoked = self.client_vet.post(self.path(formula, 'revoke/'), event, format='json')
        self.assertEqual(revoked.status_code, 200, revoked.content)
        self.assertEqual(revoked.json()['data']['status'], 'REVOKED')
        detail = self.owner_client.get(self.path(formula, ''))
        self.assertEqual(detail.status_code, 200, detail.content)
        self.assertEqual(detail.json()['data']['status'], 'INACTIVE')
        self.assertEqual(detail.json()['data']['decision_status'], 'REVOKED')
        history = self.client_vet.get(self.path(formula, 'versions/1/review/'))
        self.assertEqual(history.status_code, 200, history.content)
        self.assertEqual(history.json()['data']['revocation_reason'], event['motivo'])
        self.assertEqual(history.json()['data']['evidence'][0]['id'], str(formula_link.file_id))
        self.assertEqual(Auditoria.objects.filter(resource_id=review.pk, action='REVOKE').count(), 1)
        self.assertEqual(self.owner_client.post(assignment_url, {**assignment, 'operation_id': str(uuid4())},
                                                format='json').status_code, 409)
        listing = self.owner_client.get(assignment_url)
        self.assertEqual(listing.status_code, 200, listing.content)
        items = listing.json()['data']
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]['status'], 'PENDING_REEVALUATION')
        self.assertEqual(items[0]['id'], accepted.json()['data']['id'])


class ProfessionalReviewConcurrencyTests(EvidenceFixtures, TransactionTestCase):
    def concurrent_posts(self, *requests):
        barrier = Barrier(2)

        def submit(request):
            user, path, body = request
            close_old_connections()
            try:
                client = APIClient()
                client.force_authenticate(user=user)
                barrier.wait(timeout=5)
                response = client.post(path, body, format='json')
                return response.status_code, response.content
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            return list(pool.map(submit, requests))

    def test_distinct_concurrent_operations_cannot_approve_same_revision_twice(self):
        link = self.evidence(self.profile)
        results = self.concurrent_posts(
            (self.vet, self.path(self.profile), self.request_body(self.profile, link)),
            (self.vet, self.path(self.profile), self.request_body(self.profile, link)),
        )
        self.assertEqual(sorted(code for code, _ in results), [200, 409], results)
        self.assertEqual(NutritionReview.objects.filter(profile=self.profile).count(), 1)

    def test_revocation_and_assignment_are_serialized_by_ranch(self):
        # Legado sintético: las filas con este estado existen en la base anterior a API-042.
        version_metadata = {'status': 'VALIDATED', 'validated_by': self.vet, 'validated_at': timezone.now()}
        profile = self.make_profile(**version_metadata)
        formula = FormulaVersion.objects.create(ranch=self.ranch, name='Fórmula histórica sintética',
            profile=profile, daily_kg=1, valid_from=self.today, valid_until=self.valid_until, **version_metadata)
        animal, stay = seed_animal(self.owner, self.ranch, entry=self.today - timedelta(days=10),
                                   birth=self.today - timedelta(days=700))
        stay.entry_lactation = 'NO_CYCLE'
        stay.save(update_fields=['entry_lactation'])
        assignment_path = f'{self.root}/animals/{animal.pk}/diet-assignments/'
        revoked, assigned = self.concurrent_posts(
            (self.vet, self.path(formula, 'revoke/'), {'operation_id': str(uuid4()), 'base_version': 1,
                                                     'motivo': 'Revocación sintética concurrente'}),
            (self.owner, assignment_path, {'operation_id': str(uuid4()), 'formula_id': str(formula.identity),
                'formula_version': 1, 'cantidad_diaria_kg': 1, 'fecha_inicio': self.today.isoformat(),
                'fecha_fin': self.valid_until.isoformat(), 'motivo': 'Asignación sintética concurrente'}),
        )
        self.assertEqual(revoked[0], 200, revoked[1])
        self.assertIn(assigned[0], (201, 409), assigned[1])
        formula.refresh_from_db()
        self.assertEqual(formula.status, 'REVOKED')
        listing = self.owner_client.get(assignment_path)
        self.assertEqual(listing.status_code, 200, listing.content)
        self.assertEqual([row['status'] for row in listing.json()['data']],
                         ['PENDING_REEVALUATION'] if assigned[0] == 201 else [])
