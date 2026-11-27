import uuid
from copy import deepcopy
from unittest.mock import patch

from django.db import IntegrityError
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from apps.accounts.models import User
from .models import Animal, CriaParto, EstanciaAnimal, Faltante, FolioEstancia, Gestacion, Medicion, Operacion, Parto, Ranch
from apps.reproduction.services import IdempotencyConflictError, PersistenceError, StateConflictError, ValidationError, create_birth_atomic


class BirthTransactionTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="birth-owner")
        self.worker = User.objects.create_user(username="birth-worker")
        self.ranch = Ranch.objects.create(
            name="Rancho QA A",
            country="México",
            state="Jalisco",
            municipality="Municipio QA",
            locality="Localidad A",
            descriptive_location="Instalación ficticia A",
            timezone="America/Mexico_City",
            official_owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )
        self.mother = Animal.objects.create(
            sex="FEMALE",
            breed_code="PELIBUEY",
            breed_catalog_version="1.0",
            color_code="BLANCO",
            color_catalog_version="1.0",
            registry_status="PROVISIONAL",
            registered_at="2026-11-10T18:00:00Z",
            birth_date="2024-01-01",
            created_by=self.worker,
            updated_by=self.worker,
        )
        EstanciaAnimal.objects.create(
            id=uuid.UUID("00000000-0000-4000-8000-000000016001"),
            animal=self.mother,
            ranch=self.ranch,
            entry_date="2026-10-01",
            entry_reason="COMPRA",
            custodian=self.worker,
            status="OPEN",
            created_by=self.worker,
            updated_by=self.worker,
        )
        FolioEstancia.objects.create(
            estancia=EstanciaAnimal.objects.get(animal=self.mother),
            ranch=self.ranch,
            folio="QA-MADRE-001",
            folio_normalizado="QA-MADRE-001",
            valid_from=timezone.now(),
            status="EFFECTIVE",
            created_by=self.worker,
            updated_by=self.worker,
        )
        self.operation_id = uuid.UUID("00000000-0000-4000-8000-000000006005")
        self.device_id = uuid.UUID("00000000-0000-4000-8000-000000006099")

    def payload(self):
        return {
            "mother_id": str(self.mother.id),
            "ranch_id": str(self.ranch.id),
            "effective_date": "2026-11-10",
            "effective_time": "18:00:00Z",
            "registration_kind": "HISTORICAL",
            "evidence_pending": True,
            "reason": "Gestación previa no documentada en el ensayo",
            "responsible": self.worker,
            "custodian": self.worker,
            "offspring": [
                {"client_ref": "00000000-0000-4000-8000-000000006006", "folio": "QA-CRIA-001", "sex": "FEMALE", "breed_code": "PELIBUEY", "color_code": "BLANCO", "birth_condition": "LIVE", "birth_weight": "3.50"},
                {"client_ref": "00000000-0000-4000-8000-000000006007", "folio": "QA-CRIA-002", "sex": "MALE", "breed_code": "PELIBUEY", "color_code": "BLANCO", "birth_condition": "LIVE", "birth_weight": "3.80"},
            ],
        }

    def test_twenty_retries_return_one_birth_two_children_and_one_result(self):
        payload = self.payload()
        first_birth_id = None
        first_version = None

        for _ in range(20):
            birth_id, version, operation = create_birth_atomic(
                author=self.worker,
                device_id=self.device_id,
                ranch=self.ranch,
                mother=self.mother,
                payload=payload,
                operation_id=self.operation_id,
                base_version=1,
            )
            if first_birth_id is None:
                first_birth_id = birth_id
                first_version = version
            self.assertEqual(birth_id, first_birth_id)
            self.assertEqual(version, first_version)
            self.assertEqual(operation.operation_id, self.operation_id)

        self.assertEqual(Parto.objects.count(), 1)
        self.assertEqual(CriaParto.objects.count(), 2)
        self.assertEqual(Animal.objects.count(), 3)
        self.assertEqual(EstanciaAnimal.objects.count(), 3)
        self.assertEqual(FolioEstancia.objects.count(), 3)
        self.assertEqual(Medicion.objects.filter(type="WEIGHT").count(), 2)
        self.assertEqual(Operacion.objects.count(), 1)

        operation = Operacion.objects.get()
        self.assertEqual(operation.operation_id, self.operation_id)
        self.assertEqual(operation.operation_id, self.operation_id)

    def test_invalid_effective_time_is_rejected_without_writes(self):
        for invalid in (True, 1800, [], "18:00", "18:00:00", "25:00", "18:00:99", "18"):
            payload = self.payload()
            payload["effective_time"] = invalid
            with self.assertRaises(ValidationError):
                create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.uuid4())
        self.assertEqual(Parto.objects.count(), 0)

    def test_registry_status_is_calculated_by_server(self):
        payload = self.payload()
        payload["offspring"][1]["sex"] = "UNKNOWN"
        payload["offspring"][1]["registry_status"] = "COMPLETE"
        birth_id, _, _ = create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.UUID("00000000-0000-4000-8000-000000006022"))
        unknown_child = CriaParto.objects.filter(birth_id=birth_id).get(animal__sex="UNKNOWN").animal
        self.assertEqual(unknown_child.registry_status, "PROVISIONAL")

        payload = self.payload()
        payload["offspring"][0]["folio"] = "QA-STATUS-001"
        payload["offspring"][1]["folio"] = "QA-STATUS-002"
        payload["offspring"][0]["client_ref"] = "00000000-0000-4000-8000-000000006024"
        payload["offspring"][1]["client_ref"] = "00000000-0000-4000-8000-000000006025"
        payload["offspring"][0]["registry_status"] = "COMPLETE"
        payload["offspring"][1]["registry_status"] = "COMPLETE"
        birth_id, _, _ = create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.UUID("00000000-0000-4000-8000-000000006023"))
        for child in CriaParto.objects.filter(birth_id=birth_id):
            self.assertEqual(child.animal.registry_status, "EVIDENCE_PENDING")

    def test_zero_weight_second_child_rolls_back_entire_birth(self):
        payload = self.payload()
        payload["offspring"][1]["birth_weight"] = "0"

        with self.assertRaises(ValidationError):
            create_birth_atomic(
                author=self.worker,
                device_id=self.device_id,
                ranch=self.ranch,
                mother=self.mother,
                payload=payload,
                operation_id=uuid.UUID("00000000-0000-4000-8000-000000006008"),
                base_version=1,
            )

        self.assertEqual(Parto.objects.count(), 0)
        self.assertEqual(CriaParto.objects.count(), 0)
        self.assertEqual(Animal.objects.count(), 1)
        self.assertEqual(EstanciaAnimal.objects.count(), 1)
        self.assertEqual(FolioEstancia.objects.count(), 1)
        self.assertEqual(Medicion.objects.count(), 0)
        self.assertEqual(EstanciaAnimal.objects.count(), 1)
        self.assertEqual(Operacion.objects.count(), 0)

    def test_same_operation_isolated_by_account_and_complete_intent(self):
        payload = self.payload()
        first_birth_id, _, first_operation = create_birth_atomic(
            author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother,
            payload=payload, operation_id=self.operation_id,
        )
        retried_birth_id, _, retried_operation = create_birth_atomic(
            author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother,
            payload=payload, operation_id=self.operation_id,
        )
        self.assertEqual(retried_birth_id, first_birth_id)
        self.assertEqual(retried_operation.pk, first_operation.pk)

        changed_payload = deepcopy(payload)
        changed_payload["offspring"][0]["birth_weight"] = "4.00"
        with self.assertRaises(IdempotencyConflictError):
            create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=changed_payload, operation_id=self.operation_id)

        another_ranch = Ranch.objects.create(name="Rancho otra cuenta", country="México", state="Jalisco", municipality="Municipio QA", locality="Localidad B", descriptive_location="Instalación B", timezone="America/Mexico_City", official_owner=self.owner, created_by=self.owner, updated_by=self.owner)
        with self.assertRaises(IdempotencyConflictError):
            create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=another_ranch, mother=self.mother, payload=payload, operation_id=self.operation_id)

        other_payload = deepcopy(payload)
        other_payload["offspring"][0]["folio"] = "OTHER-A-001"
        other_payload["offspring"][1]["folio"] = "OTHER-A-002"
        other_payload["offspring"][0]["client_ref"] = "00000000-0000-4000-8000-000000006019"
        other_payload["offspring"][1]["client_ref"] = "00000000-0000-4000-8000-000000006020"
        other_account_birth_id, _, other_operation = create_birth_atomic(
            author=self.owner, device_id=self.device_id, ranch=self.ranch, mother=self.mother,
            payload=other_payload, operation_id=self.operation_id,
        )
        self.assertNotEqual(other_account_birth_id, first_birth_id)
        self.assertEqual(Operacion.objects.filter(author=self.owner, operation_id=self.operation_id).count(), 1)

    def test_changed_payload_for_same_operation_is_idempotency_conflict(self):
        payload = self.payload()
        create_birth_atomic(
            author=self.worker,
            device_id=self.device_id,
            ranch=self.ranch,
            mother=self.mother,
            payload=payload,
            operation_id=self.operation_id,
            base_version=1,
        )

        payload["offspring"][0]["birth_weight"] = "4.00"
        with self.assertRaises(IdempotencyConflictError):
            create_birth_atomic(
                author=self.worker,
                device_id=self.device_id,
                ranch=self.ranch,
                mother=self.mother,
                payload=payload,
                operation_id=self.operation_id,
                base_version=1,
            )

        self.assertEqual(Parto.objects.count(), 1)
        self.assertEqual(CriaParto.objects.count(), 2)
        self.assertEqual(Medicion.objects.filter(value="3.50").count(), 1)
        self.assertEqual(Medicion.objects.filter(value="3.80").count(), 1)
        self.assertEqual(Medicion.objects.filter(value="4.00").count(), 0)

    def test_persistence_failure_after_first_child_rolls_back_everything(self):
        payload = self.payload()
        original_create = Medicion.objects.create
        calls = 0

        def fail_on_second_measurement(*args, **kwargs):
            nonlocal calls
            calls += 1
            if calls == 2:
                raise IntegrityError("synthetic persistence failure")
            return original_create(*args, **kwargs)

        with patch.object(Medicion.objects, "create", side_effect=fail_on_second_measurement):
            with self.assertRaises(PersistenceError):
                create_birth_atomic(
                    author=self.worker,
                    device_id=self.device_id,
                    ranch=self.ranch,
                    mother=self.mother,
                    payload=payload,
                    operation_id=uuid.UUID("00000000-0000-4000-8000-000000006009"),
                    base_version=1,
                )

        self.assertEqual(Parto.objects.count(), 0)
        self.assertEqual(Animal.objects.count(), 1)
        self.assertEqual(CriaParto.objects.count(), 0)
        self.assertEqual(EstanciaAnimal.objects.count(), 1)
        self.assertEqual(FolioEstancia.objects.count(), 1)
        self.assertEqual(Medicion.objects.count(), 0)
        self.assertEqual(Operacion.objects.count(), 0)

    def test_pregnancy_must_match_mother_and_ranch(self):
        another_mother = Animal.objects.create(
            sex="FEMALE", breed_code="PELIBUEY", breed_catalog_version="1.0", color_code="BLANCO", color_catalog_version="1.0",
            registered_at="2026-11-10T18:00:00Z", created_by=self.worker, updated_by=self.worker,
        )
        wrong_pregnancy = Gestacion.objects.create(mother=another_mother, ranch=self.ranch, status="CONFIRMED", created_by=self.worker, updated_by=self.worker)
        payload = self.payload()
        payload["pregnancy_id"] = wrong_pregnancy.id
        with self.assertRaises(ValidationError):
            create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.UUID("00000000-0000-4000-8000-000000006014"))
        self.assertEqual(Parto.objects.count(), 0)
        self.assertEqual(Animal.objects.count(), 2)

        another_ranch = Ranch.objects.create(name="Rancho QA B", country="México", state="Jalisco", municipality="Municipio QA", locality="Localidad B", descriptive_location="Instalación ficticia B", timezone="America/Mexico_City", official_owner=self.owner, created_by=self.owner, updated_by=self.owner)
        wrong_ranch_pregnancy = Gestacion.objects.create(mother=self.mother, ranch=another_ranch, status="CONFIRMED", created_by=self.worker, updated_by=self.worker)
        payload["pregnancy_id"] = wrong_ranch_pregnancy.id
        with self.assertRaises(ValidationError):
            create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.UUID("00000000-0000-4000-8000-000000006015"))
        self.assertEqual(Parto.objects.count(), 0)

    def test_ended_by_loss_pregnancy_is_state_conflict_and_writes_nothing(self):
        pregnancy = Gestacion.objects.create(mother=self.mother, ranch=self.ranch, status="ENDED_BY_LOSS", created_by=self.worker, updated_by=self.worker)
        payload = self.payload()
        payload["pregnancy_id"] = pregnancy.id
        with self.assertRaises(StateConflictError):
            create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.UUID("00000000-0000-4000-8000-000000006017"))
        self.assertEqual(Parto.objects.count(), 0)
        self.assertEqual(CriaParto.objects.count(), 0)
        self.assertEqual(Animal.objects.count(), 1)
        self.assertEqual(Medicion.objects.count(), 0)
        self.assertEqual(Operacion.objects.filter(status="CONFIRMED").count(), 0)

    def test_live_child_without_weight_can_be_provisional_and_only_one_measurement_is_saved(self):
        payload = self.payload()
        payload["offspring"][1]["birth_weight"] = None
        payload["offspring"][1]["registry_status"] = "PROVISIONAL"
        payload["offspring"][1]["faltantes"] = [{"field": "birth_weight", "motivo": "No pudo pesarse", "responsable_id": str(self.owner.pk)}]

        birth_id, _, _ = create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.UUID("00000000-0000-4000-8000-000000006018"))
        self.assertEqual(CriaParto.objects.filter(birth_id=birth_id).count(), 2)
        self.assertEqual(Medicion.objects.filter(type="WEIGHT").count(), 1)
        provisional_animal = CriaParto.objects.filter(birth_id=birth_id).order_by("created_at").last().animal
        self.assertEqual(provisional_animal.registry_status, "PROVISIONAL")
        faltante = Faltante.objects.get(animal=provisional_animal)
        self.assertEqual(faltante.field, "birth_weight")
        self.assertEqual(faltante.status, "PENDING")
        self.assertEqual(faltante.responsable, self.owner)

    def test_missing_responsable_rejects_birth_without_writes(self):
        payload = self.payload()
        payload["offspring"][1]["birth_weight"] = None
        payload["offspring"][1]["faltantes"] = [{"field": "birth_weight", "motivo": "No pudo pesarse", "responsable_id": 999999}]

        with self.assertRaises(ValidationError):
            create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.UUID("00000000-0000-4000-8000-000000006026"))

        self.assertEqual(Parto.objects.count(), 0)
        self.assertEqual(CriaParto.objects.count(), 0)
        self.assertEqual(Animal.objects.count(), 1)
        self.assertEqual(EstanciaAnimal.objects.count(), 1)
        self.assertEqual(FolioEstancia.objects.count(), 1)
        self.assertEqual(Medicion.objects.count(), 0)
        self.assertEqual(Faltante.objects.count(), 0)

    def test_null_faltantes_with_provisional_flag_rejects_without_writes(self):
        payload = self.payload()
        payload["offspring"][1].pop("birth_weight")
        payload["offspring"][1]["provisional"] = True
        payload["offspring"][1]["faltantes"] = None

        with self.assertRaises(ValidationError):
            create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.UUID("00000000-0000-4000-8000-000000006021"))
        self.assertEqual(Parto.objects.count(), 0)
        self.assertEqual(CriaParto.objects.count(), 0)
        self.assertEqual(Medicion.objects.count(), 0)

    def test_invalid_second_child_weight_identifies_child_and_rolls_back(self):
        for index, value in enumerate(("0", "-1", "10000", "NaN", "Infinity", "12.345"), start=30):
            payload = self.payload()
            payload["offspring"][1]["birth_weight"] = value
            with self.assertRaises(ValidationError) as caught:
                create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.UUID(f"00000000-0000-4000-8000-{index:012d}"))
            detail_text = str(caught.exception.details)
            self.assertIn("cría 2", detail_text.lower())
            self.assertIn("QA-CRIA-002", detail_text)
            self.assertEqual(Parto.objects.count(), 0)
            self.assertEqual(CriaParto.objects.count(), 0)
            self.assertEqual(Medicion.objects.count(), 0)

    def test_compatible_pregnancy_is_admitted(self):
        pregnancy = Gestacion.objects.create(mother=self.mother, ranch=self.ranch, status="CONFIRMED", created_by=self.worker, updated_by=self.worker)
        payload = self.payload()
        payload["pregnancy_id"] = pregnancy.id
        birth_id, _, _ = create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.UUID("00000000-0000-4000-8000-000000006016"))
        self.assertEqual(Parto.objects.get(pk=birth_id).pregnancy_id, pregnancy.pk)

    def test_invalid_birth_weights_roll_back_without_partial_writes(self):
        for index, value in enumerate(("10000", "NaN", "Infinity", "12.345", True), start=20):
            payload = self.payload()
            payload["offspring"][1]["birth_weight"] = value
            with self.assertRaises(ValidationError):
                create_birth_atomic(author=self.worker, device_id=self.device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=uuid.UUID(f"00000000-0000-4000-8000-{index:012d}"))
            self.assertEqual(Parto.objects.count(), 0)
            self.assertEqual(Animal.objects.count(), 1)
            self.assertEqual(Medicion.objects.count(), 0)

    def test_confirmed_pregnancy_conflict_is_not_reported_as_folio_conflict(self):
        pregnancy = Gestacion.objects.create(
            mother=self.mother,
            ranch=self.ranch,
            status="CONFIRMED",
            created_by=self.worker,
            updated_by=self.worker,
        )
        payload = self.payload()
        payload["pregnancy_id"] = pregnancy.id
        create_birth_atomic(
            author=self.worker,
            device_id=self.device_id,
            ranch=self.ranch,
            mother=self.mother,
            payload=payload,
            operation_id=uuid.UUID("00000000-0000-4000-8000-000000006012"),
        )

        second_payload = self.payload()
        second_payload["pregnancy_id"] = pregnancy.id
        second_payload["offspring"][0]["folio"] = "OTHER-1"
        second_payload["offspring"][1]["folio"] = "OTHER-2"
        with self.assertRaises(StateConflictError):
            create_birth_atomic(
                author=self.worker,
                device_id=self.device_id,
                ranch=self.ranch,
                mother=self.mother,
                payload=second_payload,
                operation_id=uuid.UUID("00000000-0000-4000-8000-000000006013"),
            )


