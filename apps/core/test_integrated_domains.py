"""Contratos públicos y pruebas PostgreSQL de las siete entregas integradas."""
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from uuid import uuid4, UUID
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from itertools import count

from django.contrib.auth import get_user_model
from django.db import connections, transaction, IntegrityError
from django.test import SimpleTestCase, TestCase, TransactionTestCase
from django.test.utils import CaptureQueriesContext
from django.db import connection
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.credentials import ProfessionalAccreditation
from apps.animals.models import Animal, EstanciaAnimal, FolioEstancia
from apps.animals.domain_models import Parentage, AnimalFact
from apps.animals.domain_models import AnimalCatalogValue
from apps.ranches.models import Ranch, Vinculo, RanchOwnerInvitation
from apps.ranches.services import OWNER_PERMISSIONS
from apps.reproduction.reservation_models import BirthReservation
from apps.reproduction.reservations import reserve, heartbeat
from apps.core.exceptions import StateConflict
from apps.health.models import HealthApplication, WithdrawalAcknowledgement
from apps.nutrition.models import FormulaEvaluation, IngredientVersion


class IntegratedContractTests(SimpleTestCase):
    def test_documented_routes_resolve_and_require_authentication(self):
        ranch, animal, resource = uuid4(), uuid4(), uuid4()
        routes = [
            f'ranches/{ranch}/animals/', f'ranches/{ranch}/animals/{animal}/',
            f'ranches/{ranch}/animals/{animal}/genealogy/', f'ranches/{ranch}/inventory/',
            f'ranches/{ranch}/animals/{animal}/birth-reservations/',
            f'ranches/{ranch}/animals/{animal}/birth-reservations/{resource}/heartbeat/',
            f'ranches/{ranch}/animals/{animal}/treatments/', f'ranches/{ranch}/alerts/',
            f'ranches/{ranch}/ingredients/', f'ranches/{ranch}/formulas/',
            f'ranches/{ranch}/formula-evaluations/', f'ranches/{ranch}/weanings/',
        ]
        for route in routes:
            with self.subTest(route=route):
                path = '/api/v1/' + route
                self.assertIsNotNone(resolve(path).func)
                self.assertIn(APIClient().get(path).status_code, (401, 403))

    def test_offspring_rejects_unknown_fields_and_non_uuid_client_ref(self):
        from apps.reproduction.serializers import OffspringInput
        data = {'client_ref': str(uuid4()), 'folio': 'CR-1', 'sexo': 'FEMALE', 'raza_codigo': 'QA', 'color_codigo': 'QA',
                'condicion_nacimiento': 'LIVE', 'padre': {'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Sin registro paterno'}}
        self.assertTrue(OffspringInput(data=data).is_valid())
        self.assertFalse(OffspringInput(data={**data, 'force_complete': True}).is_valid())
        self.assertFalse(OffspringInput(data={**data, 'client_ref': 123}).is_valid())

    def test_evaluation_requires_explicit_revisions_and_operation_identity(self):
        from apps.nutrition.serializers import EvaluationInput
        data = {'operation_id': str(uuid4()), 'formula_id': str(uuid4()), 'formula_version': 1,
                'perfil_id': str(uuid4()), 'perfil_version': 1}
        self.assertTrue(EvaluationInput(data=data).is_valid())
        for field, invalid in [('formula_version', True), ('perfil_version', '1'), ('formula_id', str(UUID(int=0)))]:
            self.assertFalse(EvaluationInput(data={**data, field: invalid}).is_valid())

    def test_formula_rejects_partial_profile_reference(self):
        from apps.nutrition.serializers import FormulaInput
        data = {'operation_id': str(uuid4()), 'nombre': 'Fórmula QA', 'base': 'TCO',
                'ingredientes': [{'ingrediente_id': str(uuid4()), 'version': 1, 'fraccion': 1}], 'perfil_id': str(uuid4())}
        self.assertFalse(FormulaInput(data=data).is_valid())

    def test_profile_rejects_missing_or_inverted_required_limits(self):
        from apps.nutrition.serializers import LimitInput
        common = {'nutriente_codigo': 'PROTEINA', 'unidad': 'g/kg', 'base': 'DM'}
        self.assertFalse(LimitInput(data=common).is_valid())
        self.assertFalse(LimitInput(data={**common, 'minimo': 200, 'maximo': 100}).is_valid())

    def test_external_exit_requires_one_version_for_each_animal(self):
        from apps.health.serializers import ExternalExitInput
        animal = str(uuid4())
        data = {'operation_id': str(uuid4()), 'fecha_efectiva': '2026-11-15', 'responsable_id': str(uuid4()),
                'animal_ids': [animal], 'versiones_origen': [{'animal_id': animal, 'version': 1}], 'tipo': 'DONATION'}
        self.assertTrue(ExternalExitInput(data=data).is_valid())
        self.assertFalse(ExternalExitInput(data={**data, 'versiones_origen': []}).is_valid())
        self.assertFalse(ExternalExitInput(data={**data, 'versiones_origen': {animal: 1}}).is_valid())

    def test_weaning_cannot_invent_missing_weight(self):
        from apps.animals.weaning import WeaningChild
        data = {'animal_id': str(uuid4()), 'version': 1}
        self.assertFalse(WeaningChild(data=data).is_valid())
        self.assertTrue(WeaningChild(data={**data, 'sin_peso_motivo': 'No hubo medición disponible'}).is_valid())

    def test_treatment_numbers_are_strict_and_unknown_is_not_zero(self):
        from apps.health.serializers import TreatmentInput
        data = {'operation_id': str(uuid4()), 'fecha_efectiva': '2026-11-15', 'responsable_id': str(uuid4()),
                'producto_id': str(uuid4()), 'producto_version': 1, 'cantidad': 2.5, 'unidad': 'mL',
                'via': 'IM', 'motivo': 'Aplicación documentada de ensayo'}
        parsed = TreatmentInput(data=data)
        self.assertTrue(parsed.is_valid(), parsed.errors)
        self.assertNotIn('retiro_carne_dias', parsed.validated_data)
        self.assertFalse(TreatmentInput(data={**data, 'cantidad': '2.5'}).is_valid())
        self.assertFalse(TreatmentInput(data={**data, 'retiro_carne_dias': False}).is_valid())


