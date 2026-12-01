"""Servicios de snapshot, serialización y huellas para API-053."""
import hashlib
import json
from collections import defaultdict
from io import BytesIO

from openpyxl import Workbook
from openpyxl.styles import Font, PatternFill
from openpyxl.utils import get_column_letter
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound

from apps.animals.models import Animal, EstanciaAnimal, FolioEstancia, IdentificadorAnimal, Medicion
from apps.animals.domain_models import Parentage, AnimalCatalogValue
from apps.core.domain import require_access
from apps.reproduction.models import EventoReproductivo, Gestacion, Parto
from apps.ranches.models import Ranch
from apps.ranches.services import audit_snapshot, lock_ranch

from .models import DataExport, DataExportPart

SCHEMA_VERSION = "oviapp-export-v1"
SECTION_PERMISSION = {
    "ANIMALS": ("animal.read", "INVENTORY"),
    "STAYS": ("animal.read", "IDENTIFICATION"),
    "MEASUREMENTS": ("measurement.read", "MEASUREMENTS"),
    "REPRODUCTION": ("reproduction.read", "REPRODUCTION"),
}
MAX_ANIMALS_PER_PART = 500


def authorize_export(actor, ranch_id, sections, *, creating=False):
    from apps.accounts.access_policy import PermissionCode

    require_access(actor, ranch_id, PermissionCode.EXPORT_READ_ALLOWED)
    if creating:
        require_access(actor, ranch_id, PermissionCode.EXPORT_EXECUTE)
    for section in sections:
        code, access_section = SECTION_PERMISSION[section]
        require_access(actor, ranch_id, PermissionCode(code), section=access_section)
        if section == "ANIMALS":
            # La sección mezcla identidad y ficha básica: ambas áreas deben estar visibles.
            require_access(actor, ranch_id, PermissionCode.ANIMAL_READ, section="IDENTIFICATION")


