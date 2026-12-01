import json
import zipfile
from datetime import date, timedelta
from io import BytesIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from openpyxl import Workbook, load_workbook
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalCatalogValue, AnimalFact
from apps.animals.models import Animal, EstanciaAnimal, Medicion
from apps.core.domain import ranch_today
from apps.core.models import Ranch, Vinculo, Parto
from apps.finances.models import FinancialEntry, FinancialPeriod
from apps.health.models import HealthApplication, HealthProduct
from apps.storage import almacen_memoria
from apps.storage.models import EvidenceLink
from apps.storage.test_evidencias import huella, jpeg
from apps.synchronization.models import Operacion

from .models import ImportBirthEvidence, ImportSimulation, ImportTemplateOrigin
from .workbook import CAPTURE_SHEETS, SHEETS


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
        self.session = authenticate_client(self.client, self.owner)
        self.url = f"/api/v1/ranches/{self.ranch.pk}/imports/"

    def workbook(self, rows=None, *, formula=False, sheets=SHEETS):
        rows = rows or {}
        book = Workbook()
        book.remove(book.active)
        for sheet_name, headers in sheets.items():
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

    def grant_birth_import_permissions(self):
        link = Vinculo.objects.get(user=self.owner, ranch=self.ranch)
        link.permissions += ["animal.read", "birth.read", "birth.capture", "birth.attach_evidence"]
        link.save(update_fields=["permissions"])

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

    def test_mixed_birth_uses_explicit_conditions_and_keeps_legacy_ambiguous_units_in_review(self):
        self.grant_birth_import_permissions()
        today = ranch_today(self.ranch)
        mother = Animal.objects.create(sex="FEMALE", breed_code="PELIBUEY", color_code="BLANCO",
            registry_status="COMPLETE", birth_date=date(today.year - 2, 1, 1), registered_at=timezone.now())
        EstanciaAnimal.objects.create(animal=mother, ranch=self.ranch, custodian=self.owner,
            entry_date=date(today.year - 1, 1, 1), entry_reason="PURCHASE")
        children = [self.animal_row("LIVE-CHILD", "QA-CRIA-L"), self.animal_row("STILL-CHILD", "QA-CRIA-M")]
        for row in children:
            row[6:12] = ["NACIMIENTO", today, today, None, None, None]
        rows = {"Animales": children,
                "Partos": [["BIRTH-MIXED", str(mother.pk), None, today, '["LIVE-CHILD", "STILL-CHILD"]',
                            1, 1, "Regularización histórica del parto", None]]}
        legacy = self.upload(self.workbook(rows)).json()["data"]
        self.assertEqual([(unit["unit_type"], unit["status"]) for unit in legacy["units"]], [("BIRTH_UNIT", "NEEDS_REVIEW")])
        rows["Animales"] = [[*children[0], "LIVE"], [*children[1], "LIVE"]]
        mismatch = self.upload(self.workbook(rows, sheets=CAPTURE_SHEETS)).json()["data"]["units"][0]
        self.assertEqual((mismatch["status"], mismatch["errors"][0]["field"]), ("INVALID", "crias_refs"))
        rows["Animales"] = [[*children[0], "STILLBORN"], [*children[1], "LIVE"]]
        rows["Partos"][0][-1] = "archivo-sin-identidad"
        wrong_evidence = self.upload(self.workbook(rows, sheets=CAPTURE_SHEETS)).json()["data"]["units"][0]
        self.assertEqual((wrong_evidence["status"], wrong_evidence["errors"][0]["field"]), ("INVALID", "evidencia_ref"))
        rows["Partos"][0][-1] = None
        simulated = self.upload(self.workbook(rows, sheets=CAPTURE_SHEETS))
        self.assertEqual(simulated.status_code, 201, simulated.content)
        data = simulated.json()["data"]
        unit, = data["units"]
        self.assertEqual(unit["status"], "VALID", unit)
        self.assertFalse(Parto.objects.exists())
        confirmed = self.client.post(f"{self.url}{data['id']}/confirm/",
            {"operation_id": str(uuid4()), "unit_ids": [unit["id"]], "simulation_version": 1, "base_version": 1},
            format="json")
        self.assertEqual(confirmed.status_code, 200, confirmed.content)
        self.assertEqual(confirmed.json()["data"]["units"][0]["status"], "APPLIED", confirmed.content)
        birth = Parto.objects.get()
        operation = Operacion.objects.get(kind='BIRTH_CREATE', resource_id=birth.pk)
        self.assertEqual(operation.device_id, self.session.device_id)
        from .models import ImportAppliedIdentity
        from .workbook import stable_key
        for ref, condition in (("LIVE-CHILD", "STILLBORN"), ("STILL-CHILD", "LIVE")):
            identity = ImportAppliedIdentity.objects.get(unit_key=stable_key(self.origin, "Animales", ref))
            self.assertEqual(birth.crias.get(animal_id=identity.result_resource_id).birth_condition, condition)

    @override_settings(EVIDENCE_STORAGE_BACKEND=almacen_memoria.RUTA)
    def test_birth_photo_is_staged_for_the_import_unit_only_and_linked_at_confirmation(self):
        self._exercise_staged_birth(historical_review=False)

    @override_settings(EVIDENCE_STORAGE_BACKEND=almacen_memoria.RUTA)
    def test_staged_birth_photo_can_be_reviewed_and_child_identity_is_reconciled(self):
        self._exercise_staged_birth(historical_review=True)

    def _exercise_staged_birth(self, *, historical_review):
        self.grant_birth_import_permissions()
        almacen_memoria.AlmacenMemoria.reiniciar()
        today = ranch_today(self.ranch)
        mother = Animal.objects.create(sex="FEMALE", breed_code="PELIBUEY", color_code="BLANCO",
            registry_status="COMPLETE", birth_date=date(today.year - 2, 1, 1), registered_at=timezone.now())
        EstanciaAnimal.objects.create(animal=mother, ranch=self.ranch, custodian=self.owner,
            entry_date=date(today.year - 1, 1, 1), entry_reason="PURCHASE")
        child = self.animal_row("BIRTH-CHILD", "QA-STAGED-CHILD")
        child[6:12] = ["NACIMIENTO", today, today, None, None, None]
        file_id, upload_id, photo = str(uuid4()), str(uuid4()), jpeg()
        rows = {"Animales": [child], "Partos": [["BIRTH-STAGED", str(mother.pk), None, today, '["BIRTH-CHILD"]',
            0, 1, "Regularización histórica del parto", file_id]]}
        source = self.upload(self.workbook(rows))
        self.assertEqual(source.status_code, 201, source.content)
        simulation = source.json()["data"]
        pending, = simulation["units"]
        self.assertEqual((pending["status"], pending["errors"][0]["code"]), ("NEEDS_REVIEW", "EVIDENCE_PENDING"))
        url = f"{self.url}{simulation['id']}/units/{pending['id']}/evidence/"
        confirm_url = f"{self.url}{simulation['id']}/confirm/"
        worker = get_user_model().objects.create_user(nombre="Otro importador QA", phone="+12025550983", phone_verified=True)
        Vinculo.objects.create(user=worker, ranch=self.ranch, scope_type="RANCH", profile="WORKER",
            permissions=["ranch.read", "data.import", "birth.capture", "birth.attach_evidence"], status="ACTIVE",
            valid_from=timezone.now())
        other = APIClient()
        authenticate_client(other, worker)
        if historical_review:
            from apps.core.models import Afiliacion, Association
            association = Association.objects.create(name="Asociación de prueba", status="ACTIVE")
            now = timezone.now()
            Afiliacion.objects.create(ranch=self.ranch, association=association, status="ACTIVE", shared_sections=[],
                terms_version="1", requested_by=self.owner, requested_at=now - timedelta(days=2), active_from=now - timedelta(days=1))
            reviewer = get_user_model().objects.create_user(nombre="Revisora QA", phone="+12025550984", phone_verified=True)
            Vinculo.objects.create(user=reviewer, association=association, scope_type="ASSOCIATION", profile="ASSOCIATION_ADMIN",
                permissions=["correction.resolve"], status="ACTIVE", valid_from=now - timedelta(days=1))
            authority = APIClient()
            authenticate_client(authority, reviewer)

        def confirm(client, version):
            return client.post(confirm_url, {"operation_id": str(uuid4()), "unit_ids": [pending["id"]],
                "simulation_version": version, "base_version": version}, format="json")

        self.assertEqual(confirm(other, simulation["version"]).status_code, 404)

        def upload_file(identity):
            return self.client.post(url, {"operation_id": upload_id, "file_id": identity, "sha256": huella(photo),
                "file": SimpleUploadedFile("foto.jpg", photo, content_type="image/jpeg")}, format="multipart")

        self.assertEqual(upload_file(str(uuid4())).status_code, 404)
        staged = upload_file(file_id)
        self.assertEqual(staged.status_code, 201, staged.content)
        self.assertEqual(upload_file(file_id).json()["data"], staged.json()["data"])
        self.assertTrue(ImportBirthEvidence.objects.filter(unit_id=pending["id"], file_id=file_id).exists())
        self.assertFalse(EvidenceLink.objects.filter(file_id=file_id).exists())
        self.assertFalse(Parto.objects.exists())

        borrowed = self.client.post(f"/api/v1/ranches/{self.ranch.pk}/births/", {
            "operation_id": str(uuid4()), "madre_id": str(mother.pk), "responsable_id": str(self.owner.public_id),
            "fecha_efectiva": today.isoformat(), "motivo_sin_gestacion": "Regularización de otro parto",
            "evidence_ids": [file_id], "crias": [{"client_ref": str(uuid4()), "folio": "STILL-UNRELATED",
                "condicion_nacimiento": "STILLBORN", "sexo": "FEMALE", "raza_codigo": "PELIBUEY", "color_codigo": "BLANCO",
                "padre": {"tipo": "UNKNOWN", "certeza": "DECLARED", "motivo": "Sin información paterna"}}]}, format="json")
        self.assertEqual(borrowed.status_code, 400, borrowed.content)
        detail = self.client.get(f"{self.url}{simulation['id']}/").json()["data"]
        self.assertEqual(detail["version"], simulation["version"] + 1)
        self.assertEqual(confirm(other, detail["version"]).status_code, 404)
        confirmed = confirm(self.client, detail["version"])
        self.assertEqual(confirmed.status_code, 200, confirmed.content)
        unit = confirmed.json()["data"]["units"][0]
        if historical_review:
            from apps.reproduction.reservation_models import BirthReview
            from .models import ImportAppliedIdentity
            from .workbook import stable_key

            self.assertEqual(unit["status"], "NEEDS_REVIEW", confirmed.content)
            review = BirthReview.objects.get(pk=unit["resource_id"])
            download_url = f"/api/v1/files/{file_id}/download/"
            self.assertEqual(self.client.post(download_url, {}, format="json").status_code, 404)
            download = authority.post(download_url, {}, format="json")
            self.assertEqual(download.status_code, 200, download.content)
            resolved = authority.post(f"/api/v1/ranches/{self.ranch.pk}/birth-reviews/{review.pk}/resolve/", {
                "operation_id": str(uuid4()), "base_version": review.version, "decision": "APPROVE",
                "motivo": "Se comprobó la evidencia de la captura"}, format="json")
            self.assertEqual(resolved.status_code, 200, resolved.content)
            after = self.client.get(f"{self.url}{simulation['id']}/").json()["data"]
            self.assertEqual(after["units"][0]["status"], "APPLIED", after)
            self.assertEqual(after["results"][0]["receipt"]["status"], "CONFIRMED", after)
            identity = ImportAppliedIdentity.objects.get(unit_key=stable_key(self.origin, "Animales", "BIRTH-CHILD"))
            self.assertEqual(identity.result_resource_id, Parto.objects.get().crias.get().animal_id)
        else:
            self.assertEqual(unit["status"], "APPLIED", confirmed.content)
        linked = EvidenceLink.objects.get(file_id=file_id)
        birth = Parto.objects.get()
        self.assertEqual(linked.birth_id, birth.pk)
        self.assertTrue(birth.crias.get().animal.evidence.filter(pk=file_id).exists())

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
        report = confirmed.json()["data"]
        self.assertTrue(all(item["status"] == "APPLIED" for item in report["units"]))
        self.assertEqual((report["total_units"], report["valid_units"], report["rejected_units"], report["review_units"]),
                         (2, 2, 0, 0))
        self.assertEqual({result["unit_id"] for result in report["results"]}, set(selected))
        self.assertTrue(all(result["status"] == "CONFIRMED" and result["receipt"]["operation_id"]
                            for result in report["results"]))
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

    def test_preview_reuses_health_and_finance_validation_without_domain_writes(self):
        membership = Vinculo.objects.get(user=self.owner, ranch=self.ranch)
        membership.permissions += ["health.capture", "finance.capture", "finance.view"]
        membership.save(update_fields=["permissions"])
        today = ranch_today(self.ranch)
        animal = Animal.objects.create(sex="FEMALE", breed_code="PELIBUEY", breed_catalog_version="1.0",
            color_code="BLANCO", color_catalog_version="1.0", registered_at=timezone.now())
        stay = EstanciaAnimal.objects.create(animal=animal, ranch=self.ranch, custodian=self.owner,
            entry_date=today, entry_reason="PURCHASE")
        lot_id = uuid4()
        AnimalFact.objects.create(animal=animal, stay=stay, kind="ISOLATION", effective_date=today,
            responsible=self.owner, group_id=lot_id)
        product = HealthProduct.objects.create(name="Producto de prueba", kind="OTHER", unit="mL", details={"via": "oral"})
        closed_day = date(today.year - 1, 6, 10)
        FinancialPeriod.objects.create(ranch=self.ranch, periodo=closed_day.strftime("%Y-%m"), status=FinancialPeriod.CLOSED)
        health = [str(animal.pk), today, str(product.identity), 1, 2, "mL", "oral", str(self.owner.public_id),
                  "Aplicación de prueba", None]
        counterparty = {"nombre": "Proveedor de prueba", "referencia": "REF-QA-001"}
        finance = [today, None, "EXPENSE", "FEED", "Alimento de prueba", 15, json.dumps(counterparty), str(lot_id), None, "PENDING"]
        response = self.upload(self.workbook({
            "Sanidad": [["HEALTH-1", *health], ["HEALTH-2", *health[:5], "mg", *health[6:]]],
            "Finanzas": [["FINANCE-1", *finance], ["FINANCE-2", closed_day, *finance[1:]],
                         ["FINANCE-3", *finance[:-1], "PAID"]],
        }))
        self.assertEqual(response.status_code, 201, response.content)
        simulation = response.json()["data"]
        units = {(unit["sheet"], unit["rows"][0]): unit for unit in simulation["units"]}
        self.assertEqual(units["Sanidad", 3]["status"], "INVALID")
        self.assertEqual(units["Sanidad", 3]["errors"][0]["field"], "unidad")
        self.assertEqual(units["Finanzas", 3]["errors"][0]["field"], "fecha_hecho")
        self.assertEqual(units["Finanzas", 4]["errors"][0]["field"], "fecha_pago")
        self.assertFalse(HealthApplication.objects.exists())
        self.assertFalse(FinancialEntry.objects.exists())
        self.assertEqual(FinancialPeriod.objects.count(), 1)

        selection = [units["Sanidad", 2]["id"], units["Finanzas", 2]["id"]]
        confirmed = self.client.post(f"{self.url}{simulation['id']}/confirm/",
            {"operation_id": str(uuid4()), "unit_ids": selection, "simulation_version": 1, "base_version": 1}, format="json")
        self.assertEqual(confirmed.status_code, 200, confirmed.content)
        self.assertEqual({unit["status"] for unit in confirmed.json()["data"]["units"]}, {"APPLIED"})
        self.assertEqual(HealthApplication.objects.get().animal_id, animal.pk)
        entry = FinancialEntry.objects.get()
        self.assertEqual(entry.lote_id, lot_id)
        self.assertEqual(entry.contraparte, counterparty)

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
