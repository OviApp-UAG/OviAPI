from datetime import date, datetime, timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PermissionCode
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalFact
from apps.animals.models import Animal, EstanciaAnimal, Medicion
from apps.finances.models import FinancialEntry, FinancialPayment, FinancialPeriod
from apps.nutrition.models import FormulaComponent, FormulaVersion, IngredientVersion
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import OWNER_PERMISSIONS
from apps.reproduction.models import CriaParto, EventoReproductivo, Gestacion, Parto
from .models import IndicatorSnapshot


class IndicatorEndpointTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(nombre='Propietario indicadores', phone='+12025550881', phone_verified=True)
        self.ranch = Ranch.objects.create(name='Rancho indicadores', country='MX', state='Jalisco', municipality='QA', locality='QA',
            descriptive_location='Pruebas sintéticas', official_owner=self.owner)
        Vinculo.objects.create(user=self.owner, ranch=self.ranch, scope_type='RANCH', profile='OWNER', status='ACTIVE',
            permissions=OWNER_PERMISSIONS, valid_from=timezone.now() - timedelta(days=365))
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.root = f'/api/v1/ranches/{self.ranch.pk}/indicators/'
        self.cut = date(2026, 11, 20)

    def animal(self, folio, *, birth_date=date(2026, 1, 1), entry_date=date(2026, 1, 1)):
        animal = Animal.objects.create(sex='FEMALE', breed_code='QA', color_code='QA', registered_at=timezone.now(), birth_date=birth_date)
        stay = EstanciaAnimal.objects.create(animal=animal, ranch=self.ranch, entry_date=entry_date,
            entry_reason='PURCHASE', custodian=self.owner)
        return animal, stay

    def birth_cohort(self, live=1, stillborn=0, *, event_date=date(2026, 10, 1)):
        mother, _ = self.animal('MOTHER')
        pregnancy = Gestacion.objects.create(mother=mother, ranch=self.ranch, status='ENDED_BY_BIRTH')
        birth = Parto.objects.create(mother=mother, ranch=self.ranch, effective_date=event_date,
            responsible=self.owner, pregnancy=pregnancy)
        children = []
        for index in range(live + stillborn):
            child, _ = self.animal(f'CHILD-{index}', birth_date=event_date)
            condition = 'LIVE' if index < live else 'STILLBORN'
            children.append(CriaParto.objects.create(birth=birth, animal=child, client_ref=uuid4(), birth_condition=condition))
        return pregnancy, birth, children

    def result(self, response, code):
        self.assertEqual(response.status_code, 200, response.content)
        return next(item for item in response.json()['data'] if item['codigo'] == code)

    def test_srs_inventory_and_mortality_examples_share_the_population_at_risk(self):
        start = date(2026, 10, 1)
        initial = [self.animal(f'BASE-{index}') for index in range(100)]
        birth = Parto.objects.create(mother=initial[0][0], ranch=self.ranch, effective_date=start, responsible=self.owner)
        for index in range(10):
            calf, stay = self.animal(f'BORN-{index}', birth_date=start, entry_date=start)
            stay.entry_reason = 'NACIMIENTO'
            stay.save(update_fields=['entry_reason'])
            CriaParto.objects.create(birth=birth, animal=calf, client_ref=uuid4(), birth_condition='LIVE')
        for index in range(5):
            self.animal(f'PURCHASE-{index}', entry_date=start)
        for animal, stay in initial[1:3]:
            AnimalFact.objects.create(animal=animal, stay=stay, kind='DEATH', effective_date=start, responsible=self.owner)
        for animal, stay in initial[3:6]:
            stay.exit_date, stay.status = start, 'CLOSED'
            stay.save(update_fields=['exit_date', 'status'])
            AnimalFact.objects.create(animal=animal, stay=stay, kind='EXIT', effective_date=start, responsible=self.owner)
        animal, stay = initial[6]
        AnimalFact.objects.create(animal=animal, stay=stay, kind='DEATH', effective_date=start,
            responsible=self.owner, annulled=True)
        response = self.client.get(self.root, {'codigos': 'INVENTARIO_VIVO_CORTE,MORTALIDAD_GENERAL_PERIODO',
            'fecha_desde': start.isoformat(), 'fecha_hasta': self.cut.isoformat(), 'fecha_corte': self.cut.isoformat()})
        inventory = self.result(response, 'INVENTARIO_VIVO_CORTE')
        mortality = self.result(response, 'MORTALIDAD_GENERAL_PERIODO')
        self.assertEqual(inventory['valor'], 110)
        self.assertEqual((mortality['numerador'], mortality['denominador'], mortality['valor']), (2, 115, 1.74))

    def test_srs_mixed_birth_cohort_retains_distinct_followup_denominators(self):
        cohort = uuid4()
        children = []
        for index, live in enumerate((2, 2, 2, 1, 1, 1, 1)):
            pregnancy, _, offspring = self.birth_cohort(live=live, stillborn=int(index == 0))
            pregnancy.cohort_id = cohort
            pregnancy.save(update_fields=['cohort_id'])
            children.extend(child.animal for child in offspring if child.birth_condition == 'LIVE')
        for animal in children[:8]:
            AnimalFact.objects.create(animal=animal, stay=animal.estancias.get(), kind='WEANING',
                effective_date=date(2026, 11, 15), responsible=self.owner)
        AnimalFact.objects.create(animal=children[9], stay=children[9].estancias.get(), kind='DEATH',
            effective_date=date(2026, 11, 16), responsible=self.owner)
        params = {'codigos': 'PROLIFICIDAD,MORTINATALIDAD,MORTALIDAD_PREDESTETE,TASA_DESTETE_COHORTE',
            'fecha_desde': '2026-10-01', 'fecha_hasta': self.cut.isoformat(), 'fecha_corte': self.cut.isoformat(),
            'cohorte_id': str(cohort)}
        response = self.client.get(self.root, params)
        predestete = self.result(response, 'MORTALIDAD_PREDESTETE')
        self.assertEqual((predestete['numerador'], predestete['denominador'], predestete['valor']), (1, 10, 10.0))
        self.assertEqual((predestete['quality'], predestete['coverage']['missing']), ('PROVISIONAL', 1))
        AnimalFact.objects.create(animal=children[8], stay=children[8].estancias.get(), kind='WEANING',
            effective_date=self.cut, responsible=self.owner)
        response = self.client.get(self.root, params)
        for code, expected in {'PROLIFICIDAD': (11, 7, 1.57), 'MORTINATALIDAD': (1, 11, 9.09),
                'MORTALIDAD_PREDESTETE': (1, 10, 10.0), 'TASA_DESTETE_COHORTE': (9, 10, 90.0)}.items():
            with self.subTest(code=code):
                indicator = self.result(response, code)
                self.assertEqual((indicator['numerador'], indicator['denominador'], indicator['valor']), expected)
                self.assertEqual(indicator['quality'], 'FINAL')

    def test_cohort_calculation_excludes_events_after_cut(self):
        _, birth, children = self.birth_cohort(live=2, stillborn=1)
        AnimalFact.objects.create(animal=children[0].animal, stay=children[0].animal.estancias.first(), kind='WEANING',
            effective_date=date(2026, 11, 10), responsible=self.owner)
        self.birth_cohort(live=4, event_date=date(2026, 12, 1))
        response = self.client.get(self.root, {'codigos': 'PROLIFICIDAD,MORTINATALIDAD,TASA_DESTETE_COHORTE',
            'fecha_desde': '2026-10-01', 'fecha_hasta': '2026-12-31', 'fecha_corte': self.cut.isoformat(),
            'cohorte_id': str(birth.pk)})
        prolificidad = self.result(response, 'PROLIFICIDAD')
        mortinatalidad = self.result(response, 'MORTINATALIDAD')
        destete = self.result(response, 'TASA_DESTETE_COHORTE')
        self.assertEqual((prolificidad['numerador'], prolificidad['denominador'], prolificidad['valor']), (3, 1, 3.0))
        self.assertEqual((mortinatalidad['numerador'], mortinatalidad['denominador'], mortinatalidad['valor']), (1, 3, 33.33))
        self.assertEqual((destete['numerador'], destete['denominador'], destete['cohorte_id']), (1, 2, str(birth.pk)))
        self.assertEqual(destete['fecha_corte'], self.cut.isoformat())
        self.assertEqual(destete['quality'], 'PROVISIONAL')

    def test_zero_denominator_is_not_calculable_and_open_window_is_provisional(self):
        response = self.client.get(self.root, {'codigos': 'MORTALIDAD_PREDESTETE', 'fecha_desde': '2026-10-01',
            'fecha_hasta': '2026-12-31', 'fecha_corte': self.cut.isoformat()})
        zero = self.result(response, 'MORTALIDAD_PREDESTETE')
        self.assertIsNone(zero['valor'])
        self.assertEqual((zero['numerador'], zero['denominador'], zero['quality']), (0, 0, 'NOT_CALCULABLE'))
        _, birth, children = self.birth_cohort(live=1)
        response = self.client.get(self.root, {'codigos': 'MORTALIDAD_PREDESTETE', 'fecha_desde': '2026-10-01',
            'fecha_hasta': '2026-12-31', 'fecha_corte': self.cut.isoformat(), 'cohorte_id': str(birth.pk)})
        provisional = self.result(response, 'MORTALIDAD_PREDESTETE')
        self.assertEqual(provisional['quality'], 'PROVISIONAL')
        self.assertEqual(provisional['coverage']['missing'], 1)
        self.assertEqual(provisional['numerador'], 0)

    def test_pregnancy_ratio_uses_campaign_and_cutoff_diagnoses(self):
        cohort = uuid4()
        for index in range(10):
            mother, _ = self.animal(f'PREG-{index}')
            breeding = EventoReproductivo.objects.create(ranch=self.ranch, type='BREEDING', effective_date=date(2026, 10, 1), responsible=self.owner)
            status = 'CONFIRMED' if index < 8 else 'EXPOSED'
            diagnosis = None
            if index < 8:
                diagnosis = EventoReproductivo.objects.create(ranch=self.ranch, type='DIAGNOSIS',
                    effective_date=date(2026, 11, 25) if index == 7 else date(2026, 11, 10), responsible=self.owner)
            Gestacion.objects.create(mother=mother, ranch=self.ranch, status=status, cohort_id=cohort,
                breeding_event=breeding, diagnosis_event=diagnosis)
        row = self.result(self.client.get(self.root, {'codigos': 'PRENEZ_POR_CAMPANA', 'cohorte_id': str(cohort),
            'fecha_desde': '2026-10-01', 'fecha_hasta': '2026-12-31', 'fecha_corte': self.cut.isoformat()}), 'PRENEZ_POR_CAMPANA')
        self.assertEqual((row['numerador'], row['denominador'], row['valor']), (7, 10, 70.0))
        self.assertEqual(row['quality'], 'PROVISIONAL')
        self.assertEqual(row['coverage']['missing'], 3)
        final_cut = '2026-11-28'
        row = self.result(self.client.get(self.root, {'codigos': 'PRENEZ_POR_CAMPANA', 'cohorte_id': str(cohort),
            'fecha_desde': '2026-10-01', 'fecha_hasta': final_cut, 'fecha_corte': final_cut}), 'PRENEZ_POR_CAMPANA')
        self.assertEqual((row['numerador'], row['denominador'], row['valor']), (8, 10, 80.0))
        self.assertEqual(row['coverage']['missing'], 2)

    def test_confirmed_pregnancy_to_birth_ratio_is_cohort_scoped(self):
        cohort = uuid4()
        for index in range(8):
            mother, _ = self.animal(f'BIRTH-{index}')
            breeding = EventoReproductivo.objects.create(ranch=self.ranch, type='BREEDING', effective_date=date(2026, 1, 1), responsible=self.owner)
            pregnancy = Gestacion.objects.create(mother=mother, ranch=self.ranch,
                status='ENDED_BY_BIRTH' if index < 7 else 'ENDED_BY_LOSS', cohort_id=cohort,
                breeding_event=breeding, ended_at=timezone.make_aware(datetime.combine(self.cut - timedelta(days=1), datetime.min.time())))
            if index < 7:
                Parto.objects.create(mother=mother, ranch=self.ranch, effective_date=date(2026, 10, 1),
                    responsible=self.owner, pregnancy=pregnancy)
        row = self.result(self.client.get(self.root, {'codigos': 'PARTO_GESTACION_CONFIRMADA', 'cohorte_id': str(cohort),
            'fecha_desde': '2026-01-01', 'fecha_hasta': '2026-12-31', 'fecha_corte': self.cut.isoformat()}), 'PARTO_GESTACION_CONFIRMADA')
        self.assertEqual((row['numerador'], row['denominador'], row['valor']), (7, 8, 87.5))
        self.assertEqual(row['cohorte_id'], str(cohort))

    def test_weight_gain_and_general_mortality_follow_effective_period(self):
        animal, stay = self.animal('MEASURED')
        Medicion.objects.create(animal=animal, stay=stay, type='WEIGHT', value='10.00', unit='kg',
            effective_date=date(2026, 8, 1), responsible=self.owner)
        Medicion.objects.create(animal=animal, stay=stay, type='WEIGHT', value='30.00', unit='kg',
            effective_date=date(2026, 11, 9), responsible=self.owner)
        AnimalFact.objects.create(animal=animal, stay=stay, kind='DEATH', effective_date=date(2026, 11, 10), responsible=self.owner)
        AnimalFact.objects.create(animal=animal, stay=stay, kind='DEATH', effective_date=date(2026, 12, 10), responsible=self.owner)
        response = self.client.get(self.root, {'codigos': 'GANANCIA_DIARIA_PESO,MORTALIDAD_GENERAL_PERIODO',
            'fecha_desde': '2026-08-01', 'fecha_hasta': '2026-12-31', 'fecha_corte': self.cut.isoformat()})
        gain = self.result(response, 'GANANCIA_DIARIA_PESO')
        mortality = self.result(response, 'MORTALIDAD_GENERAL_PERIODO')
        self.assertEqual((gain['numerador'], gain['denominador'], gain['valor']), (20.0, 100, 0.2))
        self.assertEqual((mortality['numerador'], mortality['denominador'], mortality['valor']), (1, 1, 100.0))

    def test_srs_weight_gain_is_not_calculable_when_dates_are_equal(self):
        animal, stay = self.animal('SAME-DAY')
        for weight in ('10.00', '30.00'):
            Medicion.objects.create(animal=animal, stay=stay, type='WEIGHT', value=weight, unit='kg',
                effective_date=self.cut, responsible=self.owner)
        row = self.result(self.client.get(self.root, {'codigos': 'GANANCIA_DIARIA_PESO',
            'fecha_corte': self.cut.isoformat()}), 'GANANCIA_DIARIA_PESO')
        self.assertEqual((row['denominador'], row['valor'], row['quality']), (0, None, 'NOT_CALCULABLE'))

    def test_unknown_codes_and_inverted_dates_are_validation_errors(self):
        unknown = self.client.get(self.root, {'codigos': 'NO_ES_FORMULA'})
        self.assertEqual(unknown.status_code, 400)
        inverted = self.client.get(self.root, {'fecha_desde': '2026-12-01', 'fecha_hasta': '2026-10-01'})
        self.assertEqual(inverted.status_code, 400)

    def test_financial_indicators_require_finance_read_permission(self):
        worker = get_user_model().objects.create_user(nombre='Trabajador', phone='+12025550882', phone_verified=True)
        Vinculo.objects.create(user=worker, ranch=self.ranch, scope_type='RANCH', profile='WORKER', status='ACTIVE',
            permissions=[PermissionCode.RANCH_READ.value, PermissionCode.ANIMAL_READ.value], valid_from=timezone.now() - timedelta(days=1))
        client = APIClient()
        authenticate_client(client, worker)
        response = client.get(self.root, {'codigos': 'SALDO_CAJA_PERIODO'})
        self.assertEqual(response.status_code, 403)

    def test_srs_cash_balance_uses_only_settled_amounts(self):
        period = FinancialPeriod.objects.create(ranch=self.ranch, periodo='2026-11')
        for entry_type, category, amount, paid in (
                ('INCOME', 'ANIMAL_SALE', '11000.00', '10000.00'),
                ('EXPENSE', 'FEED', '5000.00', '4700.00'),
                ('EXPENSE', 'FEED', '999.00', None)):
            entry = FinancialEntry.objects.create(ranch=self.ranch, period=period, tipo=entry_type,
                fecha_hecho=self.cut, categoria_codigo=category, descripcion='Dato sintético de caja',
                importe_mxn=amount, actor=self.owner)
            if paid is not None:
                FinancialPayment.objects.create(entry=entry, period=period, fecha_pago=self.cut,
                    importe_mxn=paid, responsable=self.owner)
        row = self.result(self.client.get(self.root, {'codigos': 'SALDO_CAJA_PERIODO',
            'fecha_desde': '2026-11-01', 'fecha_hasta': self.cut.isoformat(), 'fecha_corte': self.cut.isoformat()}),
            'SALDO_CAJA_PERIODO')
        self.assertEqual((row['valor'], row['unidad'], row['coverage']['observed']), (5300.0, 'MXN', 2))
        self.assertIn('no es utilidad neta', row['explanation'])

    def test_srs_feed_budget_preserves_planned_basis_and_does_not_create_entries(self):
        ingredient = IngredientVersion.objects.create(ranch=self.ranch, name='Ingrediente sintético', purchase_unit='kg',
            kg_per_unit='1.000000', price='7.600000', source='Dato QA sintético', source_date='2026-11-01')
        formula = FormulaVersion.objects.create(ranch=self.ranch, name='Ración de referencia', daily_kg='2.000000', base='TCO')
        FormulaComponent.objects.create(formula=formula, ingredient=ingredient, fraction='1.000000')
        animals = [self.animal(f'FEED-{index}')[0] for index in range(10)]
        row = self.result(self.client.get(self.root, {'codigos': 'COSTO_ALIMENTARIO_PREVISTO',
            'fecha_desde': '2026-11-16', 'fecha_hasta': self.cut.isoformat(), 'fecha_corte': self.cut.isoformat(),
            'formula_id': str(formula.identity), 'formula_version': formula.revision,
            'animal_ids': ','.join(str(animal.pk) for animal in animals)}), 'COSTO_ALIMENTARIO_PREVISTO')
        self.assertEqual((row['valor'], row['unidad'], row['quality']), (760.0, 'MXN', 'FINAL'))
        self.assertEqual((row['supuestos']['cantidad_diaria_kg'], row['supuestos']['precio_mxn_kg'], row['supuestos']['dias']), (2.0, 7.6, 5))
        self.assertIs(row['supuestos']['is_observed_consumption'], False)
        self.assertEqual(row['faltantes'], [])
        self.assertFalse(FinancialEntry.objects.filter(ranch=self.ranch).exists())

    def test_correction_creates_new_immutable_snapshot_version(self):
        mother, stay = self.animal('MORTALITY')
        AnimalFact.objects.create(animal=mother, stay=stay, kind='DEATH', effective_date=date(2026, 11, 5), responsible=self.owner)
        params = {'codigos': 'MORTALIDAD_GENERAL_PERIODO', 'fecha_desde': '2026-11-01', 'fecha_hasta': '2026-11-30',
                  'fecha_corte': self.cut.isoformat()}
        first = self.result(self.client.get(self.root, params), 'MORTALIDAD_GENERAL_PERIODO')
        old_snapshot = IndicatorSnapshot.objects.get(ranch_id=self.ranch.pk)
        fact = AnimalFact.objects.get(kind='DEATH')
        fact.annulled = True
        fact.version += 1
        fact.save(update_fields=['annulled', 'version', 'updated_at'])
        second = self.result(self.client.get(self.root, params), 'MORTALIDAD_GENERAL_PERIODO')
        self.assertEqual(first['calculation_version'], 1)
        self.assertEqual(second['calculation_version'], 2)
        old_snapshot.refresh_from_db()
        self.assertEqual(old_snapshot.calculation_version, 1)
        self.assertEqual(old_snapshot.payload[0]['numerador'], 1)

    def test_ranch_isolation(self):
        other = get_user_model().objects.create_user(nombre='Otro dueño', phone='+12025550883', phone_verified=True)
        other_ranch = Ranch.objects.create(name='Otro rancho', country='MX', state='Jalisco', municipality='QA', locality='QA',
            descriptive_location='Otro ámbito', official_owner=other)
        Vinculo.objects.create(user=other, ranch=other_ranch, scope_type='RANCH', profile='OWNER', status='ACTIVE',
            permissions=OWNER_PERMISSIONS, valid_from=timezone.now() - timedelta(days=1))
        self.animal('LOCAL')
        foreign_animal = Animal.objects.create(sex='FEMALE', breed_code='QA', color_code='QA', registered_at=timezone.now(), birth_date=date(2026, 1, 1))
        EstanciaAnimal.objects.create(animal=foreign_animal, ranch=other_ranch, entry_date=date(2026, 1, 1), entry_reason='PURCHASE', custodian=other)
        row = self.result(self.client.get(self.root, {'codigos': 'INVENTARIO_VIVO_CORTE'}), 'INVENTARIO_VIVO_CORTE')
        self.assertEqual(row['numerador'], 1)
