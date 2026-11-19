import uuid

from django.test import TestCase

from accounts.models import User
from .models import Animal, CriaParto, EstanciaAnimal, FolioEstancia, Medicion, Operacion, Parto, Ranch
from .services import IdempotencyConflictError, ValidationError, create_birth_atomic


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
        self.operation_id = uuid.UUID("00000000-0000-4000-8000-000000006005")
        self.device_id = uuid.UUID("00000000-0000-4000-8000-000000006099")

    def payload(self):
        return {
            "mother_id": str(self.mother.id),
            "ranch_id": str(self.ranch.id),
            "effective_date": "2026-11-10",
            "effective_time": "2026-11-10T18:00:00Z",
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
        self.assertEqual(EstanciaAnimal.objects.count(), 2)
        self.assertEqual(FolioEstancia.objects.count(), 2)
        self.assertEqual(Medicion.objects.filter(type="WEIGHT").count(), 2)
        self.assertEqual(Operacion.objects.count(), 1)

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
        self.assertEqual(EstanciaAnimal.objects.count(), 0)
        self.assertEqual(FolioEstancia.objects.count(), 0)
        self.assertEqual(Medicion.objects.count(), 0)
        self.assertEqual(Operacion.objects.count(), 0)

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
