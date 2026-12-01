from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from hashlib import sha256
from io import BytesIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.test import SimpleTestCase
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalCatalogValue
from apps.animals.models import Animal, EstanciaAnimal, FolioEstancia, Medicion
from apps.auditing.models import Auditoria
from apps.core.models import DataExport
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import OWNER_PERMISSIONS
from apps.reproduction.models import EventoReproductivo


class ExportPartitionTests(SimpleTestCase):
    def test_partitions_all_event_rows_without_truncation(self):
        from .portability import bounded_rows
        rows = {"Mediciones": [[str(index), "a"] for index in range(7600)], "Animales": [["001"]]}
        parts = list(bounded_rows(rows))
        self.assertGreater(len(parts), 2)
        self.assertEqual([row for part in parts for row in part["Mediciones"]], rows["Mediciones"])
        self.assertEqual(sum(len(part["Animales"]) for part in parts), 1)
        self.assertTrue(all(sum(map(len, part.values())) <= 3500 for part in parts))


class DataExportTests(TestCase):
    def setUp(self):
        self.owner = get_user_model().objects.create_user(nombre="Dueño export QA", phone="+12025550891", phone_verified=True)
        self.ranch = self.make_ranch(self.owner, "Rancho autorizado")
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.path = f"/api/v1/ranches/{self.ranch.pk}/exports/"
        self.cut = date(2026, 11, 30)
        self.animal = self.make_animal(self.owner, self.ranch, "OVI-053")
        AnimalCatalogValue.objects.create(kind="BREED", code="PELIBUEY", version="1.0", label="Pelibuey")
        AnimalCatalogValue.objects.create(kind="COLOR", code="BLANCO", version="1.0", label="Blanco")
        Medicion.objects.create(animal=self.animal, stay=self.stay, type="WEIGHT", value="42.50", unit="kg",
                                effective_date=date(2026, 11, 20), responsible=self.owner)
        EventoReproductivo.objects.create(ranch=self.ranch, type="BREEDING", effective_date=date(2026, 10, 20),
                                           responsible=self.owner, data={"nota": "dato interno omitido"})

    def make_ranch(self, owner, name):
        ranch = Ranch.objects.create(name=name, country="MX", state="Jalisco", municipality="QA", locality="QA",
                                     descriptive_location="Rancho sintético", official_owner=owner)
        Vinculo.objects.create(user=owner, ranch=ranch, scope_type="RANCH", profile="OWNER", status="ACTIVE",
                               permissions=OWNER_PERMISSIONS, valid_from=timezone.now() - timedelta(days=2))
        return ranch

    def make_animal(self, owner, ranch, folio):
        animal = Animal.objects.create(sex="FEMALE", breed_code="PELIBUEY", color_code="BLANCO",
                                       registered_at=timezone.now(), birth_date=date(2024, 1, 1), registry_status="COMPLETE")
        stay = EstanciaAnimal.objects.create(animal=animal, ranch=ranch, custodian=owner,
                                              entry_date=date(2026, 1, 2), entry_reason="PURCHASE")
        FolioEstancia.objects.create(estancia=stay, ranch=ranch, folio=folio, folio_normalizado=folio,
                                     valid_from=datetime.combine(date(2026, 1, 2), time.min, dt_timezone.utc))
        self.stay = stay
        return animal

    def create_payload(self, **changes):
        payload = {"operation_id": str(uuid4()), "sections": ["ANIMALS", "STAYS", "MEASUREMENTS", "REPRODUCTION"], "fecha_corte": self.cut.isoformat()}
        payload.update(changes)
        response = self.client.post(self.path, payload, format="json")
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()["data"]

    def test_authorized_export_contains_scoped_records_manifest_integrity_and_audit(self):
        self.animal.breed_code = "=1+1"
        self.animal.save(update_fields=["breed_code"])
        manifest = self.create_payload()
        self.assertEqual(manifest["schema_version"], "DOC-005-1.0")
        self.assertEqual(manifest["alcance"]["ranch_id"], str(self.ranch.pk))
        self.assertEqual(manifest["conteos"]["Animales"], 1)
        self.assertEqual(manifest["conteos"]["Movimientos"], 1)
        self.assertEqual(manifest["conteos"]["Pesos"], 1)
        self.assertEqual(len(manifest["eventos_reproductivos"]), 1)
        self.assertEqual(len(manifest["parts"][0]["sha256"]), 64)
        self.assertEqual(Auditoria.objects.filter(resource_type="DataExport", resource_id=manifest["id"], action="CREATE").count(), 1)

        download_path = f"/api/v1/ranches/{self.ranch.pk}/exports/{manifest['id']}/download/"
        response = self.client.post(download_path, {"part_number": 1}, format="json")
        self.assertEqual(response.status_code, 200)
        part_meta = manifest["parts"][0]
        self.assertEqual(sha256(response.content).hexdigest(), part_meta["sha256"])
        workbook = load_workbook(BytesIO(response.content), data_only=True)
        self.assertEqual(workbook["Metadatos"].sheet_state, "veryHidden")
        metadata = {row[0]: row[1] for row in workbook["Metadatos"].iter_rows(min_row=1, values_only=True)}
        self.assertEqual(metadata["schema_version"], "DOC-005-1.0")
        self.assertEqual(metadata["export_id"], manifest["id"])
        self.assertEqual(workbook["Animales"].cell(2, 3).value, "OVI-053")
        self.assertEqual(workbook["Animales"].cell(2, 5).value, "=1+1")
        self.assertEqual(workbook["Animales"].cell(2, 5).data_type, "s")
        self.assertEqual(workbook["Pesos"].cell(2, 4).value, 42.5)
        from apps.imports.workbook import SHEETS
        self.assertEqual(set(workbook.sheetnames), set(SHEETS))
        for name, headers in SHEETS.items():
            self.assertEqual(tuple(cell.value for cell in workbook[name][1]), headers)
        self.assertNotIn("nota", str(response.content))

    def test_export_snapshot_excludes_records_from_another_ranch(self):
        other_owner = get_user_model().objects.create_user(nombre="Otro dueño QA", phone="+12025550894", phone_verified=True)
        other_ranch = self.make_ranch(other_owner, "Ranch secundario")
        self.make_animal(other_owner, other_ranch, "FUERA")
        manifest = self.create_payload(sections=["ANIMALS"])
        self.assertEqual(manifest["conteos"]["Animales"], 1)
        part = self.client.post(f"{self.path}{manifest['id']}/download/", {"part_number": 1}, format="json")
        workbook = load_workbook(BytesIO(part.content), data_only=True)
        folios = [row[2] for row in workbook["Animales"].iter_rows(min_row=2, values_only=True)]
        self.assertEqual(folios, ["OVI-053"])

    def test_rejects_export_without_execute_permission(self):
        worker = get_user_model().objects.create_user(nombre="Trabajador QA", phone="+12025550892", phone_verified=True)
        Vinculo.objects.create(user=worker, ranch=self.ranch, scope_type="RANCH", profile="WORKER", status="ACTIVE",
                               permissions=["animal.read", "measurement.read", "reproduction.read"],
                               valid_from=timezone.now() - timedelta(days=1))
        client = APIClient()
        authenticate_client(client, worker)
        response = client.post(self.path, {"operation_id": str(uuid4()), "sections": ["ANIMALS"], "fecha_corte": self.cut.isoformat()}, format="json")
        self.assertEqual(response.status_code, 403)
        self.assertEqual(DataExport.objects.count(), 0)

    def test_selected_animal_from_another_ranch_is_not_revealed(self):
        other_owner = get_user_model().objects.create_user(nombre="Otro dueño QA", phone="+12025550893", phone_verified=True)
        other_ranch = self.make_ranch(other_owner, "Otro rancho")
        other_animal = self.make_animal(other_owner, other_ranch, "PRIVADO")
        response = self.client.post(self.path, {"operation_id": str(uuid4()), "sections": ["ANIMALS"], "fecha_corte": self.cut.isoformat(),
                                                "animal_ids": [str(other_animal.pk)]}, format="json")
        self.assertEqual(response.status_code, 404)
        self.assertEqual(DataExport.objects.count(), 0)

    def test_manifest_and_download_require_current_scope_permission(self):
        manifest = self.create_payload(sections=["ANIMALS"])
        link = Vinculo.objects.get(user=self.owner, ranch=self.ranch)
        link.permissions = []
        link.save(update_fields=["permissions"])
        detail = self.client.get(f"{self.path}{manifest['id']}/")
        download = self.client.post(f"{self.path}{manifest['id']}/download/", {"part_number": 1}, format="json")
        self.assertEqual(detail.status_code, 403)
        self.assertEqual(download.status_code, 403)

    def test_unknown_fields_and_duplicate_sections_are_rejected(self):
        base = {"operation_id": str(uuid4()), "sections": ["ANIMALS"], "fecha_corte": self.cut.isoformat()}
        self.assertEqual(self.client.post(self.path, {**base, "incluir_secretos": True}, format="json").status_code, 400)
        self.assertEqual(self.client.post(self.path, {**base, "sections": ["ANIMALS", "ANIMALS"]}, format="json").status_code, 400)
