from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.credentials import ProfessionalAccreditation
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import ReproductiveAssessment
from apps.animals.models import Medicion
from apps.core.domain import ranch_today
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo
from .models import DietAssignment, FormulaComponent, FormulaEvaluation, FormulaVersion, IngredientVersion, NutritionProfileVersion
from .services import create_profile


class DietContractsTest(TestCase):
    def setUp(self):
        self.owner, self.ranch = seed_owner()
        self.today = ranch_today(self.ranch)
        self.animal, self.stay = seed_animal(self.owner, self.ranch, entry=self.today - timedelta(days=60),
                                            birth=self.today - timedelta(days=700))
        self.vet = get_user_model().objects.create_user(nombre='Vet QA dietas', phone='+12025550402', phone_verified=True)
        Vinculo.objects.create(user=self.vet, ranch=self.ranch, scope_type='RANCH', profile='PRIVATE_VET', status='ACTIVE',
            permissions=[p.value for p in PROFILE_CATALOG['1.0']['PRIVATE_VET'].max_permissions], valid_from=timezone.now() - timedelta(days=1))
        ProfessionalAccreditation.objects.create(user=self.vet, ranch=self.ranch, reference='Acreditación sintética de prueba',
            verified_by=self.owner, valid_from=timezone.now() - timedelta(days=1))
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.vet_client = APIClient()
        authenticate_client(self.vet_client, self.vet)
        self.root = f'/api/v1/ranches/{self.ranch.pk}'
        self.diets = f'{self.root}/animals/{self.animal.pk}/diet-assignments/'
        self.profile = NutritionProfileVersion.objects.create(ranch=self.ranch, name='Perfil QA', species='OVINO',
            category='QA', physiological_state='QA', source='Ejemplo sintético', valid_from=self.today,
            valid_until=self.today + timedelta(days=10), min_weight_kg=20, max_weight_kg=35,
            limits=[{'nutriente_codigo': 'PROTEINA', 'unidad': 'g/kg', 'base': 'DM', 'minimo': 130, 'maximo': 160}])
        self.formula = FormulaVersion.objects.create(ranch=self.ranch, name='Fórmula QA', profile=self.profile,
            valid_from=self.today, daily_kg=1)

    def post(self, path, data, client=None):
        return (client or self.client).post(path, {'operation_id': str(uuid4()), **data}, format='json')

    def test_draft_data_is_visible_but_no_actor_can_approve_without_g02(self):
        response = self.client.get(f'{self.root}/nutrition-profiles/')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data'][0]
        self.assertEqual(str(data['fuente']), 'Ejemplo sintético')
        self.assertEqual(data['vigencia_hasta'], self.profile.valid_until.isoformat())
        self.assertEqual(float(data['peso_desde_kg']), 20)
        self.assertFalse(data['aprobacion_profesional'])
        response = self.client.get(f'{self.root}/formulas/{self.formula.identity}/?version=1')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data']['perfil_id'], str(self.profile.identity))
        payload = {'base_version': 1, 'evidence_ids': [], 'motivo': 'Revisión estrictamente sintética'}
        path = f'{self.root}/nutrition-profiles/{self.profile.identity}/validate/'
        self.assertEqual(self.post(path, payload).status_code, 403)
        result = self.post(path, payload, self.vet_client)
        self.assertEqual(result.status_code, 409, result.content)
        self.assertEqual(result.json()['error']['details'][0]['field'], 'g_02')
        self.assertEqual(self.post(path, {**payload, 'base_version': 2}, self.vet_client).status_code, 409)

    def test_evaluable_formula_keeps_draft_and_draft_assignment_is_rejected(self):
        ingredient = IngredientVersion.objects.create(ranch=self.ranch, name='Ingrediente QA', purchase_unit='kg',
            kg_per_unit=1, dry_fraction=0.9, price=6, source='Ejemplo sintético', source_date=self.today,
            analysis=[{'nutriente_codigo': 'PROTEINA', 'unidad': 'g/kg', 'base': 'DM', 'valor': 140}])
        FormulaComponent.objects.create(formula=self.formula, ingredient=ingredient, fraction=1)
        response = self.post(f'{self.root}/formula-evaluations/', {'formula_id': str(self.formula.identity),
            'formula_version': 1, 'perfil_id': str(self.profile.identity), 'perfil_version': 1})
        self.assertEqual(response.status_code, 201, response.content)
        evaluation = response.json()['data']
        self.assertEqual(evaluation['status'], 'EVALUABLE')
        self.assertEqual(evaluation['results'][0]['compliance'], 'PASS')
        self.assertEqual(evaluation['cost_mxn_kg_tco'], 6)
        self.assertFalse(evaluation['aprobacion_profesional'])
        self.assertEqual(FormulaEvaluation.objects.count(), 1)
        self.assertEqual(self.post(f'{self.root}/formulas/{self.formula.identity}/validate/', {'base_version': 1,
            'evaluation_id': evaluation['id'], 'evaluation_version': evaluation['version'], 'evidence_ids': [],
            'motivo': 'Revisión estrictamente sintética'}, self.vet_client).status_code, 409)
        self.assertEqual(self.post(self.diets, {'formula_id': str(self.formula.identity), 'formula_version': 1,
            'cantidad_diaria_kg': 1, 'fecha_inicio': self.today.isoformat(), 'motivo': 'Asignación de ensayo'}).status_code, 409)
        self.assertFalse(DietAssignment.objects.exists())

    def test_change_prompts_review_and_keeps_formula_quantity_and_ranch_scope(self):
        assignment = DietAssignment.objects.create(stay=self.stay, formula=self.formula, daily_kg=2,
            start_date=self.today - timedelta(days=2), reason='Registro histórico de ensayo', created_by=self.owner)
        ReproductiveAssessment.objects.create(animal=self.animal, stay=self.stay, responsible=self.vet,
            effective_date=self.today, result='REEVALUATION_REQUIRED', protocol='QA', observations='Revisión sintética')
        response = self.client.get(self.diets, {'status': 'PENDING_REEVALUATION'})
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data'][0]
        self.assertEqual(data['id'], str(assignment.pk))
        self.assertEqual(data['formula_id'], str(self.formula.identity))
        self.assertEqual(data['formula_version'], 1)
        self.assertEqual(data['cantidad_diaria_kg'], 2)
        outside_owner, _ = seed_owner()
        authenticate_client(self.client, outside_owner)
        self.assertEqual(self.client.get(self.diets).status_code, 404)

    def approve_fixture(self):
        self.profile.category = 'ADULT'
        self.profile.physiological_state = 'NO_DIAGNOSIS'
        self.profile.save(update_fields=['category', 'physiological_state'])
        for row in (self.profile, self.formula):
            row.status = row.Status.VALIDATED
            row.validated_by = self.vet
            row.validated_at = timezone.now()
            row.save(update_fields=['status', 'validated_by', 'validated_at'])
        Medicion.objects.create(animal=self.animal, stay=self.stay, type='WEIGHT', value=28, unit='kg',
                                effective_date=self.today, responsible=self.owner)

    def assignment_payload(self, formula):
        return {'formula_id': str(formula.identity), 'formula_version': formula.revision,
                'cantidad_diaria_kg': 1, 'fecha_inicio': self.today.isoformat(),
                'fecha_fin': self.profile.valid_until.isoformat(), 'motivo': 'Asignación de ensayo'}

    def test_trusted_versions_allow_individual_adjustment_and_preserve_history(self):
        self.approve_fixture()
        first = self.post(self.diets, self.assignment_payload(self.formula))
        self.assertEqual(first.status_code, 201, first.content)
        second = self.post(self.diets, {**self.assignment_payload(self.formula), 'cantidad_diaria_kg': 2})
        self.assertEqual(second.status_code, 201, second.content)
        first_id = first.json()['data']['id']
        self.assertEqual(second.json()['data']['sustituye_id'], first_id)
        old = self.client.get(self.diets, {'status': 'ENDED'}).json()['data']
        self.assertEqual(len(old), 1)
        self.assertEqual(old[0]['id'], first_id)
        self.assertEqual(old[0]['cantidad_diaria_kg'], 1)
        current = self.client.get(self.diets, {'status': 'ACTIVE'}).json()['data']
        self.assertEqual(len(current), 1)
        self.assertEqual(current[0]['cantidad_diaria_kg'], 2)

    def test_competing_conditions_require_review_without_adding_a_second_diet(self):
        self.approve_fixture()
        first = self.post(self.diets, self.assignment_payload(self.formula))
        self.assertEqual(first.status_code, 201, first.content)
        alternate = NutritionProfileVersion.objects.create(ranch=self.ranch, name='Perfil alterno QA', species='OVINO',
            category='ADULT', physiological_state='NO_ALERT', source='Ejemplo sintético', valid_from=self.today,
            status='VALIDATED', validated_by=self.vet, validated_at=timezone.now())
        formula = FormulaVersion.objects.create(ranch=self.ranch, name='Fórmula QA alterna', profile=alternate,
            valid_from=self.today, status='VALIDATED', validated_by=self.vet, validated_at=timezone.now())
        second = self.post(self.diets, self.assignment_payload(formula))
        self.assertEqual(second.status_code, 409, second.content)
        self.assertIn('condiciones compiten', second.json()['error']['details'][0]['message'])
        self.assertEqual(DietAssignment.objects.count(), 1)

    def test_new_profile_revision_starts_as_draft_and_keeps_the_approved_version(self):
        self.approve_fixture()
        previous = self.profile
        row, data = create_profile(self.vet, self.ranch, {'base_version': 1, 'motivo': 'Cambio documentado de fuente',
            'nombre': 'Perfil QA revisado', 'especie': 'OVINO', 'categoria': previous.category,
            'situacion_fisiologica': previous.physiological_state, 'fuente': 'Otra fuente de ensayo',
            'vigencia_desde': self.today, 'limites': previous.limits}, previous.identity)
        self.assertEqual(row.identity, previous.identity)
        self.assertEqual(data['version'], 2)
        self.assertFalse(data['aprobacion_profesional'])
        previous.refresh_from_db()
        self.assertEqual(previous.source, 'Ejemplo sintético')
        self.assertEqual(previous.status, 'VALIDATED')

    def test_assignment_retry_reuses_receipt_and_leaves_no_duplicate(self):
        self.approve_fixture()
        payload = {**self.assignment_payload(self.formula), 'operation_id': str(uuid4())}
        first = self.post(self.diets, payload)
        self.assertEqual(first.status_code, 201, first.content)
        retry = self.post(self.diets, payload)
        self.assertEqual(retry.status_code, 201, retry.content)
        self.assertEqual(retry.json()['data']['id'], first.json()['data']['id'])
        self.assertEqual(DietAssignment.objects.count(), 1)

    def test_scheduled_assignment_uses_stage_at_start_and_flags_intervening_evaluation(self):
        self.approve_fixture()
        self.animal.birth_date = self.today - timedelta(days=360)
        self.animal.save(update_fields=['birth_date'])
        today_response = self.post(self.diets, self.assignment_payload(self.formula))
        self.assertEqual(today_response.status_code, 409, today_response.content)
        future_payload = {**self.assignment_payload(self.formula), 'fecha_inicio': (self.today + timedelta(days=9)).isoformat()}
        scheduled = self.post(self.diets, future_payload)
        self.assertEqual(scheduled.status_code, 201, scheduled.content)
        ReproductiveAssessment.objects.create(animal=self.animal, stay=self.stay, responsible=self.vet,
            effective_date=self.today, result='REEVALUATION_REQUIRED', protocol='QA', observations='Revisión sintética')
        reviews = self.client.get(self.diets, {'status': 'PENDING_REEVALUATION'}).json()['data']
        self.assertEqual(len(reviews), 1)
        self.assertEqual(reviews[0]['id'], scheduled.json()['data']['id'])
        self.assertEqual(reviews[0]['cantidad_diaria_kg'], 1)
