from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.auditing.models import Auditoria
from apps.animals.models import Animal, EstanciaAnimal
from apps.nutrition.models import FormulaComponent, FormulaVersion, IngredientVersion
from apps.ranches.models import Ranch, Vinculo
from .models import FinancialEntry, FinancialPayment, FinancialPeriod


BASE = '/api/v1/ranches/{}/'


class FinancialAPITests(TestCase):
    @classmethod
    def setUpTestData(cls):
        user_model = get_user_model()
        cls.owner = user_model.objects.create_user(nombre='Dueño QA', phone='+12025550101', phone_verified=True)
        cls.worker = user_model.objects.create_user(nombre='Trabajador QA', phone='+12025550102', phone_verified=True)
        cls.other_owner = user_model.objects.create_user(nombre='Otro dueño QA', phone='+12025550103', phone_verified=True)
        cls.ranch = cls.make_ranch(cls.owner, 'Rancho A')
        cls.other_ranch = cls.make_ranch(cls.other_owner, 'Rancho B')
        cls.link(cls.owner, cls.ranch, ['finance.view', 'finance.capture', 'nutrition.read'])
        cls.link(cls.worker, cls.ranch, ['health.read', 'health.capture'])
        cls.link(cls.other_owner, cls.other_ranch, ['finance.view', 'finance.capture'])

    @classmethod
    def make_ranch(cls, owner, name):
        return Ranch.objects.create(
            name=name, country='MX', state='Jalisco', municipality='QA', locality=name,
            descriptive_location='Prueba sintética', official_owner=owner,
        )

    @staticmethod
    def link(user, ranch, permissions):
        Vinculo.objects.create(
            user=user, ranch=ranch, scope_type='RANCH', profile='OWNER', permissions=permissions,
            valid_from=timezone.now() - timedelta(days=1), principal=user == ranch.official_owner,
        )

    def setUp(self):
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.url = BASE.format(self.ranch.pk) + 'financial-entries/'

    def payload(self, **overrides):
        return {
            'operation_id': str(uuid4()), 'fecha_hecho': '2026-04-10', 'tipo': 'INCOME',
            'categoria_codigo': 'ANIMAL_SALE', 'descripcion': 'Venta de prueba', 'importe_mxn': 100.00,
            'estado_pago': 'PENDING', **overrides,
        }

    def make_animal(self):
        animal = Animal.objects.create(sex='FEMALE', breed_code='QA', color_code='QA', registered_at=timezone.now(), created_by=self.owner, updated_by=self.owner)
        EstanciaAnimal.objects.create(animal=animal, ranch=self.ranch, entry_date=date(2026, 4, 1), custodian=self.owner, created_by=self.owner, updated_by=self.owner)
        return animal

    def make_movement(self):
        from apps.animals.movement_models import TransferProposal
        return str(TransferProposal.objects.create(origin=self.ranch, destination=self.other_ranch, created_by=self.owner, updated_by=self.owner).pk)

    def post_entry(self, payload=None, status=201):
        response = self.client.post(self.url, payload or self.payload(), format='json')
        self.assertEqual(response.status_code, status, response.content)
        result = response.json()
        return result.get('data', result)

    def post_payment(self, entry, *, amount, day='2026-04-12', operation_id=None, status=201, **extra):
        body = {'operation_id': str(operation_id or uuid4()), 'fecha_pago': day,
                'importe_mxn': amount, **extra}
        response = self.client.post(self.url + f'{entry["id"]}/payments/', body, format='json')
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def test_income_expense_pending_paid_and_money_validation(self):
        for kind, category in [('INCOME', 'SERVICES'), ('EXPENSE', 'FEED')]:
            entry = self.post_entry(self.payload(tipo=kind, categoria_codigo=category))
            self.assertEqual(entry['paid_amount_mxn'], '0.00')
            self.assertEqual(entry['outstanding_amount_mxn'], '100.00')
        paid = self.post_entry(self.payload(fecha_pago='2026-04-11', estado_pago='PAID'))
        self.assertEqual(paid['paid_amount_mxn'], '100.00')
        self.assertEqual(paid['outstanding_amount_mxn'], '0.00')
        self.assertEqual(FinancialPayment.objects.filter(entry_id=paid['id']).count(), 1)
        for amount in (0, -1, 1.234, 99999999999.99):
            with self.subTest(amount=amount):
                self.post_entry(self.payload(importe_mxn=amount), status=400)
        self.post_entry(self.payload(estado_pago='PAID'), status=400)

    def test_partial_payments_and_period_totals(self):
        entry = self.post_entry(self.payload(importe_mxn=100.00))
        periods = self.client.get(BASE.format(self.ranch.pk) + 'financial-periods/?periodo=2026-04').json()['data']
        self.assertEqual(periods[0]['pending_receivable_mxn'], '100.00')
        first = self.post_payment(entry, amount=35.00)['data']
        self.assertEqual(first['entry']['estado_pago'], 'PENDING')
        self.assertEqual(first['entry']['paid_amount_mxn'], '35.00')
        self.assertEqual(first['entry']['outstanding_amount_mxn'], '65.00')
        self.assertEqual(self.client.get(BASE.format(self.ranch.pk) + 'financial-periods/?periodo=2026-04')
                         .json()['data'][0]['confirmed_income_mxn'], '35.00')
        second = self.post_payment(entry, amount=65.00)['data']
        self.assertEqual(second['entry']['estado_pago'], 'PAID')
        self.assertEqual(second['entry']['outstanding_amount_mxn'], '0.00')
        excess = self.post_payment(entry, amount=0.01, status=400)
        self.assertEqual(excess['error']['code'], 'VALIDATION_ERROR')
        stored_entry = FinancialEntry.objects.get(pk=entry['id'])
        self.assertEqual(stored_entry.outstanding_amount_mxn, Decimal('0.00'))

    def test_proposal_does_not_count_until_payment(self):
        entry = self.post_entry(self.payload(is_proposal=True, movement_id=self.make_movement()))
        self.assertEqual(entry['estado_pago'], 'PENDING')
        self.assertEqual(entry['paid_amount_mxn'], '0.00')
        self.assertEqual(self.client.get(BASE.format(self.ranch.pk) + 'financial-periods/?periodo=2026-04')
                         .json()['data'][0]['confirmed_income_mxn'], '0.00')
        self.post_payment(entry, amount=100.00)
        self.assertEqual(self.client.get(BASE.format(self.ranch.pk) + 'financial-periods/?periodo=2026-04')
                         .json()['data'][0]['confirmed_income_mxn'], '100.00')
        self.post_entry(self.payload(is_proposal=True, movement_id=FinancialEntry.objects.get(pk=entry['id']).movement_id),
                        status=400)

    def test_entry_and_payment_idempotency(self):
        payload = self.payload()
        first = self.post_entry(payload)
        replay = self.client.post(self.url, payload, format='json')
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.json()['data']['id'], first['id'])
        conflict = self.client.post(self.url, {**payload, 'importe_mxn': 120.00}, format='json')
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()['error']['code'], 'IDEMPOTENCY_CONFLICT')
        payment_id = uuid4()
        p1 = self.post_payment(first, amount=10.00, operation_id=payment_id)['data']['payment']
        p2 = self.post_payment(first, amount=10.00, operation_id=payment_id, status=200)['data']['payment']
        self.assertEqual(p1['id'], p2['id'])
        conflict = self.client.post(self.url + f'{first["id"]}/payments/',
                                     {'operation_id': str(payment_id), 'fecha_pago': '2026-04-12', 'importe_mxn': 11.00},
                                     format='json')
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.json()['error']['code'], 'IDEMPOTENCY_CONFLICT')

    def test_closed_period_rejected_and_payment_date_period_is_separate(self):
        entry = self.post_entry(self.payload(fecha_hecho='2026-03-31'))
        march = FinancialPeriod.objects.get(ranch=self.ranch, periodo='2026-03')
        march.status = FinancialPeriod.CLOSED
        march.save(update_fields=('status',))
        # El asiento de marzo queda bloqueado; un pago en abril se imputa al periodo de abril.
        self.post_entry(self.payload(fecha_hecho='2026-03-20'), status=409)
        self.post_payment(entry, amount=25.00, day='2026-04-01')
        april = FinancialPeriod.objects.get(ranch=self.ranch, periodo='2026-04')
        self.assertTrue(april.payments.exists())
        april.status = FinancialPeriod.CLOSED
        april.save(update_fields=('status',))
        self.post_payment(entry, amount=1.00, day='2026-04-20', status=409)

    def test_ranch_isolation_and_financial_rbac(self):
        entry = self.post_entry()
        response = self.client.get(BASE.format(self.other_ranch.pk) + 'financial-entries/')
        self.assertEqual(response.status_code, 404)
        authenticate_client(self.client, self.worker)
        response = self.client.get(self.url)
        self.assertEqual(response.status_code, 403)
        response = self.client.post(self.url, self.payload(), format='json')
        self.assertEqual(response.status_code, 403)
        authenticate_client(self.client, self.owner)
        self.assertEqual(self.client.get(self.url).json()['data'][0]['id'], entry['id'])

    def test_financial_audit_written_for_entry_and_payment(self):
        entry = self.post_entry()
        self.post_payment(entry, amount=10)
        actions = set(Auditoria.objects.filter(scope=f'ranch:{self.ranch.pk}').values_list('action', flat=True))
        self.assertIn('CREATE', actions)
        self.assertIn('PAYMENT', actions)

    def test_direct_allocation_exact_sum_rejects_cent_difference_and_is_readable(self):
        animals = [str(self.make_animal().pk) for _ in range(2)]
        reparto = {'criterio': 'DIRECT', 'miembros': [
            {'animal_id': animals[0], 'importe_mxn': 40.00},
            {'animal_id': animals[1], 'importe_mxn': 60.00},
        ]}
        payload = self.payload(tipo='EXPENSE', categoria_codigo='FEED', importe_mxn=100.00, reparto=reparto)
        entry = self.post_entry(payload)
        replay = self.client.post(self.url, payload, format='json')
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertEqual({row['animal_id']: row['importe_mxn'] for row in entry['reparto']['miembros']},
                         {animals[0]: '40.00', animals[1]: '60.00'})
        detail_response = self.client.get(self.url + f"{entry['id']}/").json()
        detail = detail_response.get('data', detail_response)
        self.assertEqual(detail['reparto'], entry['reparto'])
        invalid = {**reparto, 'miembros': [{**reparto['miembros'][0], 'importe_mxn': 39.99}, reparto['miembros'][1]]}
        response = self.client.post(self.url, self.payload(tipo='EXPENSE', categoria_codigo='FEED', importe_mxn=100.00, reparto=invalid), format='json')
        self.assertEqual(response.status_code, 400)
        self.assertEqual(response.json()['error']['code'], 'VALIDATION_ERROR')

    def test_animal_day_allocation_assigns_residual_cent_deterministically(self):
        animal_ids = sorted(str(self.make_animal().pk) for _ in range(3))
        reparto = {'criterio': 'ANIMAL_DAY', 'miembros': [
            {'animal_id': animal_id, 'animal_dias': 30} for animal_id in reversed(animal_ids)
        ]}
        entry = self.post_entry(self.payload(tipo='EXPENSE', categoria_codigo='FEED', importe_mxn=100.00, reparto=reparto))
        assigned = {row['animal_id']: row['importe_mxn'] for row in entry['reparto']['miembros']}
        self.assertEqual(assigned, {animal_ids[0]: '33.34', animal_ids[1]: '33.33', animal_ids[2]: '33.33'})
        self.assertEqual(sum((Decimal(value) for value in assigned.values()), Decimal('0')), Decimal('100.00'))

    def test_cash_report_separates_observed_payments_and_pending_commitments(self):
        self.post_entry(self.payload(importe_mxn=10700.00, estado_pago='PAID', fecha_pago='2026-04-12'))
        for category, amount in [('FEED', 3000.00), ('MEDICINE_HEALTH', 500.00),
                                 ('TRANSPORT', 200.00), ('LABOR', 1000.00),
                                 ('INVESTMENT_EQUIPMENT', 700.00)]:
            self.post_entry(self.payload(tipo='EXPENSE', categoria_codigo=category, importe_mxn=amount,
                                         estado_pago='PAID', fecha_pago='2026-04-15'))
        self.post_entry(self.payload(importe_mxn=300.00, estado_pago='PENDING'))
        self.post_entry(self.payload(tipo='EXPENSE', categoria_codigo='FEED', importe_mxn=900.00, estado_pago='PENDING'))
        response = self.client.get(BASE.format(self.ranch.pk) + 'reports/cash/?fecha_desde=2026-04-01&fecha_hasta=2026-04-30')
        self.assertEqual(response.status_code, 200, response.content)
        report = response.json().get('data', response.json())
        self.assertEqual(report['cobros_confirmados_mxn'], '10700.00')
        self.assertEqual(report['pagos_operativos_confirmados_mxn'], '4700.00')
        self.assertEqual(report['pagos_inversion_confirmados_mxn'], '700.00')
        self.assertEqual(report['saldo_caja_mxn'], '5300.00')
        self.assertEqual(report['compromisos_por_cobrar_mxn'], '300.00')
        self.assertEqual(report['compromisos_por_pagar_mxn'], '900.00')
        self.assertEqual(report['result_type'], 'CASH_FLOW_ONLY')
        self.assertIs(report['is_net_profit'], False)
        reversed_dates = self.client.get(BASE.format(self.ranch.pk) + 'reports/cash/?fecha_desde=2026-05-01&fecha_hasta=2026-04-30')
        self.assertEqual(reversed_dates.status_code, 400)

    def test_feed_budget_uses_formula_cost_without_creating_financial_entry(self):
        ingredients = [IngredientVersion.objects.create(ranch=self.ranch, name=f'Ingrediente {index}',
            purchase_unit='kg', kg_per_unit='1.000000', price=price, source='Dato QA sintético',
            source_date='2026-04-01') for index, price in enumerate(('9.000000', '10.000000'), start=1)]
        formula = FormulaVersion.objects.create(ranch=self.ranch, name='Formula QA', daily_kg='1.000000', base='TCO')
        for ingredient in ingredients:
            FormulaComponent.objects.create(formula=formula, ingredient=ingredient, fraction='0.500000')
        animal_ids = []
        for _ in range(8):
            animal = Animal.objects.create(sex='FEMALE', breed_code='PELIBUEY', breed_catalog_version='1.0',
                                           color_code='BLANCO', color_catalog_version='1.0', registered_at=timezone.now())
            EstanciaAnimal.objects.create(animal=animal, ranch=self.ranch, entry_date='2026-04-01',
                entry_reason='PURCHASE', custodian=self.owner)
            animal_ids.append(str(animal.pk))
        before_entries = FinancialEntry.objects.count()
        query = (BASE.format(self.ranch.pk) + f"reports/feed-budget/?formula_id={formula.identity}&formula_version=1"
                 f"&animal_ids={','.join(animal_ids)}&fecha_desde=2026-04-01&fecha_hasta=2026-04-10")
        response = self.client.get(query)
        self.assertEqual(response.status_code, 200, response.content)
        report = response.json().get('data', response.json())
        self.assertEqual(report['presupuesto_estimado_mxn'], '760.00')
        self.assertEqual(report['dias_periodo'], 10)
        self.assertIs(report['is_observed_consumption'], False)
        self.assertIs(report['creates_financial_entry'], False)
        self.assertEqual(FinancialEntry.objects.count(), before_entries)
        reversed_query = query.replace('fecha_desde=2026-04-01&fecha_hasta=2026-04-10',
                                       'fecha_desde=2026-04-11&fecha_hasta=2026-04-10')
        self.assertEqual(self.client.get(reversed_query).status_code, 400)