_owner_numbers = count(100)


def seed_owner(*, phone=None):
    user = get_user_model().objects.create_user(nombre='Dueño QA', phone=phone or f'+1202555{next(_owner_numbers):04d}', phone_verified=True)
    ranch = Ranch.objects.create(name='Rancho QA', country='MX', state='Jalisco', municipality='QA', locality='QA',
        descriptive_location='Predio sintético de pruebas', official_owner=user)
    Vinculo.objects.create(user=user, ranch=ranch, scope_type='RANCH', profile='OWNER', status='ACTIVE',
        permissions=OWNER_PERMISSIONS, valid_from=timezone.now() - timedelta(days=365))
    return user, ranch


def seed_animal(owner, ranch, folio='QA-1', entry=None, birth=None):
    entry = entry or date(2026, 10, 1)
    animal = Animal.objects.create(sex='FEMALE', breed_code='PELIBUEY', color_code='BLANCO',
        registered_at=timezone.now(), birth_date=birth or date(2024, 1, 1), registry_status='PROVISIONAL')
    stay = EstanciaAnimal.objects.create(animal=animal, ranch=ranch, custodian=owner, entry_date=entry, entry_reason='PURCHASE')
    FolioEstancia.objects.create(estancia=stay, ranch=ranch, folio=folio, folio_normalizado=folio,
        valid_from=datetime.combine(entry, datetime.min.time(), dt_timezone.utc))
    return animal, stay