def _rows_for_group(ranch_id, cut, dates, animal_ids, sections):
    rows = {}
    latest_entry = min(cut, dates[1]) if dates[1] else cut
    stays = list(EstanciaAnimal.objects.filter(
        ranch_id=ranch_id, animal_id__in=animal_ids, entry_date__lte=latest_entry,
    ).exclude(status="ANNULLED").exclude(exit_date__lt=dates[0] if dates[0] else "1900-01-01").select_related("corral"))
    if sections.intersection({"ANIMALS", "STAYS", "MEASUREMENTS", "REPRODUCTION"}):
        all_animal_ids = set(animal_ids)
    else:
        all_animal_ids = set()
    by_animal = defaultdict(list)
    for stay in stays:
        by_animal[stay.animal_id].append(stay)
    current_stay = {
        animal_id: sorted(items, key=lambda item: (item.entry_date, item.created_at, str(item.pk)))[-1]
        for animal_id, items in by_animal.items()
        if any(item.entry_date <= cut and (item.exit_date is None or item.exit_date >= cut) for item in items)
    }
    animals = {obj.pk: obj for obj in Animal.objects.filter(pk__in=all_animal_ids)}
    if "ANIMALS" in sections:
        current_ids = set(current_stay)
        folios = {}
        for item in FolioEstancia.objects.filter(estancia_id__in=[stay.pk for stay in current_stay.values()], status="EFFECTIVE",
                                                  valid_from__date__lte=cut).filter(Q(valid_until__isnull=True) | Q(valid_until__date__gt=cut)):
            folios[item.estancia_id] = item.folio
        identifiers = defaultdict(list)
        for item in IdentificadorAnimal.objects.filter(ranch_id=ranch_id, animal_id__in=current_ids, status="ACTIVE"):
            identifiers[item.animal_id].append(item.valor)
        rows["Animales"] = [
            [str(animal.pk), str(identifiers[animal_id][0]) if identifiers[animal_id] else "", folios.get(current_stay[animal_id].pk, ""),
             animal.sex, animal.breed_code, animal.color_code, current_stay[animal_id].entry_date.isoformat(),
             animal.birth_date.isoformat() if animal.birth_date else "", animal.registry_status]
            for animal_id, animal in sorted(animals.items(), key=lambda pair: str(pair[0])) if animal_id in current_stay
        ]
    if "STAYS" in sections:
        rows["Estancias"] = [[str(stay.pk), str(stay.animal_id), stay.entry_date.isoformat(), stay.entry_reason,
                              stay.exit_date.isoformat() if stay.exit_date else "", stay.status,
                              stay.entry_lactation or "", stay.corral.name if stay.corral_id else ""]
                             for stay in stays]
    if "MEASUREMENTS" in sections:
        measurements = Medicion.objects.filter(stay_id__in=[stay.pk for stay in stays], effective_date__lte=cut)
        if dates[0]:
            measurements = measurements.filter(effective_date__gte=dates[0])
        if dates[1]:
            measurements = measurements.filter(effective_date__lte=dates[1])
        rows["Mediciones"] = [[str(item.pk), str(item.animal_id), str(item.stay_id), item.type,
                               item.value, item.unit, item.effective_date.isoformat()]
                              for item in measurements.order_by("effective_date", "pk")]
    if "REPRODUCTION" in sections:
        births = Parto.objects.filter(ranch_id=ranch_id, mother_id__in=animal_ids, effective_date__lte=cut).exclude(status="ANNULLED")
        if dates[0]: births = births.filter(effective_date__gte=dates[0])
        if dates[1]: births = births.filter(effective_date__lte=dates[1])
        reproduction = [["BIRTH", str(item.pk), str(item.mother_id), item.effective_date.isoformat(), item.status,
                         item.registration_kind, str(item.pregnancy_id or ""), item.crias.count()]
                        for item in births.order_by("effective_date", "pk")]
        events = EventoReproductivo.objects.filter(ranch_id=ranch_id, effective_date__lte=cut)
        if dates[0]: events = events.filter(effective_date__gte=dates[0])
        if dates[1]: events = events.filter(effective_date__lte=dates[1])
        reproduction.extend([["EVENT", str(item.pk), "", item.effective_date.isoformat(), item.type, "", "", ""]
                             for item in events.order_by("effective_date", "pk")])
        pregnancies = Gestacion.objects.filter(ranch_id=ranch_id, mother_id__in=animal_ids, created_at__date__lte=cut)
        if dates[0]: pregnancies = pregnancies.filter(created_at__date__gte=dates[0])
        if dates[1]: pregnancies = pregnancies.filter(created_at__date__lte=dates[1])
        reproduction.extend([["PREGNANCY", str(item.pk), str(item.mother_id), item.created_at.date().isoformat(),
                              item.status, "", str(item.breeding_event_id or ""), ""] for item in pregnancies.order_by("created_at", "pk")])
        rows["Reproduccion"] = reproduction
    if "ANIMALS" in sections:
        related = Parentage.objects.filter(ranch_id=ranch_id, animal_id__in=animal_ids, active=True,
                                           kind="INTERNAL", parent_id__in=animal_ids)
        rows["Relaciones"] = [[str(item.animal_id), item.role, str(item.parent_id), item.certainty]
                              for item in related.order_by("animal_id", "role")]
        catalog_codes = set()
        for animal in animals.values():
            catalog_codes.add(("BREED", animal.breed_code, animal.breed_catalog_version))
            catalog_codes.add(("COLOR", animal.color_code, animal.color_catalog_version))
        catalogs = AnimalCatalogValue.objects.filter(active=True)
        rows["Catalogos"] = [[item.kind, item.code, item.version, item.label] for item in catalogs
                             if (item.kind, item.code, item.version) in catalog_codes]
    return rows


def _build_xlsx(metadata, rows):
    headers = {
        "Animales": ["id_oviapp", "id_externo", "folio", "sexo", "raza_codigo", "color_codigo", "fecha_ingreso", "fecha_nacimiento", "estado_registro"],
        "Estancias": ["id_oviapp", "animal_id", "fecha_ingreso", "motivo_ingreso", "fecha_salida", "estado", "lactacion_ingreso", "corral"],
        "Mediciones": ["id_oviapp", "animal_id", "estancia_id", "tipo", "valor", "unidad", "fecha_medicion"],
        "Reproduccion": ["tipo", "id_oviapp", "animal_id", "fecha", "estado_o_evento", "clase_registro", "referencia", "crias"],
        "Relaciones": ["animal_id", "rol", "progenitor_id", "certeza"],
        "Catalogos": ["tipo", "codigo", "version", "nombre"],
    }
    digest = hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str).encode()).hexdigest()
    meta = {**metadata, "schema_version": SCHEMA_VERSION, "data_sha256": digest,
            "conteos": {name: len(items) for name, items in rows.items()},
            "faltantes": {"evidencias": "No se incluyen archivos de evidencia; requieren el servicio autenticado de archivos."}}
    wb = Workbook()
    ws = wb.active
    ws.title = "Metadatos"
    for key, value in meta.items():
        ws.append([key, json.dumps(value, ensure_ascii=False) if isinstance(value, (dict, list)) else value])
    ws.sheet_state = "veryHidden"
    ws.protection.sheet = True
    for name, data in rows.items():
        sheet = wb.create_sheet(name)
        sheet.append(headers[name])
        for row in data:
            sheet.append(row)
            for cell in sheet[sheet.max_row]:
                if isinstance(cell.value, str) and cell.value.startswith("="):
                    cell.data_type = "s"
        sheet.freeze_panes = "A2"
        sheet.auto_filter.ref = sheet.dimensions
        for cell in sheet[1]:
            cell.font = Font(bold=True, color="FFFFFF")
            cell.fill = PatternFill("solid", fgColor="1F4E78")
        for column in sheet.columns:
            length = min(48, max(12, max(len(str(cell.value or "")) for cell in list(column)[:100]) + 2))
            sheet.column_dimensions[get_column_letter(column[0].column)].width = length
    wb.security.lockStructure = True
    output = BytesIO()
    wb.save(output)
    return output.getvalue(), digest, meta