class ConcurrentBirthTransactionTests(TransactionTestCase):
    reset_sequences = True

    def setUp(self):
        self.owner = User.objects.create_user(username="concurrent-owner")
        self.worker = User.objects.create_user(username="concurrent-worker")
        self.ranch = Ranch.objects.create(
            name="Rancho concurrente",
            country="México",
            state="Jalisco",
            municipality="Municipio QA",
            locality="Localidad QA",
            descriptive_location="Instalación ficticia",
            timezone="America/Mexico_City",
            official_owner=self.owner,
            created_by=self.owner,
            updated_by=self.owner,
        )
        self.mother = Animal.objects.create(
            sex="FEMALE", breed_code="PELIBUEY", color_code="BLANCO",
            registered_at="2026-11-10T18:00:00Z", birth_date="2024-01-01",
            created_by=self.worker, updated_by=self.worker,
        )
        EstanciaAnimal.objects.create(
            animal=self.mother, ranch=self.ranch, entry_date="2026-10-01",
            entry_reason="COMPRA", custodian=self.worker, status="OPEN",
            created_by=self.worker, updated_by=self.worker,
        )

    def test_same_operation_concurrently_returns_same_result(self):
        from concurrent.futures import ThreadPoolExecutor
        from django.db import close_old_connections

        payload = {
            "mother_id": str(self.mother.id),
            "ranch_id": str(self.ranch.id),
            "effective_date": "2026-11-10",
            "responsible": self.worker,
            "custodian": self.worker,
            "offspring": [
                {"client_ref": "00000000-0000-4000-8000-000000006006", "folio": "CONCURRENT-1", "sex": "FEMALE", "breed_code": "PELIBUEY", "color_code": "BLANCO", "birth_condition": "LIVE", "birth_weight": "3.50"},
                {"client_ref": "00000000-0000-4000-8000-000000006007", "folio": "CONCURRENT-2", "sex": "MALE", "breed_code": "PELIBUEY", "color_code": "BLANCO", "birth_condition": "LIVE", "birth_weight": "3.80"},
            ],
        }
        operation_id = uuid.UUID("00000000-0000-4000-8000-000000006010")
        device_id = uuid.UUID("00000000-0000-4000-8000-000000006011")

        def submit():
            close_old_connections()
            try:
                return create_birth_atomic(author=self.worker, device_id=device_id, ranch=self.ranch, mother=self.mother, payload=payload, operation_id=operation_id)
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: submit(), range(2)))

        self.assertEqual(results[0][0], results[1][0])
        self.assertEqual(results[0][2].id, results[1][2].id)
        self.assertEqual(Parto.objects.count(), 1)
        self.assertEqual(CriaParto.objects.count(), 2)