class IntegratedDatabaseTests(TestCase):
    def setUp(self):
        self.owner, self.ranch = seed_owner()
        AnimalCatalogValue.objects.create(kind='BREED', code='PELIBUEY', version='1.0', label='Raza sintética QA')
        AnimalCatalogValue.objects.create(kind='COLOR', code='BLANCO', version='1.0', label='Color sintético QA')
        self.animal, self.stay = seed_animal(self.owner, self.ranch)
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.root = f'/api/v1/ranches/{self.ranch.pk}'
        self.animal_root = f'{self.root}/animals/{self.animal.pk}'

    def post(self, url, data, expected=201, client=None):
        data = {'operation_id': str(uuid4()), **data}
        response = (client or self.client).post(url, data, format='json')
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()['data']

    def vet(self):
        vet = get_user_model().objects.create_user(nombre='Veterinario QA', phone='+12025550142', phone_verified=True)
        Vinculo.objects.create(user=vet, ranch=self.ranch, scope_type='RANCH', profile='PRIVATE_VET', status='ACTIVE',
            permissions=[p.value for p in PROFILE_CATALOG['1.0']['PRIVATE_VET'].max_permissions], valid_from=timezone.now() - timedelta(days=1))
        ProfessionalAccreditation.objects.create(user=vet, ranch=self.ranch, reference='Verificación sintética QA',
            verified_by=self.owner, valid_from=timezone.now() - timedelta(days=1))
        client = APIClient()
        authenticate_client(client, vet)
        return vet, client

    def test_worker_invitation_is_durable_and_registration_does_not_accept(self):
        worker = get_user_model().objects.create_user(nombre='Trabajador QA', phone='+12025550143')
        invitation = self.post(f'{self.root}/invitations/', {'telefono': worker.phone, 'profile': 'WORKER', 'permissions': ['animal.read']})
        client = APIClient()
        authenticate_client(client, worker)
        self.assertEqual(client.get('/api/v1/invitations/').status_code, 403)
        worker.phone_verified = True
        worker.save(update_fields=['phone_verified'])
        self.assertEqual(len(client.get('/api/v1/invitations/').json()['data']), 1)
        self.assertFalse(Vinculo.objects.filter(user=worker, ranch=self.ranch).exists())
        self.post(f'/api/v1/invitations/{invitation["id"]}/accept/', {'base_version': 1}, expected=200, client=client)
        self.assertEqual(Vinculo.objects.get(user=worker, ranch=self.ranch).profile, 'WORKER')
        self.assertIsNotNone(RanchOwnerInvitation.objects.get(pk=invitation['id']).accepted_link_id)

    def test_invitation_cannot_exceed_target_profile(self):
        response = self.client.post(f'{self.root}/invitations/', {'operation_id': str(uuid4()),
            'telefono': '+12025550143', 'profile': 'WORKER', 'permissions': ['nutrition.validate']}, format='json')
        self.assertEqual(response.status_code, 403)
        self.assertEqual(RanchOwnerInvitation.objects.count(), 0)

    def test_parentage_is_persisted_and_self_parent_rolls_back(self):
        child, stay = seed_animal(self.owner, self.ranch, 'CHILD', birth=date(2026, 10, 1))
        data = {'base_version': 1, 'motivo': 'Completar filiación documentada', 'values': {
            'madre': {'tipo': 'INTERNAL', 'animal_id': str(self.animal.pk), 'certeza': 'DOCUMENTED'}}}
        self.post(f'{self.root}/animals/{child.pk}/completions/', data, expected=200)
        self.assertEqual(Parentage.objects.get(animal=child, role='MOTHER').parent_id, self.animal.pk)
        response = self.client.post(f'{self.animal_root}/completions/', {'operation_id': str(uuid4()), 'base_version': 1,
            'motivo': 'Referencia inválida del ensayo', 'values': {'madre': {'tipo': 'INTERNAL', 'animal_id': str(self.animal.pk), 'certeza': 'DECLARED'}}}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Parentage.objects.filter(animal=self.animal).exists())

    def test_genealogy_does_not_traverse_private_foreign_ancestors(self):
        foreign_owner, foreign_ranch = seed_owner()
        parent, _ = seed_animal(foreign_owner, foreign_ranch, 'PRIVATE-PARENT', birth=date(2020, 1, 1))
        grandparent, _ = seed_animal(foreign_owner, foreign_ranch, 'PRIVATE-GRANDPARENT', birth=date(2017, 1, 1))
        Parentage.objects.create(animal=self.animal, ranch=self.ranch, role='MOTHER', kind='INTERNAL', parent=parent, certainty='DECLARED')
        Parentage.objects.create(animal=parent, ranch=foreign_ranch, role='MOTHER', kind='INTERNAL', parent=grandparent, certainty='DECLARED')
        response = self.client.get(f'{self.animal_root}/genealogy/')
        self.assertEqual(response.status_code, 200)
        result = response.json()['data']
        self.assertEqual(result['nodos'], [{'id': str(parent.pk), 'accesible': False}])
        self.assertNotIn(str(grandparent.pk), str(result))

    def test_reservation_survives_service_instances_and_device_isolation(self):
        first = reserve(self.owner, self.ranch.pk, self.animal.pk, UUID(int=4, version=4))
        with self.assertRaises(StateConflict):
            reserve(self.owner, self.ranch.pk, self.animal.pk, UUID(int=5, version=4))
        self.assertEqual(BirthReservation.objects.get().pk, UUID(first['id']))
        expired = timezone.now() + timedelta(seconds=31)
        with patch('apps.reproduction.reservations.timezone.now', return_value=expired):
            with self.assertRaises(StateConflict):
                heartbeat(self.owner, self.ranch.pk, self.animal.pk, first['id'], UUID(int=4, version=4))
            replacement = reserve(self.owner, self.ranch.pk, self.animal.pk, UUID(int=5, version=4))
        self.assertNotEqual(first['id'], replacement['id'])

    def test_birth_endpoint_consumes_reservation_once_and_records_genealogy(self):
        reservation = self.client.post(f'{self.animal_root}/birth-reservations/', {}, format='json').json()['data']
        data = {'operation_id': str(uuid4()), 'madre_id': str(self.animal.pk), 'fecha_efectiva': '2026-11-15',
            'responsable_id': str(self.owner.public_id), 'reservation_id': reservation['id'],
            'motivo_sin_gestacion': 'Regularización histórica de ensayo', 'crias': [{
                'client_ref': str(uuid4()), 'folio': 'NEW-1', 'sexo': 'FEMALE', 'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO',
                'condicion_nacimiento': 'LIVE', 'peso_nacimiento_kg': 3.5,
                'padre': {'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Sin información paterna disponible'}}]}
        first = self.post(f'{self.root}/births/', data)
        replay = self.post(f'{self.root}/births/', data)
        self.assertEqual(first, replay)
        self.assertEqual(BirthReservation.objects.get(pk=reservation['id']).status, 'CONSUMED')
        child = first['client_refs'][0]['animal_id']
        self.assertEqual(Parentage.objects.get(animal_id=child, role='MOTHER').parent_id, self.animal.pk)

    def test_failed_birth_returns_reservation_to_active(self):
        from apps.reproduction.services import create_birth_atomic
        device = uuid4()
        reservation = reserve(self.owner, self.ranch.pk, self.animal.pk, device)
        payload = {'effective_date': '2026-11-15', 'responsible': self.owner, 'offspring': [{
            'client_ref': str(uuid4()), 'folio': 'ROLLBACK-1', 'sex': 'FEMALE', 'breed_code': 'PELIBUEY',
            'birth_condition': 'LIVE', 'birth_weight': '3.5'}]}
        with patch('apps.reproduction.services.FolioEstancia.objects.create', side_effect=RuntimeError('fallo simulado')):
            with self.assertRaises(RuntimeError):
                create_birth_atomic(author=self.owner, device_id=device, ranch=self.ranch, mother=self.animal,
                    payload=payload, operation_id=uuid4(), reservation_id=reservation['id'])
        self.assertEqual(BirthReservation.objects.get(pk=reservation['id']).status, 'ACTIVE')
        self.assertFalse(Animal.objects.filter(nacimiento__birth__mother=self.animal).exists())

    def test_current_inventory_and_period_reconcile_from_real_facts(self):
        second, second_stay = seed_animal(self.owner, self.ranch, 'QA-2', entry=date(2026, 11, 2))
        AnimalFact.objects.create(animal=self.animal, stay=self.stay, kind='DEATH', effective_date=date(2026, 11, 10), responsible=self.owner)
        response = self.client.get(f'{self.root}/inventory/?fecha_corte=2026-11-15')
        self.assertEqual(response.status_code, 200, response.content)
        result = response.json()['data']
        self.assertEqual(result['vivos'], 1)
        self.assertEqual(result['animales'], [str(second.pk)])
        self.assertEqual((result['conciliacion']['inicio'], result['conciliacion']['entradas'], result['conciliacion']['muertes'], result['conciliacion']['final']), (1, 1, 1, 1))

    def test_inventory_query_count_does_not_grow_with_each_animal(self):
        with CaptureQueriesContext(connection) as initial:
            self.assertEqual(self.client.get(f'{self.root}/inventory/?fecha_corte=2026-11-15').status_code, 200)
        for index in range(10):
            seed_animal(self.owner, self.ranch, folio=f'BATCH-{index}')
        with CaptureQueriesContext(connection) as expanded:
            response = self.client.get(f'{self.root}/inventory/?fecha_corte=2026-11-15')
            self.assertEqual(response.status_code, 200)
        self.assertLessEqual(len(expanded), len(initial) + 2)
        self.assertEqual(response.json()['data']['vivos'], 11)

    def test_transfer_pending_keeps_animal_in_original_inventory(self):
        from apps.animals.movement_models import TransferProposal, TransferProposalMember
        other, destination = seed_owner()
        proposal = TransferProposal.objects.create(origin=self.ranch, destination=destination, status='PENDING_ACCEPTANCE',
            proposed_at=datetime(2026, 11, 14, 12, tzinfo=dt_timezone.utc), expires_at=datetime(2026, 11, 21, 12, tzinfo=dt_timezone.utc))
        TransferProposalMember.objects.create(proposal=proposal, animal=self.animal, origin_stay=self.stay, origin_resource_version=1)
        response = self.client.get(f'{self.root}/inventory/?fecha_corte=2026-11-15')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data']
        self.assertEqual(data['vivos'], 1)
        self.assertEqual(data['transferencia_pendiente'], [str(self.animal.pk)])

    def test_foreign_ranch_is_not_readable_by_uuid(self):
        outsider, foreign = seed_owner()
        response = self.client.get(f'/api/v1/ranches/{foreign.pk}/inventory/')
        self.assertEqual(response.status_code, 404)

    def test_treatment_alerts_are_uuid4_and_old_acknowledgement_cannot_exit(self):
        vet, client = self.vet()
        product = self.post('/api/v1/health-products/', {'nombre': 'Producto QA', 'tipo': 'MEDICATION', 'unidad': 'mL', 'via': 'IM'}, client=client)
        treatment = {'fecha_efectiva': '2026-11-15', 'responsable_id': str(vet.public_id), 'producto_id': product['id'], 'producto_version': 1,
            'cantidad': 1.5, 'unidad': 'mL', 'via': 'IM', 'motivo': 'Tratamiento documentado QA', 'retiro_carne_dias': 30}
        self.post(f'{self.animal_root}/treatments/', treatment, client=client)
        alerts = self.client.get(f'{self.root}/alerts/?animal_id={self.animal.pk}').json()['data']
        self.assertTrue(alerts)
        self.assertTrue(all(UUID(alert['alerta_id']).version == 4 for alert in alerts))
        self.post(f'{self.animal_root}/treatments/', {**treatment, 'fecha_efectiva': '2026-11-16'}, client=client)
        response = self.client.post(f'{self.root}/external-exits/', {'operation_id': str(uuid4()), 'animal_ids': [str(self.animal.pk)],
            'versiones_origen': [{'animal_id': str(self.animal.pk), 'version': self.animal.version}],
            'fecha_efectiva': '2026-11-29', 'responsable_id': str(self.owner.public_id), 'tipo': 'EXTERNAL_SALE',
            'motivo': 'Venta factual documentada QA', 'alertas_reconocidas': [{'alerta_id': x['alerta_id'], 'version': x['version']} for x in alerts]}, format='json')
        self.assertEqual(response.status_code, 400, response.content)
        self.stay.refresh_from_db()
        self.assertEqual(self.stay.status, 'OPEN')
        self.assertEqual(WithdrawalAcknowledgement.objects.count(), 0)

    def test_health_product_catalog_excludes_superseded_revisions(self):
        _, client = self.vet()
        url = '/api/v1/health-products/'
        product = self.post(url, {'nombre': 'Producto QA', 'tipo': 'MEDICATION', 'unidad': 'mL', 'via': 'IM'}, client=client)
        response = client.patch(f'{url}{product["id"]}/', {
            'operation_id': str(uuid4()), 'base_version': product['version'], 'activo': False,
        }, format='json')
        self.assertEqual(response.status_code, 200, response.content)

        active = self.client.get(url)
        inactive = self.client.get(url, {'status': 'INACTIVE'})
        self.assertEqual(active.status_code, 200, active.content)
        self.assertEqual(inactive.status_code, 200, inactive.content)
        self.assertEqual(active.json()['data'], [])
        self.assertEqual([(row['id'], row['version']) for row in inactive.json()['data']], [(product['id'], 2)])

    def test_ingredient_status_filters_versions_within_authorized_ranch(self):
        other_owner, other_ranch = seed_owner()
        for ranch in (self.ranch, other_ranch):
            for active in (True, False):
                IngredientVersion.objects.create(ranch=ranch, name='Ingrediente QA', active=active,
                    purchase_unit='kg', kg_per_unit=1, source='Ensayo sintético', source_date=date(2026, 11, 1))
        for status, active in (('ACTIVE', True), ('INACTIVE', False)):
            with self.subTest(status=status):
                response = self.client.get(f'{self.root}/ingredients/', {'status': status, 'nombre': 'QA'})
                self.assertEqual(response.status_code, 200, response.content)
                result = response.json()
                expected = IngredientVersion.objects.get(ranch=self.ranch, active=active)
                self.assertEqual([row['id'] for row in result['data']], [str(expected.identity)])
                self.assertIs(result['data'][0]['activo'], active)
                self.assertEqual(result['meta']['pagination']['total_items'], 1)
        response = self.client.get(f'{self.root}/ingredients/')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['meta']['pagination']['total_items'], 2)
        self.assertEqual(self.client.get(f'{self.root}/ingredients/', {'status': 'UNKNOWN'}).status_code, 400)

    def test_nutrition_uses_exact_versions_and_persists_arithmetic_without_approval(self):
        vet, client = self.vet()
        ingredients = []
        for name, protein, energy, price in [('A', 100, 10, 6), ('B', 200, 12, 10), ('C', 150, 11, 8)]:
            ingredients.append(self.post(f'{self.root}/ingredients/', {'nombre': 'Ingrediente ' + name,
                'unidad_compra': 'kg', 'kg_por_unidad': 1, 'precio_mxn_kg_tco': price, 'fraccion_ms': 0.9,
                'analisis': [{'nutriente_codigo': 'PROTEINA', 'valor': protein, 'unidad': 'g/kg', 'base': 'DM'},
                             {'nutriente_codigo': 'ENERGIA', 'valor': energy, 'unidad': 'MJ/kg', 'base': 'DM'}],
                'fuente': 'Ejemplo sintético del SRS', 'fecha_fuente': '2026-11-01'}))
        profile = self.post(f'{self.root}/nutrition-profiles/', {'nombre': 'Perfil QA', 'especie': 'OVINO', 'categoria': 'QA',
            'situacion_fisiologica': 'QA', 'fuente': 'Ejemplo sintético del SRS', 'vigencia_desde': '2026-11-01',
            'limites': [{'nutriente_codigo': 'PROTEINA', 'unidad': 'g/kg', 'base': 'DM', 'minimo': 130, 'maximo': 160},
                        {'nutriente_codigo': 'ENERGIA', 'unidad': 'MJ/kg', 'base': 'DM', 'minimo': 10.5, 'maximo': 11.5}]}, client=client)
        formula = self.post(f'{self.root}/formulas/', {'nombre': 'Fórmula AB', 'base': 'TCO', 'ingredientes': [
            {'ingrediente_id': ingredients[0]['id'], 'version': 1, 'fraccion': 0.6},
            {'ingrediente_id': ingredients[1]['id'], 'version': 1, 'fraccion': 0.4}]})
        evaluation = self.post(f'{self.root}/formula-evaluations/', {'formula_id': formula['id'], 'formula_version': 1,
            'perfil_id': profile['id'], 'perfil_version': 1})
        self.assertAlmostEqual(evaluation['composicion']['nutrientes']['PROTEINA'], 140)
        self.assertAlmostEqual(evaluation['composicion']['costo_mxn_kg_tco'], 7.6)
        self.assertFalse(evaluation['aprobacion_profesional'])
        self.assertEqual(FormulaEvaluation.objects.count(), 1)
        self.assertEqual(IngredientVersion.objects.count(), 3)


class ReservationDatabaseConcurrencyTests(TransactionTestCase):
    def test_two_connections_cannot_hold_the_same_mother(self):
        owner, ranch = seed_owner()
        animal, stay = seed_animal(owner, ranch)
        barrier = Barrier(2)
        def attempt(_):
            try:
                barrier.wait(timeout=10)
                try:
                    reserve(owner, ranch.pk, animal.pk, uuid4())
                    return 'reserved'
                except StateConflict:
                    return 'conflict'
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as executor:
            outcomes = list(executor.map(attempt, range(2)))
        self.assertEqual(sorted(outcomes), ['conflict', 'reserved'])
        self.assertEqual(BirthReservation.objects.filter(status='ACTIVE').count(), 1)
