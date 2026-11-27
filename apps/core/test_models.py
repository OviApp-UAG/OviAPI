import uuid
from concurrent.futures import ThreadPoolExecutor

from django.db import IntegrityError, transaction
from django.db import close_old_connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone

from apps.accounts.models import User
from .models import Animal, Corral, CriaParto, EstanciaAnimal, FolioEstancia, IdentificadorAnimal, Medicion, Ranch, Vinculo
from apps.reproduction.services import IdentifierConflictError, ValidationError, create_measurement, create_folio_for_stay, create_identifier


class FolioEstanciaTests(TestCase):
    def setUp(self):
        self.owner_a = User.objects.create_user(username="owner-a")
        self.owner_b = User.objects.create_user(username="owner-b")
        self.ranch_a = self._ranch("A", self.owner_a)
        self.ranch_b = self._ranch("B", self.owner_b)

    def _ranch(self, suffix, owner):
        return Ranch.objects.create(
            name=f"Rancho {suffix}",
            country="México",
            state="Jalisco",
            municipality="Municipio QA",
            locality=f"Localidad {suffix}",
            descriptive_location=f"Instalación ficticia {suffix}",
            timezone="America/Mexico_City",
            official_owner=owner,
            created_by=owner,
            updated_by=owner,
        )

    def _animal_and_stay(self, ranch):
        animal = Animal.objects.create(
            sex="FEMALE",
            breed_code="PELIBUEY",
            breed_catalog_version="1.0",
            color_code="BLANCO",
            color_catalog_version="1.0",
            registered_at=timezone.now(),
            created_by=ranch.official_owner,
            updated_by=ranch.official_owner,
        )
        stay = EstanciaAnimal.objects.create(
            animal=animal,
            ranch=ranch,
            entry_date="2026-11-10",
            entry_reason="NACIMIENTO",
            custodian=ranch.official_owner,
            created_by=ranch.official_owner,
            updated_by=ranch.official_owner,
        )
        return animal, stay

    def test_normalized_folio_conflicts_inside_ranch_but_isolated_across_ranches(self):
        _, stay_a = self._animal_and_stay(self.ranch_a)
        FolioEstancia.objects.create(
            estancia=stay_a,
            ranch=self.ranch_a,
            folio="ABC-1",
            folio_normalizado="ABC-1",
            valid_from=timezone.now(),
            created_by=self.owner_a,
            updated_by=self.owner_a,
        )

        _, stay_a2 = self._animal_and_stay(self.ranch_a)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                FolioEstancia.objects.create(
                    estancia=stay_a2,
                    ranch=self.ranch_a,
                    folio="abc-1",
                    folio_normalizado="ABC-1",
                    valid_from=timezone.now(),
                    created_by=self.owner_a,
                    updated_by=self.owner_a,
                )

        _, stay_b = self._animal_and_stay(self.ranch_b)
        folio_b = FolioEstancia.objects.create(
            estancia=stay_b,
            ranch=self.ranch_b,
            folio="ABC-1",
            folio_normalizado="ABC-1",
            valid_from=timezone.now(),
            created_by=self.owner_b,
            updated_by=self.owner_b,
        )
        self.assertEqual(folio_b.ranch, self.ranch_b)

    def test_retiring_folio_does_not_free_it(self):
        _, stay = self._animal_and_stay(self.ranch_a)
        folio = FolioEstancia.objects.create(
            estancia=stay,
            ranch=self.ranch_a,
            folio="ABC-1",
            folio_normalizado="ABC-1",
            valid_from=timezone.now(),
            created_by=self.owner_a,
            updated_by=self.owner_a,
        )
        folio.status = "RETIRED"
        folio.save(update_fields=["status"])

        _, new_stay = self._animal_and_stay(self.ranch_a)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                FolioEstancia.objects.create(
                    estancia=new_stay,
                    ranch=self.ranch_a,
                    folio="abc-1",
                    folio_normalizado="ABC-1",
                    valid_from=timezone.now(),
                    created_by=self.owner_a,
                    updated_by=self.owner_a,
                )

    def test_animal_uuid_is_global_and_distinct_across_ranches(self):
        animal_a, _ = self._animal_and_stay(self.ranch_a)
        animal_b, _ = self._animal_and_stay(self.ranch_b)
        self.assertIsInstance(animal_a.id, uuid.UUID)
        self.assertIsInstance(animal_b.id, uuid.UUID)
        self.assertNotEqual(animal_a.id, animal_b.id)

    def test_folio_rejects_mismatched_ranch(self):
        _, stay_a = self._animal_and_stay(self.ranch_a)
        with self.assertRaises(ValidationError):
            create_folio_for_stay(
                author=self.owner_a,
                stay=stay_a,
                ranch=self.ranch_b,
                folio="ABC-2",
                valid_from=timezone.now(),
            )
        self.assertEqual(FolioEstancia.objects.count(), 0)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                FolioEstancia.objects.create(
                    estancia=stay_a,
                    ranch=self.ranch_b,
                    folio="ABC-2",
                    folio_normalizado="ABC-2",
                    valid_from=timezone.now(),
                    created_by=self.owner_a,
                    updated_by=self.owner_a,
                )

    def test_folio_rejects_internal_spaces_and_symbols_but_trims_outer_spaces(self):
        _, stay = self._animal_and_stay(self.ranch_a)
        folio = create_folio_for_stay(
            author=self.owner_a,
            stay=stay,
            ranch=self.ranch_a,
            folio="  abc-1  ",
            valid_from=timezone.now(),
        )
        self.assertEqual(folio.folio, "abc-1")
        self.assertEqual(folio.folio_normalizado, "ABC-1")

        _, internal_space_stay = self._animal_and_stay(self.ranch_a)
        with self.assertRaises(ValidationError):
            create_folio_for_stay(author=self.owner_a, stay=internal_space_stay, ranch=self.ranch_a, folio="AB C-2", valid_from=timezone.now())

        _, symbol_stay = self._animal_and_stay(self.ranch_a)
        with self.assertRaises(ValidationError):
            create_folio_for_stay(author=self.owner_a, stay=symbol_stay, ranch=self.ranch_a, folio="AB@C-3", valid_from=timezone.now())

    def test_measurement_rejects_animal_from_another_stay(self):
        animal_a, stay_a = self._animal_and_stay(self.ranch_a)
        animal_b, _ = self._animal_and_stay(self.ranch_a)
        with self.assertRaises(ValidationError):
            create_measurement(
                author=self.owner_a,
                animal=animal_b,
                stay=stay_a,
                type="WEIGHT",
                value="3.50",
                unit="kg",
                effective_date="2026-11-10",
                responsible=self.owner_a,
            )
        self.assertEqual(Medicion.objects.count(), 0)

        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                Medicion.objects.create(
                    animal=animal_b,
                    stay=stay_a,
                    type="WEIGHT",
                    value="3.50",
                    unit="kg",
                    effective_date="2026-11-10",
                    responsible=self.owner_a,
                    created_by=self.owner_a,
                    updated_by=self.owner_a,
                )

    def test_retired_official_identifier_is_reserved_and_replacement_is_history_preserving(self):
        animal_a, _ = self._animal_and_stay(self.ranch_a)
        animal_b, _ = self._animal_and_stay(self.ranch_a)
        identifier = create_identifier(author=self.owner_a, animal=animal_a, ranch=self.ranch_a, tipo="SINIIGA", valor="000777", emisor="SINIIGA", valid_from=timezone.now())
        identifier.status = "RETIRED"
        identifier.retired_at = timezone.now()
        identifier.save(update_fields=["status", "retired_at"])

        with self.assertRaises(IdentifierConflictError):
            create_identifier(author=self.owner_a, animal=animal_b, ranch=self.ranch_a, tipo="SINIIGA", valor="000777", emisor="SINIIGA", valid_from=timezone.now())

        replacement = create_identifier(author=self.owner_a, animal=animal_a, ranch=self.ranch_a, tipo="SINIIGA", valor="000777", emisor="SINIIGA", valid_from=timezone.now())
        self.assertEqual(IdentificadorAnimal.objects.filter(tipo="SINIIGA", valor="000777", emisor="SINIIGA").count(), 2)
        self.assertEqual(IdentificadorAnimal.objects.filter(animal=animal_a, status="ACTIVE").count(), 1)
        self.assertEqual(replacement.animal_id, animal_a.pk)

    def test_service_created_records_have_created_by_type_user(self):
        animal, stay = self._animal_and_stay(self.ranch_a)
        folio = create_folio_for_stay(author=self.owner_a, stay=stay, ranch=self.ranch_a, folio="CREATED-USER", valid_from=timezone.now())
        measurement = create_measurement(author=self.owner_a, animal=animal, stay=stay, type="WEIGHT", value="3.50", unit="kg", effective_date="2026-11-10", responsible=self.owner_a)
        identifier = create_identifier(author=self.owner_a, animal=animal, ranch=self.ranch_a, tipo="TAG", valor="TAG-USER", emisor="RANCHO", valid_from=timezone.now())
        self.assertEqual(folio.created_by_type, "USER")
        self.assertEqual(measurement.created_by_type, "USER")
        self.assertEqual(identifier.created_by_type, "USER")

    def test_model_length_limits_and_birth_protection(self):
        self.assertEqual(FolioEstancia._meta.get_field("motivo").max_length, 1000)
        self.assertEqual(Vinculo._meta.get_field("revocation_reason").max_length, 1000)
        self.assertEqual(CriaParto._meta.get_field("birth").remote_field.on_delete, __import__("django.db.models", fromlist=["PROTECT"]).PROTECT)

    def test_folio_and_identifier_reject_invalid_types_and_preserve_leading_zeroes(self):
        animal, stay = self._animal_and_stay(self.ranch_a)
        for invalid in (None, 123, 123.45, True, "", "   "):
            with self.assertRaises(ValidationError):
                create_folio_for_stay(author=self.owner_a, stay=stay, ranch=self.ranch_a, folio=invalid, valid_from=timezone.now())
            with self.assertRaises(ValidationError):
                create_identifier(author=self.owner_a, animal=animal, ranch=self.ranch_a, tipo="TAG", valor=invalid, emisor="RANCHO", valid_from=timezone.now())

        identifier = create_identifier(author=self.owner_a, animal=animal, ranch=self.ranch_a, tipo="TAG", valor="000123", emisor="RANCHO", valid_from=timezone.now())
        self.assertEqual(identifier.valor, "000123")

    def test_estancia_accepts_no_corral_or_same_ranch_corral_and_rejects_other_ranch(self):
        animal = Animal.objects.create(sex="FEMALE", breed_code="PELIBUEY", breed_catalog_version="1.0", color_code="BLANCO", color_catalog_version="1.0", registered_at=timezone.now(), created_by=self.owner_a, updated_by=self.owner_a)
        corral_a = Corral.objects.create(ranch=self.ranch_a, name="Corral A", created_by=self.owner_a, updated_by=self.owner_a)
        corral_b = Corral.objects.create(ranch=self.ranch_b, name="Corral B", created_by=self.owner_b, updated_by=self.owner_b)
        EstanciaAnimal.objects.create(animal=animal, ranch=self.ranch_a, entry_date="2026-11-10", entry_reason="NACIMIENTO", custodian=self.owner_a, corral=None, created_by=self.owner_a, updated_by=self.owner_a)

        animal2 = Animal.objects.create(sex="FEMALE", breed_code="PELIBUEY", breed_catalog_version="1.0", color_code="BLANCO", color_catalog_version="1.0", registered_at=timezone.now(), created_by=self.owner_a, updated_by=self.owner_a)
        EstanciaAnimal.objects.create(animal=animal2, ranch=self.ranch_a, entry_date="2026-11-10", entry_reason="NACIMIENTO", custodian=self.owner_a, corral=corral_a, created_by=self.owner_a, updated_by=self.owner_a)

        animal3 = Animal.objects.create(sex="FEMALE", breed_code="PELIBUEY", breed_catalog_version="1.0", color_code="BLANCO", color_catalog_version="1.0", registered_at=timezone.now(), created_by=self.owner_a, updated_by=self.owner_a)
        from django.core.exceptions import ValidationError as DjangoValidationError
        with self.assertRaises(DjangoValidationError):
            EstanciaAnimal.objects.create(animal=animal3, ranch=self.ranch_a, entry_date="2026-11-10", entry_reason="NACIMIENTO", custodian=self.owner_a, corral=corral_b, created_by=self.owner_a, updated_by=self.owner_a)

        animal4 = Animal.objects.create(sex="FEMALE", breed_code="PELIBUEY", breed_catalog_version="1.0", color_code="BLANCO", color_catalog_version="1.0", registered_at=timezone.now(), created_by=self.owner_a, updated_by=self.owner_a)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                EstanciaAnimal.objects.bulk_create([EstanciaAnimal(animal=animal4, ranch=self.ranch_a, entry_date="2026-11-10", entry_reason="NACIMIENTO", custodian=self.owner_a, corral=corral_b, created_by=self.owner_a, updated_by=self.owner_a)])

    def test_weight_limits_accept_boundaries_and_reject_invalid_values(self):
        animal, stay = self._animal_and_stay(self.ranch_a)
        for value in ("0.01", "9999.99"):
            Medicion.objects.create(animal=animal, stay=stay, type="WEIGHT", value=value, unit="kg", effective_date="2026-11-10", responsible=self.owner_a)

        for value in ("10000", "NaN", "Infinity", "12.345", True):
            with self.assertRaises(ValidationError):
                create_measurement(author=self.owner_a, animal=animal, stay=stay, type="WEIGHT", value=value, unit="kg", effective_date="2026-11-10", responsible=self.owner_a)
        self.assertEqual(Medicion.objects.filter(type="WEIGHT").count(), 2)

    def test_official_identifier_is_unique_and_management_identifier_is_scoped(self):
        animal_a, _ = self._animal_and_stay(self.ranch_a)
        animal_b, _ = self._animal_and_stay(self.ranch_a)
        create_identifier(author=self.owner_a, animal=animal_a, ranch=self.ranch_a, tipo="SINIIGA", valor="000123", emisor="SINIIGA", valid_from=timezone.now())
        with self.assertRaises(IdentifierConflictError):
            create_identifier(author=self.owner_a, animal=animal_b, ranch=self.ranch_a, tipo="SINIIGA", valor="000123", emisor="SINIIGA", valid_from=timezone.now())

        animal_c, _ = self._animal_and_stay(self.ranch_b)
        create_identifier(author=self.owner_b, animal=animal_c, ranch=self.ranch_b, tipo="TAG", valor="000123", emisor="RANCHO", valid_from=timezone.now())