@transaction.atomic
def create_export(actor, ranch_id, values, request_id):
    sections = values["sections"]
    authorize_export(actor, ranch_id, sections, creating=True)
    ranch = lock_ranch(ranch_id)
    authorize_export(actor, ranch_id, sections, creating=True)
    cutoff = values["fecha_corte"]
    start, end = values.get("fecha_desde"), values.get("fecha_hasta")
    if (start and start > cutoff) or (end and end > cutoff) or (start and end and start > end):
        from rest_framework.exceptions import ValidationError
        raise ValidationError({"fecha_hasta": "El periodo debe estar ordenado y contenido en fecha_corte."})
    ids_query = EstanciaAnimal.objects.filter(ranch=ranch, entry_date__lte=cutoff).exclude(status="ANNULLED").values_list("animal_id", flat=True).distinct()
    authorized_ids = set(ids_query)
    requested = values.get("animal_ids")
    if requested is not None:
        if not set(requested).issubset(authorized_ids):
            raise NotFound()
        authorized_ids &= set(requested)
    grouped_ids = sorted(authorized_ids, key=str)
    groups = [grouped_ids[i:i + MAX_ANIMALS_PER_PART] for i in range(0, len(grouped_ids), MAX_ANIMALS_PER_PART)] or [[]]
    bundle = DataExport.objects.create(ranch=ranch, author=actor, sections=sections, cut_at=cutoff, date_from=start, date_to=end)
    part_manifests = []
    emitted = timezone.now()
    all_counts = defaultdict(int)
    for number, animal_group in enumerate(groups, 1):
        rows = _rows_for_group(ranch.pk, cutoff, (start, end), animal_group, set(sections))
        meta = {"export_id": str(bundle.pk), "emitido_en": emitted.isoformat(), "alcance": {"tipo": "RANCH", "ranch_id": str(ranch.pk)},
                "ranch_name": ranch.name, "fecha_corte": cutoff.isoformat(), "timezone": ranch.timezone,
                "exporter_id": str(actor.public_id), "sections": sections, "part_number": number, "part_count": len(groups),
                "animal_ids": [str(item) for item in animal_group]}
        payload, data_hash, workbook_meta = _build_xlsx(meta, rows)
        digest = hashlib.sha256(payload).hexdigest()
        part = DataExportPart.objects.create(export=bundle, part_number=number, filename=f"oviapp-export-{bundle.pk}-part-{number}.xlsx",
            sha256=digest, byte_size=len(payload), content=payload)
        part_manifests.append({"part_number": part.part_number, "filename": part.filename, "content_type": part.content_type,
                               "bytes": part.byte_size, "sha256": digest, "data_sha256": data_hash,
                               "download": f"/api/v1/ranches/{ranch.pk}/exports/{bundle.pk}/download/"})
        for name, count in workbook_meta["conteos"].items():
            all_counts[name] += count
    bundle.manifest = {"id": str(bundle.pk), "version": bundle.version, "alcance": {"tipo": "RANCH", "ranch_id": str(ranch.pk)},
        "fecha_corte": cutoff.isoformat(), "emitido_en": emitted.isoformat(), "schema_version": SCHEMA_VERSION,
        "sections": sections, "conteos": dict(all_counts), "faltantes": {"evidencias": "No se incluyen archivos; requieren el servicio autenticado de archivos."},
        "parts": part_manifests}
    bundle.save(update_fields=["manifest", "updated_at"])
    audit_snapshot(bundle, "CREATE", actor, ranch, None, request_id, bundle.manifest)
    return bundle.manifest


def get_export(actor, ranch_id, export_id):
    bundle = DataExport.objects.filter(pk=export_id, ranch_id=ranch_id).first()
    if bundle is None:
        raise NotFound()
    authorize_export(actor, ranch_id, bundle.sections)
    return bundle


def get_part(actor, ranch_id, export_id, part_number):
    bundle = get_export(actor, ranch_id, export_id)
    part = bundle.parts.filter(part_number=part_number).first()
    if part is None:
        raise NotFound()
    return part
