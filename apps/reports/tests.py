from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from hashlib import sha256
from io import BytesIO
import json
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.test import SimpleTestCase
from django.utils import timezone
from openpyxl import load_workbook
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalCatalogValue, Parentage
from apps.animals.models import Animal, EstanciaAnimal, FolioEstancia, Medicion
from apps.associations.models import Afiliacion, Association
from apps.auditing.models import Auditoria
from apps.core.models import DataExport
from apps.core.domain import ranch_today
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import OWNER_PERMISSIONS
from apps.reproduction.models import CriaParto, EventoReproductivo, Parto


class ExportPartitionTests(SimpleTestCase):
    def test_partitions_all_event_rows_without_truncation(self):
        from .portability import bounded_rows
        rows = {"Mediciones": [[str(index), "a"] for index in range(7600)], "Animales": [["001"]]}
        parts = list(bounded_rows(rows))
        self.assertGreater(len(parts), 2)
        self.assertEqual([row for part in parts for row in part["Mediciones"]], rows["Mediciones"])
        self.assertEqual(sum(len(part["Animales"]) for part in parts), 1)
        self.assertTrue(all(sum(map(len, part.values())) <= 3500 for part in parts))

    def test_manifest_part_size_accounts_for_exact_utf8_bytes(self):
        from .portability import manifest_fragments

        records = [{'description': 'ñ' * 45, 'id': str(index)} for index in range(5)]
        with patch('apps.reports.portability.MAX_MANIFEST_PART_BYTES', 290):
            fragments = list(manifest_fragments(uuid4(), '2026-11-30', 'historial', records))
        self.assertGreater(len(fragments), 1)
        self.assertTrue(all(len(data) <= 290 for data, _ in fragments))
        self.assertEqual(sum(count for _, count in fragments), len(records))
        self.assertEqual([row for data, _ in fragments for row in json.loads(data)['records']], records)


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

    def test_institutional_reports_do_not_borrow_direct_ranch_grants(self):
        manifest = self.create_payload(sections=['ANIMALS'])
        now = timezone.now()
        association = Association.objects.create(name='Asociación de reportes QA')
        affiliation = Afiliacion.objects.create(ranch=self.ranch, association=association, status='ACTIVE',
            active_from=now - timedelta(days=1), requested_at=now - timedelta(days=2), requested_by=self.owner,
            terms_version='qa-v1')
        scope = f'/api/v1/associations/{association.pk}/ranches/{self.ranch.pk}'
        detail = f'{scope}/exports/{manifest["id"]}/'
        indicators = f'{scope}/indicators/'
        cash = f'{scope}/reports/cash/'
        dates = {'fecha_desde': self.cut.isoformat(), 'fecha_hasta': self.cut.isoformat()}
        self.assertEqual(self.client.get(detail).status_code, 404)
        self.assertEqual(self.client.get(indicators).status_code, 404)
        self.assertEqual(self.client.get(cash, dates).status_code, 404)

        Vinculo.objects.create(user=self.owner, association=association, scope_type='ASSOCIATION',
            profile='ASSOCIATION_ADMIN', profile_version='1.1', status='ACTIVE', valid_from=now - timedelta(days=1),
            permissions=['animal.read', 'finance.view', 'export.read_allowed'])
        response = self.client.get(indicators, {'fecha_corte': self.cut.isoformat()})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('INVENTARIO_VIVO_CORTE', [item['codigo'] for item in response.json()['data']])
        self.assertNotIn('SALDO_CAJA_PERIODO', [item['codigo'] for item in response.json()['data']])
        self.assertEqual(self.client.get(cash, dates).status_code, 404)
        affiliation.shared_sections = ['FINANCE']
        affiliation.save(update_fields=['shared_sections'])
        self.assertEqual(self.client.get(cash, dates).status_code, 200)
        self.assertEqual(self.client.get(f'{scope}/financial-entries/').status_code, 200)
        self.assertEqual(self.client.post(f'{scope}/financial-entries/', {}, format='json').status_code, 405)

        response = self.client.get(detail)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data']['parts'][0]['download'], f'{detail}download/')
        response = self.client.post(f'{detail}download/', {'part_number': 1}, format='json', HTTP_ACCEPT='application/json')
        self.assertEqual(response.status_code, 200, response.content)
        url = response.json()['data']['url']
        part = self.client.get(url)
        self.assertEqual(part.status_code, 200, part.content)
        self.assertEqual(sha256(part.content).hexdigest(), manifest['parts'][0]['sha256'])
        legacy = url.replace(f'/associations/{association.pk}', '', 1)
        self.assertEqual(self.client.get(legacy).status_code, 404)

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
        self.assertNotIn('manifest_parts', manifest)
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

    def test_temporary_export_access_expires_and_rechecks_permissions(self):
        manifest = self.create_payload(sections=["ANIMALS"])
        started = timezone.now()
        with patch("apps.reports.views.timezone.now", return_value=started):
            issued = self.client.post(
                manifest["parts"][0]["download"], {"part_number": 1},
                format="json", HTTP_ACCEPT="application/json",
            )
        self.assertEqual(issued.status_code, 200, issued.content)
        self.assertIn("no-store", issued["Cache-Control"])
        grant = issued.json()["data"]
        self.assertEqual(grant["part_number"], 1)
        expires = datetime.fromisoformat(grant["expires_at"])
        self.assertEqual(expires - started, timedelta(seconds=300))

        url = grant["url"]
        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(sha256(response.content).hexdigest(), manifest["parts"][0]["sha256"])
        self.assertEqual(APIClient().get(url).status_code, 401)
        other = get_user_model().objects.create_user(nombre="Lector ajeno QA", phone="+12025550895", phone_verified=True)
        other_client = APIClient()
        authenticate_client(other_client, other)
        self.assertEqual(other_client.get(url).status_code, 404)
        with patch("apps.reports.views.timezone.now", return_value=expires):
            self.assertEqual(self.client.get(url).status_code, 404)

        Vinculo.objects.filter(user=self.owner, ranch=self.ranch).update(permissions=[])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_reconstructs_authorized_relationships_from_frozen_json_and_xlsx_parts(self):
        children = [self.make_animal(self.owner, self.ranch, f'QA-CRIA-{index}') for index in range(2)]
        for child in children:
            Parentage.objects.create(animal=child, ranch=self.ranch, role='MOTHER', kind='INTERNAL', parent=self.animal)

        with patch('apps.reports.exports.MAX_ANIMALS_PER_PART', 1), patch('apps.reports.portability.MAX_MANIFEST_RECORDS', 1):
            manifest = self.create_payload(sections=['ANIMALS', 'MEASUREMENTS'], fecha_corte=ranch_today(self.ranch).isoformat())

        self.assertEqual(len(manifest['parts']), 3)
        self.assertNotIn('relaciones', manifest)
        self.assertEqual(manifest['fragmented_fields']['relaciones']['records'], 2)
        json_parts = [part for part in manifest['manifest_parts'] if part['field'] == 'relaciones']
        self.assertEqual([part['offset'] for part in json_parts], [0, 1])
        self.assertEqual([part['part_number'] for part in json_parts], manifest['fragmented_fields']['relaciones']['parts'])

        # The exported snapshot is reconstructed from downloads without access to live records.
        Parentage.objects.filter(animal__in=children).update(active=False, retired_at=timezone.now())
        animals, weights = {}, []
        for part in manifest['parts']:
            response = self.client.post(part['download'], {'part_number': part['part_number']}, format='json')
            self.assertEqual(response.status_code, 200)
            self.assertEqual(sha256(response.content).hexdigest(), part['sha256'])
            workbook = load_workbook(BytesIO(response.content), read_only=True, data_only=True)
            try:
                animals.update({row[0]: row[2] for row in workbook['Animales'].iter_rows(min_row=2, values_only=True)})
                weights.extend(row[1] for row in workbook['Pesos'].iter_rows(min_row=2, values_only=True))
            finally:
                workbook.close()
        self.assertEqual(set(animals), {str(animal.pk) for animal in [self.animal, *children]})
        self.assertEqual(weights, [str(self.animal.pk)])

        reconstructed = {}
        for part in json_parts:
            issued = self.client.post(part['download'], {'part_number': part['part_number']},
                                      format='json', HTTP_ACCEPT='application/json')
            self.assertEqual(issued.status_code, 200, issued.content)
            url = issued.json()['data']['url']
            response = self.client.get(url)
            self.assertEqual(response.status_code, 200)
            self.assertEqual(len(response.content), part['bytes'])
            self.assertEqual(sha256(response.content).hexdigest(), part['sha256'])
            chunk = json.loads(response.content)
            self.assertEqual((chunk['export_id'], chunk['field'], chunk['fecha_corte']),
                             (manifest['id'], 'relaciones', manifest['fecha_corte']))
            for relationship in chunk['records']:
                self.assertTrue(relationship['active_at_cut'])
                reconstructed[relationship['animal_id']] = relationship['parent_id']

        self.assertEqual(reconstructed, {str(child.pk): str(self.animal.pk) for child in children})
        self.assertTrue(set(reconstructed.values()) <= set(animals))
        self.assertEqual(APIClient().get(url).status_code, 401)
        other = get_user_model().objects.create_user(nombre='Lector ajeno QA', phone='+12025550896', phone_verified=True)
        other_client = APIClient()
        authenticate_client(other_client, other)
        self.assertEqual(other_client.get(url).status_code, 404)
        Vinculo.objects.filter(user=self.owner, ranch=self.ranch).update(permissions=[])
        self.assertEqual(self.client.get(url).status_code, 403)

    def test_mixed_birth_conditions_are_reconstructible_across_workbook_parts(self):
        today = ranch_today(self.ranch)
        birth = Parto.objects.create(ranch=self.ranch, mother=self.animal, effective_date=today, responsible=self.owner)
        expected = {}
        for condition in ('LIVE', 'STILLBORN'):
            child = self.make_animal(self.owner, self.ranch, f'QA-{condition}')
            CriaParto.objects.create(birth=birth, animal=child, client_ref=uuid4(), birth_condition=condition)
            expected['OVI-' + str(child.pk)] = condition
        annulled = self.make_animal(self.owner, self.ranch, 'QA-ANNULLED')
        CriaParto.objects.create(birth=birth, animal=annulled, client_ref=uuid4(), birth_condition='LIVE')
        Animal.objects.filter(pk=annulled.pk).update(registry_status='ANNULLED')
        EstanciaAnimal.objects.filter(pk=self.stay.pk).update(status='ANNULLED')
        with patch('apps.reports.exports.MAX_ANIMALS_PER_PART', 1):
            manifest = self.create_payload(sections=['ANIMALS', 'REPRODUCTION'], fecha_corte=today.isoformat())
        self.assertEqual(len(manifest['parts']), 3)
        self.assertEqual({row['birth_ref'] for row in manifest['crias_parto']}, {'OVI-B-' + str(birth.pk)})
        self.assertEqual({row['animal_ref']: row['condicion_nacimiento'] for row in manifest['crias_parto']}, expected)
        births = []
        for part in manifest['parts']:
            response = self.client.post(part['download'], {'part_number': part['part_number']}, format='json')
            self.assertEqual(response.status_code, 200, response.content)
            workbook = load_workbook(BytesIO(response.content), read_only=True, data_only=True)
            try:
                rows = iter(workbook['Partos'].values)
                columns = next(rows)
                births.extend(dict(zip(columns, row)) for row in rows)
            finally:
                workbook.close()
        self.assertEqual(len(births), 1)
        self.assertEqual((births[0]['nacidos_vivos'], births[0]['mortinatos']), (1, 1))
        self.assertEqual(set(json.loads(births[0]['crias_refs'])), set(expected))

    def test_unknown_fields_and_duplicate_sections_are_rejected(self):
        base = {"operation_id": str(uuid4()), "sections": ["ANIMALS"], "fecha_corte": self.cut.isoformat()}
        self.assertEqual(self.client.post(self.path, {**base, "incluir_secretos": True}, format="json").status_code, 400)
        self.assertEqual(self.client.post(self.path, {**base, "sections": ["ANIMALS", "ANIMALS"]}, format="json").status_code, 400)