class ConcurrentIdentifierTests(TransactionTestCase):
    def test_official_identifier_can_only_be_assigned_once_concurrently(self):
        owner = User.objects.create_user(username="identifier-owner")
        worker = User.objects.create_user(username="identifier-worker")
        ranch = Ranch.objects.create(
            name="Rancho identificadores",
            country="México",
            state="Jalisco",
            municipality="Municipio QA",
            locality="Localidad QA",
            descriptive_location="Instalación ficticia",
            timezone="America/Mexico_City",
            official_owner=owner,
            created_by=owner,
            updated_by=owner,
        )
        animals = []
        for index in range(2):
            animal = Animal.objects.create(
                sex="FEMALE", breed_code="PELIBUEY", color_code="BLANCO",
                registered_at=timezone.now(), created_by=worker, updated_by=worker,
            )
            EstanciaAnimal.objects.create(
                animal=animal, ranch=ranch, entry_date="2026-11-10", entry_reason="NACIMIENTO",
                custodian=worker, created_by=worker, updated_by=worker,
            )
            animals.append(animal)

        def assign(animal):
            close_old_connections()
            try:
                return create_identifier(
                    author=worker, animal=animal, ranch=ranch, tipo="SINIIGA",
                    valor="000999", emisor="SINIIGA", valid_from=timezone.now(),
                )
            except Exception as exc:
                return exc
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(assign, animals))

        self.assertEqual(IdentificadorAnimal.objects.filter(tipo="SINIIGA", valor="000999").count(), 1)
        self.assertEqual(sum(isinstance(result, IdentificadorAnimal) for result in results), 1)
        self.assertEqual(sum(isinstance(result, IdentifierConflictError) for result in results), 1)
