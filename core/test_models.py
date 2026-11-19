import uuid

from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone

from accounts.models import User
from .models import Animal, EstanciaAnimal, FolioEstancia, Ranch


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
