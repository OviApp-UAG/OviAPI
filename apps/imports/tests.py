import json
import zipfile
from datetime import date
from io import BytesIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalCatalogValue
from apps.animals.models import Animal, EstanciaAnimal, Medicion
from apps.core.models import Ranch, Vinculo, Parto

from .models import ImportSimulation, ImportTemplateOrigin
from .workbook import SHEETS


class ImportAPITests(TestCase):
    def setUp(self):
        user_model = get_user_model()
        self.owner = user_model.objects.create_user(nombre="Importador QA", phone="+12025550981", phone_verified=True)
        self.ranch = Ranch.objects.create(name="Rancho importación", country="MX", state="Jalisco", municipality="QA",
            locality="QA", descriptive_location="QA", official_owner=self.owner)
        Vinculo.objects.create(user=self.owner, ranch=self.ranch, scope_type="RANCH", profile="OWNER",
            permissions=["data.import", "animal.capture", "measurement.capture"], status="ACTIVE",
            valid_from=timezone.now(), principal=True)
        AnimalCatalogValue.objects.create(kind="BREED", code="PELIBUEY", version="1.0", label="Pelibuey")
        AnimalCatalogValue.objects.create(kind="COLOR", code="BLANCO", version="1.0", label="Blanco")
        self.origin = "QA-IMPORT-ORIGIN-1"
        self.metadata = {
            "version_plantilla": "1.0", "ranch_id": str(self.ranch.pk), "fecha_corte": "2026-11-15T18:00:00Z",
            "zona_horaria": "America/Mexico_City", "usuario_exportador": str(self.owner.public_id),
            "condicion_copia": "SINTETICA_QA_NO_OPERATIVA", "origen": self.origin,
            "version_conjunto": "1", "fuente_srs": "DOC-005", "fuente_datos": "DOC-004",
        }
        ImportTemplateOrigin.objects.create(ranch=self.ranch, origin=self.origin, context=self.metadata)
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.url = f"/api/v1/ranches/{self.ranch.pk}/imports/"

    def workbook(self, rows=None, *, formula=False):
        rows = rows or {}
        book = Workbook()
        book.remove(book.active)
        for sheet_name, headers in SHEETS.items():
            sheet = book.create_sheet(sheet_name)
            sheet.append(headers)
            if sheet_name == "Metadatos":
                for key, value in self.metadata.items():
                    sheet.append((key, value))
            for row in rows.get(sheet_name, []):
                sheet.append(row)
        if formula:
            book["Pesos"]["D2"] = "=SUM(1,1)"
        stream = BytesIO()
        book.save(stream)
        return stream.getvalue()

    def upload(self, data, name="carga.xlsx", **fields):
        return self.client.post(self.url, {"file": SimpleUploadedFile(name, data,
            content_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"),
            "template_version": "1.0", "operation_id": str(uuid4()), **fields}, format="multipart")

    def animal_row(self, external="QA-AN-1", folio="QA-A-001"):
        return [None, external, folio, "FEMALE", "PELIBUEY", "BLANCO", "COMPRA", date(2026, 11, 3),
            None, 1, 0, date(2026, 11, 3), None, None, None, None, None, None, None, str(self.owner.public_id), "PROVISIONAL"]

    def test_simulation_has_row_errors_indivisible_birth_and_no_product_writes(self):
        rows = {
            "Animales": [self.animal_row()],
            "Partos": [["BIRTH-1", "MOTHER-1", "", date(2026, 11, 4), '["CHILD-1", "CHILD-2"]', 2, 0, "", ""]],
            "Pesos": [["WEIGHT-1", "CHILD-1", date(2026, 11, 4), 30, "NACIMIENTO", str(self.owner.public_id)],
                      ["WEIGHT-2", "CHILD-2", date(2026, 11, 4), 0, "NACIMIENTO", str(self.owner.public_id)],
                      ["WEIGHT-3", "", date(2026, 11, 4), None, "", ""]],
        }
        response = self.upload(self.workbook(rows))
        self.assertEqual(response.status_code, 201, response.content)
        payload = response.json()["data"]
        self.assertEqual(payload["summary_counts"]["valid_units"], 1)
        self.assertEqual(payload["summary_counts"]["invalid_units"], 2, payload["units"])
        birth = next(unit for unit in payload["units"] if unit["unit_type"] == "BIRTH_UNIT")
        self.assertEqual(birth["status"], "INVALID")
        self.assertEqual(len(birth["rows"]), 2)
        errors = next(unit for unit in payload["units"] if unit["sheet"] == "Pesos")
        self.assertEqual({key for key in ("sheet", "row", "field", "code") if key in errors["errors"][0]},
                         {"sheet", "row", "field", "code"})
        self.assertEqual(Animal.objects.filter(estancias__ranch=self.ranch).count(), 0)
        self.assertEqual(Medicion.objects.count(), 0)
        self.assertEqual(Parto.objects.count(), 0)
        animal = next(unit for unit in payload["units"] if unit["unit_type"] == "ANIMAL_ROW")
        confirmed = self.client.post(f"{self.url}{payload['id']}/confirm/",
            {"operation_id": str(uuid4()), "unit_ids": [animal["id"], birth["id"]], "simulation_version": 1, "base_version": 1}, format="json")
        self.assertEqual(confirmed.status_code, 200, confirmed.content)
        statuses = {item["unit_id"]: item["status"] for item in confirmed.json()["data"]["units"]}
        self.assertEqual(statuses[animal["id"]], "APPLIED")
        self.assertEqual(statuses[birth["id"]], "REJECTED")
        self.assertEqual(Animal.objects.filter(estancias__ranch=self.ranch).count(), 1)
        self.assertEqual(Parto.objects.count(), 0)
        self.assertEqual(Medicion.objects.count(), 0)

    def test_confirm_explicit_units_is_atomic_and_duplicate_safe(self):
        rows = {"Animales": [self.animal_row()],
                "Pesos": [["QA-PESO-1", "QA-AN-1", date(2026, 11, 4), 30, "", str(self.owner.public_id)]]}
        response = self.upload(self.workbook(rows))
        simulation = response.json()["data"]
        animal = next(unit for unit in simulation["units"] if unit["unit_type"] == "ANIMAL_ROW")
        weight = next(unit for unit in simulation["units"] if unit["unit_type"] == "WEIGHT_ROW")
        confirm_url = f"{self.url}{simulation['id']}/confirm/"
        selected = [animal["id"], weight["id"]]
        wrong_version = self.client.post(confirm_url, {"operation_id": str(uuid4()), "unit_ids": selected, "simulation_version": 2, "base_version": 2}, format="json")
        self.assertEqual(wrong_version.status_code, 409)
        confirmed = self.client.post(confirm_url, {"operation_id": str(uuid4()), "unit_ids": selected, "simulation_version": 1, "base_version": 1}, format="json")
        self.assertEqual(confirmed.status_code, 200, confirmed.content)
        self.assertTrue(all(item["status"] == "APPLIED" for item in confirmed.json()["data"]["units"]))
        self.assertEqual(Animal.objects.filter(estancias__ranch=self.ranch).count(), 1)
        self.assertEqual(Medicion.objects.count(), 1)
        retry = self.client.post(confirm_url, {"operation_id": str(uuid4()), "unit_ids": selected, "simulation_version": 2, "base_version": 2}, format="json")
        self.assertEqual(retry.status_code, 200, retry.content)
        self.assertEqual(Animal.objects.filter(estancias__ranch=self.ranch).count(), 1)
        self.assertEqual(Medicion.objects.count(), 1)
        repeated = self.upload(self.workbook(rows))
        repeated_simulation = repeated.json()["data"]
        repeated_units = {unit["unit_type"]: unit["id"] for unit in repeated_simulation["units"]}
        skipped = self.client.post(f"{self.url}{repeated_simulation['id']}/confirm/",
            {"operation_id": str(uuid4()), "unit_ids": [repeated_units["ANIMAL_ROW"], repeated_units["WEIGHT_ROW"]], "simulation_version": 1, "base_version": 1}, format="json")
        self.assertTrue(all(unit["status"] == "SKIPPED_DUPLICATE" for unit in skipped.json()["data"]["units"]), skipped.content)
        self.assertEqual(Animal.objects.filter(estancias__ranch=self.ranch).count(), 1)
        self.assertEqual(Medicion.objects.count(), 1)

    def test_rbac_ranch_isolation_and_idempotency_conflict(self):
        body = self.workbook({"Animales": [self.animal_row()]})
        operation_id = str(uuid4())
        first = self.upload(body, operation_id=operation_id)
        replay = self.upload(body, operation_id=operation_id)
        self.assertEqual(first.status_code, 201)
        self.assertEqual(replay.status_code, 200)
        conflict = self.upload(self.workbook(), operation_id=operation_id)
        self.assertEqual(conflict.status_code, 409)
        worker = get_user_model().objects.create_user(nombre="Sin permiso", phone="+12025550982", phone_verified=True)
        Vinculo.objects.create(user=worker, ranch=self.ranch, scope_type="RANCH", profile="WORKER",
            permissions=["ranch.read"], valid_from=timezone.now())
        worker_client = APIClient()
        authenticate_client(worker_client, worker)
        forbidden = worker_client.post(self.url, {"file": SimpleUploadedFile("carga.xlsx", body),
            "template_version": "1.0", "operation_id": str(uuid4())}, format="multipart")
        self.assertEqual(forbidden.status_code, 403)
        other_ranch = Ranch.objects.create(name="Otro rancho", country="MX", state="Jalisco", municipality="QA",
            locality="QA2", descriptive_location="QA", official_owner=worker)
        detail = worker_client.get(f"/api/v1/ranches/{other_ranch.pk}/imports/{first.json()['data']['id']}/")
        self.assertEqual(detail.status_code, 404)

    def test_limits_macros_external_links_and_formulas_are_rejected(self):
        large = self.upload(b"x" * 10_485_761)
        self.assertEqual(large.status_code, 400)
        formula = self.upload(self.workbook(formula=True))
        self.assertEqual(formula.status_code, 400)
        source = self.workbook()
        for entry in ("xl/vbaProject.bin", "xl/externalLinks/externalLink1.xml"):
            buffer = BytesIO()
            with zipfile.ZipFile(BytesIO(source)) as original, zipfile.ZipFile(buffer, "w", zipfile.ZIP_DEFLATED) as result:
                for item in original.infolist():
                    result.writestr(item, original.read(item.filename))
                result.writestr(entry, b"unsafe")
            rejected = self.upload(buffer.getvalue())
            self.assertEqual(rejected.status_code, 400, rejected.content)
        bomb = BytesIO()
        with zipfile.ZipFile(bomb, "w", zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("xl/oversized.xml", b"0" * 20_971_521)
        self.assertLess(len(bomb.getvalue()), 10_485_760)
        rejected_bomb = self.upload(bomb.getvalue())
        self.assertEqual(rejected_bomb.status_code, 400)

    def test_row_limit_is_enforced(self):
        stream = BytesIO(self.workbook())
        book = load_workbook(stream)
        sheet = book["Errores"]
        for index in range(5001):
            sheet.append(["Animales", index + 2, "folio", "TEST", "QA", "INFO", "Revisar"])
        result = BytesIO()
        book.save(result)
        response = self.upload(result.getvalue())
        self.assertEqual(response.status_code, 400)
