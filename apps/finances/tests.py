from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.auditing.models import Auditoria
from apps.animals.domain_models import AnimalFact
from apps.animals.models import Animal, EstanciaAnimal
from apps.core.domain import ranch_today
from apps.nutrition.models import FormulaComponent, FormulaVersion, IngredientVersion
from apps.ranches.models import Ranch, Vinculo
from .models import FinancialEntry, FinancialPayment, FinancialPeriod, FinancialPeriodClosure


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
        cls.link(cls.owner, cls.ranch, ['finance.view', 'finance.capture', 'finance.close', 'nutrition.read',
                                      'movement.confirm'])
        cls.link(cls.worker, cls.ranch, ['health.read', 'health.capture', 'finance.capture'], profile='WORKER')
        cls.link(cls.other_owner, cls.other_ranch, ['finance.view', 'finance.capture'])

    @classmethod
    def make_ranch(cls, owner, name):
        return Ranch.objects.create(
            name=name, country='MX', state='Jalisco', municipality='QA', locality=name,
            descriptive_location='Prueba sintética', official_owner=owner,
        )

    @staticmethod
    def link(user, ranch, permissions, profile='OWNER'):
        Vinculo.objects.create(
            user=user, ranch=ranch, scope_type='RANCH', profile=profile, permissions=permissions,
            valid_from=timezone.now() - timedelta(days=1), principal=user == ranch.official_owner,
        )

    def setUp(self):
        self.client = APIClient()
        self.session = authenticate_client(self.client, self.owner)
        self.url = BASE.format(self.ranch.pk) + 'financial-entries/'

    def reauthenticate_recently(self):
        self.session.reauthenticated_at = timezone.now()
        self.session.save(update_fields=('reauthenticated_at',))

    def payload(self, **overrides):
        return {
            'operation_id': str(uuid4()), 'fecha_hecho': '2026-04-10', 'tipo': 'INCOME',
            'categoria_codigo': 'ANIMAL_SALE', 'descripcion': 'Venta de prueba', 'importe_mxn': 100.00,
            'estado_pago': 'PENDING', **overrides,
        }

    def make_animal(self):
        animal = Animal.objects.create(sex='FEMALE', breed_code='QA', color_code='QA', registered_at=timezone.now(), created_by=self.owner, updated_by=self.owner)
        EstanciaAnimal.objects.create(animal=animal, ranch=self.ranch, entry_date=date(2026, 4, 1),
                                      entry_reason='PURCHASE', custodian=self.owner,
                                      created_by=self.owner, updated_by=self.owner)
        return animal

    def make_fact(self, *, kind='EXIT', effective_date=date(2026, 4, 10), **fields):
        animal = self.make_animal()
        return AnimalFact.objects.create(animal=animal, stay=animal.estancias.get(), kind=kind,
                                         effective_date=effective_date, responsible=self.owner, **fields)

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
        sale = self.make_fact(exit_reason='VENTA')
        entry = self.post_entry(self.payload(is_proposal=True, movement_id=str(sale.pk)))
        self.assertEqual(entry['estado_pago'], 'PENDING')
        self.assertEqual(entry['paid_amount_mxn'], '0.00')
        self.assertEqual(self.client.get(BASE.format(self.ranch.pk) + 'financial-periods/?periodo=2026-04')
                         .json()['data'][0]['confirmed_income_mxn'], '0.00')
        self.post_payment(entry, amount=100.00)
        self.assertEqual(self.client.get(BASE.format(self.ranch.pk) + 'financial-periods/?periodo=2026-04')
                         .json()['data'][0]['confirmed_income_mxn'], '100.00')
        self.post_entry(self.payload(is_proposal=True, movement_id=FinancialEntry.objects.get(pk=entry['id']).movement_id),
                        status=400)

    def test_external_sale_proposes_one_pending_income_for_the_whole_lot(self):
        animals = [self.make_animal(), self.make_animal()]
        today = ranch_today(self.ranch)
        url = BASE.format(self.ranch.pk) + 'external-exits/'
        sale = {'operation_id': str(uuid4()), 'animal_ids': [str(animal.pk) for animal in animals],
                'versiones_origen': [{'animal_id': str(animal.pk), 'version': animal.version} for animal in animals],
                'fecha_efectiva': today.isoformat(), 'responsable_id': str(self.owner.public_id),
                'tipo': 'EXTERNAL_SALE', 'motivo': 'Venta externa del lote QA', 'importe_mxn': 175.50,
                'destinatario_externo': {'nombre': 'Comprador externo QA'}}
        first = self.client.post(url, sale, format='json')
        replay = self.client.post(url, sale, format='json')
        self.assertEqual((first.status_code, replay.status_code), (201, 201), first.content)
        self.assertEqual(first.json()['data'], replay.json()['data'])
        self.assertEqual(FinancialEntry.objects.count(), 1)
        proposal = FinancialEntry.objects.get()
        movement = AnimalFact.objects.get(pk=first.json()['data']['id'])
        self.assertEqual((proposal.movement_id, proposal.lote_id), (movement.pk, movement.group_id))
        self.assertEqual(proposal.importe_mxn, Decimal('175.50'))
        self.assertEqual(proposal.estado_pago, 'PENDING')
        self.assertTrue(proposal.is_proposal)
        self.assertFalse(FinancialPayment.objects.exists())
        alternate_id = movement.group_id
        self.post_entry(self.payload(is_proposal=True, movement_id=str(alternate_id), fecha_hecho=today.isoformat()),
                        status=400)
        self.post_entry(self.payload(movement_id=str(alternate_id), fecha_hecho=today.isoformat(),
                                     estado_pago='PAID', fecha_pago=today.isoformat()), status=400)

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

    def test_direct_cost_can_reference_a_lot_without_creating_duplicate_expenses(self):
        lot_id = uuid4()
        fact = self.make_fact(kind='WEANING', group_id=lot_id)
        member = {'lote_id': str(lot_id), 'importe_mxn': 100.00}
        reparto = {'criterio': 'DIRECT', 'miembros': [member]}
        payload = self.payload(tipo='EXPENSE', categoria_codigo='FEED', lote_id=str(lot_id), reparto=reparto)
        entry = self.post_entry(payload)
        self.assertEqual(entry['lote_id'], str(lot_id))
        self.assertEqual(entry['reparto']['miembros'], [{**member, 'importe_mxn': '100.00', 'animal_dias': None}])
        self.assertEqual(self.client.post(self.url, payload, format='json').status_code, 200)
        self.assertEqual(FinancialEntry.objects.count(), 1)

        unknown = {'criterio': 'DIRECT', 'miembros': [{**member, 'lote_id': str(uuid4())}]}
        self.post_entry(self.payload(tipo='EXPENSE', categoria_codigo='FEED', reparto=unknown), status=404)
        two_targets = {'criterio': 'DIRECT', 'miembros': [{**member, 'animal_id': str(fact.animal_id)}]}
        self.post_entry(self.payload(tipo='EXPENSE', categoria_codigo='FEED', reparto=two_targets), status=400)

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

    def period_url(self):
        return BASE.format(self.ranch.pk) + 'financial-periods/'

    def test_period_create_prepare_close_and_closed_payment_guard(self):
        created = self.client.post(self.period_url(), {'operation_id': str(uuid4()), 'periodo': '2026-07'}, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        period = created.json()['data']
        self.assertEqual((period['status'], period['version']), ('OPEN', 1))
        self.assertFalse(FinancialEntry.objects.filter(period_id=period['id']).exists())
        self.assertEqual(self.client.post(self.period_url(), {'operation_id': str(uuid4()), 'periodo': '2026-07'}, format='json').status_code, 409)
        entry = self.post_entry(self.payload(fecha_hecho='2026-07-10', importe_mxn=55))
        prepared = self.client.post(self.period_url() + f"{period['id']}/prepare/",
                                    {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Preparación mensual de prueba'}, format='json')
        self.assertEqual(prepared.status_code, 200, prepared.content)
        result = prepared.json()['data']
        self.assertEqual((result['status'], result['version']), ('PREPARED', 2))
        self.assertEqual(result['pending_receivable_mxn'], '55.00')
        self.assertEqual(result['pending_commitments'][0]['entry_id'], entry['id'])
        self.reauthenticate_recently()
        closed = self.client.post(self.period_url() + f"{period['id']}/close/",
                                  {'operation_id': str(uuid4()), 'base_version': 2, 'motivo': 'Cierre autorizado de prueba'}, format='json')
        self.assertEqual(closed.status_code, 200, closed.content)
        self.assertEqual((closed.json()['data']['status'], closed.json()['data']['version']), ('CLOSED', 3))
        self.assertEqual(FinancialPeriodClosure.objects.filter(period_id=period['id']).count(), 1)
        payment = self.client.post(self.url + f"{entry['id']}/payments/",
                                   {'operation_id': str(uuid4()), 'fecha_pago': '2026-07-20', 'importe_mxn': 10},
                                   format='json')
        self.assertEqual(payment.status_code, 409)
        self.assertEqual(payment.json()['error']['code'], 'STATE_CONFLICT')

    def test_worker_cannot_close_even_with_finance_capture(self):
        period = self.client.post(self.period_url(), {'operation_id': str(uuid4()), 'periodo': '2026-08'}, format='json').json()['data']
        prepared = self.client.post(self.period_url() + f"{period['id']}/prepare/",
                                    {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Preparación para probar permisos'}, format='json')
        self.assertEqual(prepared.status_code, 200)
        authenticate_client(self.client, self.worker)
        response = self.client.post(self.period_url() + f"{period['id']}/close/",
                                    {'operation_id': str(uuid4()), 'base_version': 2, 'motivo': 'Intento de cierre sin autoridad'}, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(response.json()['error']['code'], 'PERMISSION_DENIED')

    def test_payment_invalidates_preparation_and_requires_a_new_review(self):
        entry = self.post_entry(self.payload())
        period_url = self.period_url() + f"{entry['period_id']}/"
        prepared = self.client.post(period_url + 'prepare/', {
            'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Preparación previa al cambio de partidas',
        }, format='json')
        self.assertEqual(prepared.status_code, 200, prepared.content)

        self.post_payment(entry, amount=25)
        period = FinancialPeriod.objects.get(pk=entry['period_id'])
        self.assertEqual((period.status, period.version, period.prepared_by_id), ('OPEN', 3, None))

        self.reauthenticate_recently()
        outdated = self.client.post(period_url + 'close/', {
            'operation_id': str(uuid4()), 'base_version': 2, 'motivo': 'Cierre con la versión de preparación anterior',
        }, format='json')
        self.assertEqual(outdated.status_code, 409)
        self.assertEqual(outdated.json()['error']['code'], 'VERSION_CONFLICT')

    def test_owner_close_requires_recent_reauthentication(self):
        period = self.client.post(self.period_url(), {'operation_id': str(uuid4()), 'periodo': '2026-11'}, format='json').json()['data']
        self.client.post(self.period_url() + f"{period['id']}/prepare/",
                         {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Preparación para reautenticación'}, format='json')
        denied = self.client.post(self.period_url() + f"{period['id']}/close/",
                                  {'operation_id': str(uuid4()), 'base_version': 2, 'motivo': 'Cierre sin reautenticación reciente'}, format='json')
        self.assertEqual(denied.status_code, 403)
        self.reauthenticate_recently()
        allowed = self.client.post(self.period_url() + f"{period['id']}/close/",
                                   {'operation_id': str(uuid4()), 'base_version': 2, 'motivo': 'Cierre luego de reautenticación'}, format='json')
        self.assertEqual(allowed.status_code, 200, allowed.content)

    def test_reopen_is_versioned_and_keeps_prior_closure_and_audit(self):
        period = self.client.post(self.period_url(), {'operation_id': str(uuid4()), 'periodo': '2026-09'}, format='json').json()['data']
        self.client.post(self.period_url() + f"{period['id']}/prepare/",
                         {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Preparación para cierre histórico'}, format='json')
        self.reauthenticate_recently()
        self.client.post(self.period_url() + f"{period['id']}/close/",
                         {'operation_id': str(uuid4()), 'base_version': 2, 'motivo': 'Cierre histórico autorizado'}, format='json')
        closure = FinancialPeriodClosure.objects.get(period_id=period['id'])
        self.reauthenticate_recently()
        response = self.client.post(self.period_url() + f"{period['id']}/reopen/",
                                    {'operation_id': str(uuid4()), 'base_version': 3, 'motivo': 'Reapertura versionada de prueba'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual((response.json()['data']['status'], response.json()['data']['version']), ('OPEN', 4))
        closure.refresh_from_db()
        self.assertEqual(closure.summary['status'], 'CLOSED')
        self.assertTrue(Auditoria.objects.filter(resource_id=period['id'], action='REOPEN', after_version=4).exists())

    def test_adjustment_preserves_original_payments_closure_and_rounds_half_up(self):
        fact = self.make_fact(kind='DEATH', effective_date=date(2026, 10, 10))
        original = self.post_entry(self.payload(fecha_hecho='2026-10-10', importe_mxn=10.00,
                                               estado_pago='PAID', fecha_pago='2026-10-12',
                                               productive_fact_id=str(fact.pk)))
        period = FinancialPeriod.objects.get(pk=original['period_id'])
        self.client.post(self.period_url() + f"{period.pk}/prepare/",
                         {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Preparación para ajuste compensatorio'}, format='json')
        self.reauthenticate_recently()
        self.client.post(self.period_url() + f"{period.pk}/close/",
                         {'operation_id': str(uuid4()), 'base_version': 2, 'motivo': 'Cierre que conserva el hecho original'}, format='json')
        original_before = FinancialEntry.objects.get(pk=original['id'])
        payment_before = list(FinancialPayment.objects.filter(entry_id=original['id']).values_list('id', 'importe_mxn'))
        closure_before = FinancialPeriodClosure.objects.get(period=period)
        fact.annulled = True
        fact.save(update_fields=('annulled',))
        productive_fact_id = str(fact.pk)
        unrelated = self.make_fact(kind='DEATH', effective_date=date(2026, 10, 10), annulled=True)
        bad = self.client.post(self.url + f"{original['id']}/adjustments/", {
            'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Compensación por anulación productiva',
            'productive_fact_annulled': True, 'productive_fact_id': str(unrelated.pk),
        }, format='json')
        self.assertEqual(bad.status_code, 400, bad.content)
        response = self.client.post(self.url + f"{original['id']}/adjustments/", {
            'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Compensación por anulación productiva', 'importe_mxn': 1.005,
            'productive_fact_annulled': True, 'productive_fact_id': productive_fact_id,
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        adjustment = response.json()['data']
        self.assertEqual(adjustment['importe_mxn'], '1.01')
        self.assertEqual(adjustment['adjusts_entry_id'], original['id'])
        self.assertIs(adjustment['productive_fact_annulled'], True)
        self.assertEqual(adjustment['productive_fact_id'], productive_fact_id)
        self.assertNotEqual(adjustment['period_id'], str(period.pk))
        original_after = FinancialEntry.objects.get(pk=original['id'])
        self.assertEqual((original_after.importe_mxn, original_after.version),
                         (original_before.importe_mxn, original_before.version))
        self.assertEqual(list(FinancialPayment.objects.filter(entry_id=original['id']).values_list('id', 'importe_mxn')),
                         payment_before)
        closure_before.refresh_from_db()
        self.assertEqual(closure_before.summary['status'], 'CLOSED')
        audit = Auditoria.objects.get(resource_id=adjustment['id'], action='CREATE')
        self.assertEqual(audit.reason, 'Compensación por anulación productiva')
        changes = {change['field']: change for change in audit.changes}
        self.assertEqual(changes['adjusts_entry_id']['after'], original['id'])
