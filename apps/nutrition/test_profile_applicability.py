"""Alcance, selección y reevaluación con registros sintéticos exclusivos de la BD de pruebas."""
from datetime import timedelta
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.animals.models import Medicion
from apps.core.domain import ranch_today
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.health.models import HealthApplication, HealthProduct
from apps.reproduction.models import EventoReproductivo, Gestacion
from .models import DietAssignment, FormulaVersion, NutritionProfileVersion
from .serializers import ProfileInput


class CombinedProfileTests(TestCase):
    conditions = {'gestacion': 'CONFIRMED', 'lactancia': 'NURSING'}

    def setUp(self):
        self.owner, self.ranch = seed_owner()
        self.day = ranch_today(self.ranch)
        self.animal, self.stay = seed_animal(self.owner, self.ranch, entry=self.day - timedelta(days=40),
                                            birth=self.day - timedelta(days=700))
        self.stay.entry_lactation = 'NURSING'
        self.stay.save(update_fields=['entry_lactation'])
        diagnosis = EventoReproductivo.objects.create(ranch=self.ranch, type='DIAGNOSIS',
            effective_date=self.day, responsible=self.owner)
        self.gestation = Gestacion.objects.create(ranch=self.ranch, mother=self.animal, status='CONFIRMED',
            diagnosis_event=diagnosis)
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.path = f'/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/diet-assignments/'

    def fixture_formula(self, criteria, *, status='VALIDATED', **profile_options):
        # Marcadores legados sintéticos, sin simular evidencia del nuevo flujo profesional.
        approved = {'ranch': self.ranch, 'validated_by': self.owner, 'validated_at': timezone.now(), 'valid_from': self.day}
        profile = NutritionProfileVersion.objects.create(**approved, name='Perfil QA', species='OVINO', category='ADULT',
            physiological_state='Alcance QA', source='Fuente de prueba', criteria=criteria, status=status, **profile_options)
        return FormulaVersion.objects.create(**approved, name='Fórmula QA', profile=profile, daily_kg=1, status='VALIDATED')

    def assign(self, formula):
        return self.client.post(self.path, {'operation_id': str(uuid4()), 'formula_id': str(formula.identity),
            'formula_version': 1, 'cantidad_diaria_kg': 1, 'fecha_inicio': self.day.isoformat(),
            'motivo': 'Asignación sintética de ensayo'}, format='json')

    def weigh(self, weight):
        Medicion.objects.create(stay=self.stay, animal=self.animal, responsible=self.owner, effective_date=self.day,
                                type='WEIGHT', unit='kg', value=weight)

    def test_combined_profile_matches_both_dimensions_and_never_accepts_partial_coverage(self):
        partial = self.fixture_formula({'gestacion': 'CONFIRMED'})
        self.assertEqual(self.assign(partial).status_code, 409)
        complete = self.fixture_formula(self.conditions)
        assigned = self.assign(complete)
        self.assertEqual(assigned.status_code, 201, assigned.content)
        self.assertEqual(assigned.json()['data']['formula_id'], str(complete.identity))
        self.gestation.status = 'EXPOSED'
        self.gestation.save(update_fields=['status'])
        self.assertEqual(self.client.get(self.path).json()['data'][0]['status'], 'PENDING_REEVALUATION')
        self.assertEqual(self.assign(complete).status_code, 409)

    def test_new_gestation_episode_keeps_pending_even_if_state_code_is_unchanged(self):
        self.assertEqual(self.assign(self.fixture_formula(self.conditions)).status_code, 201)
        self.gestation.status = 'ENDED_BY_LOSS'
        self.gestation.save(update_fields=['status', 'updated_at'])
        Gestacion.objects.create(ranch=self.ranch, mother=self.animal, status='CONFIRMED',
                                diagnosis_event=self.gestation.diagnosis_event)
        self.assertEqual(self.client.get(self.path).json()['data'][0]['status'], 'PENDING_REEVALUATION')

    def test_health_application_requires_review_even_without_isolation(self):
        self.assertEqual(self.assign(self.fixture_formula(self.conditions)).status_code, 201)
        product = HealthProduct.objects.create(name='Producto sintético de ensayo', kind='OTHER', unit='TEST')
        HealthApplication.objects.create(animal=self.animal, stay=self.stay, product=product,
            effective_date=self.day, responsible=self.owner, amount=1, unit='TEST', route='TEST', reason='Ensayo sintético')
        self.assertEqual(self.client.get(self.path).json()['data'][0]['status'], 'PENDING_REEVALUATION')

    def test_unknown_lactation_requires_review_even_for_a_gestation_only_profile(self):
        self.stay.entry_lactation = None
        self.stay.save(update_fields=['entry_lactation'])
        self.assertEqual(self.assign(self.fixture_formula({'gestacion': 'CONFIRMED'})).status_code, 409)
        self.assertFalse(DietAssignment.objects.exists())

    def test_specificity_and_weight_bounds_include_missing_observation(self):
        generic = self.fixture_formula(self.conditions)
        narrow = self.fixture_formula({**self.conditions, 'sanidad': 'NO_ALERT'}, min_weight_kg=25, max_weight_kg=30)
        self.assertEqual(self.assign(narrow).status_code, 409)
        self.assertEqual(self.assign(generic).status_code, 409)
        self.weigh(25)
        self.assertEqual(self.assign(generic).status_code, 409)
        response = self.assign(narrow)
        self.assertEqual(response.status_code, 201, response.content)
        self.weigh(30)
        self.assertEqual(self.client.get(self.path).json()['data'][0]['status'], 'ACTIVE')
        self.weigh(31)
        self.assertEqual(self.client.get(self.path).json()['data'][0]['status'], 'PENDING_REEVALUATION')

    def test_equal_or_incomparable_candidates_require_review(self):
        first = self.fixture_formula(self.conditions, min_weight_kg=20)
        second = self.fixture_formula(self.conditions, min_weight_kg=20)
        third = self.fixture_formula(self.conditions, max_weight_kg=40)
        self.weigh(30)
        for formula in (first, second, third):
            self.assertEqual(self.assign(formula).status_code, 409)
        self.assertFalse(DietAssignment.objects.exists())

    def test_explicit_version_resolves_revisions_of_the_same_profile_identity(self):
        first = self.fixture_formula(self.conditions)
        second = self.fixture_formula(self.conditions, identity=first.profile.identity, revision=2)
        response = self.assign(second)
        self.assertEqual(response.status_code, 201, response.content)
        self.assertEqual(DietAssignment.objects.get().formula.profile_id, second.profile_id)

    def test_revoked_profile_is_ignored_and_its_historical_assignment_remains(self):
        revoked = self.fixture_formula(self.conditions, status='REVOKED')
        historic = DietAssignment.objects.create(stay=self.stay, formula=revoked, daily_kg=1, start_date=self.day)
        self.assertEqual(self.assign(revoked).status_code, 409)
        rows = self.client.get(self.path).json()['data']
        self.assertEqual((rows[0]['id'], rows[0]['status']), (str(historic.pk), 'PENDING_REEVALUATION'))
        response = self.assign(self.fixture_formula(self.conditions))
        self.assertEqual(response.status_code, 201, response.content)

    def test_invalid_dimension_values_and_contradictions_rejected(self):
        payload = {'operation_id': str(uuid4()), 'nombre': 'Ensayo', 'especie': 'OVINO', 'categoria': 'ADULT',
            'situacion_fisiologica': 'CONFIRMED', 'fuente': 'Fuente sintética', 'vigencia_desde': self.day.isoformat(),
            'limites': [{'nutriente_codigo': 'QA', 'unidad': 'g/kg', 'base': 'DM', 'minimo': 1}]}
        for criteria in ({'gestacion': 'EXPOSED'}, {'sexo': 'MALE'}, {'gestacion': 'NO_VERIFICADO'},
                         {'lactancia': 'TO_CONFIRM'}, {'trimestre': 'primero'}):
            with self.subTest(criteria=criteria):
                serializer = ProfileInput(data={**payload, 'criterios': criteria})
                self.assertFalse(serializer.is_valid())
                self.assertIn('criterios', serializer.errors)
        serializer = ProfileInput(data={**payload, 'criterios': self.conditions})
        self.assertTrue(serializer.is_valid(), serializer.errors)
