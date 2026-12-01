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
from apps.ranches.services import audit_snapshot, lock_ranch, operation_replay, confirm_operation

from .models import DataExport, DataExportPart
from .portability import bounded_rows, evidence_manifest

SCHEMA_VERSION = "DOC-005-1.0"
SECTION_PERMISSION = {
    "ANIMALS": ("animal.read", "INVENTORY"),
    "STAYS": ("animal.read", "IDENTIFICATION"),
    "MEASUREMENTS": ("measurement.read", "MEASUREMENTS"),
    "REPRODUCTION": ("reproduction.read", "REPRODUCTION"),
    "HEALTH": ("health.read", "HEALTH"),
    "FINANCES": ("finance.read", "FINANCES"),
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


def _rows_for_group(*args, **kwargs):
    from .doc005 import rows_for_group
    return rows_for_group(*args, **kwargs)


def _build_xlsx(*args, **kwargs):
    from .doc005 import build_workbook
    return build_workbook(*args, **kwargs)


@transaction.atomic
def create_export(actor, ranch_id, values, request_id):
    sections = values["sections"]
    authorize_export(actor, ranch_id, sections, creating=True)
    ranch = lock_ranch(ranch_id)
    authorize_export(actor, ranch_id, sections, creating=True)
    fingerprint, replay = operation_replay(actor, "DATA_EXPORT", values, str(ranch_id))
    if replay is not None:
        return replay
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
    from apps.imports.models import ImportTemplateOrigin
    from datetime import datetime, time
    from zoneinfo import ZoneInfo
    context = {"version_plantilla": "1.0", "ranch_id": str(ranch.pk),
        "fecha_corte": datetime.combine(cutoff, time.max, ZoneInfo(ranch.timezone)).isoformat(),
        "zona_horaria": ranch.timezone, "usuario_exportador": str(actor.public_id),
        "condicion_copia": "EXPORTACION_AUTORIZADA", "origen": "OVI-EXPORT-" + str(bundle.pk),
        "version_conjunto": str(bundle.version), "fuente_srs": "DOC-005", "fuente_datos": "OviApp"}
    context["_resource_versions"] = {str(animal.pk): animal.version for animal in Animal.objects.filter(pk__in=authorized_ids)}
    origin_record = ImportTemplateOrigin.objects.create(ranch=ranch, origin=context["origen"], template_version="1.0", context=context)
    all_counts = defaultdict(int)
    fragments = []
    for group_number, animal_group in enumerate(groups, 1):
        rows = _rows_for_group(ranch.pk, cutoff, (start, end), animal_group, set(sections),
            include_ranch_events=group_number == 1, selected_only=requested is not None)
        from .doc005 import remember_source_rows
        remember_source_rows(context, rows)
        fragments.extend((animal_group, fragment) for fragment in bounded_rows(rows))
    origin_record.context = context
    origin_record.save(update_fields=["context"])
    for number, (animal_group, rows) in enumerate(fragments, 1):
        meta = {**{key: value for key, value in context.items() if not key.startswith("_")}, "export_id": str(bundle.pk), "emitido_en": emitted.isoformat(), "alcance": {"tipo": "RANCH", "ranch_id": str(ranch.pk)},
                "ranch_name": ranch.name, "fecha_corte": context["fecha_corte"], "timezone": ranch.timezone,
                "exporter_id": str(actor.public_id), "sections": sections, "part_number": number, "part_count": len(fragments),
                "animal_ids": [str(item) for item in animal_group], "version_plantilla": "1.0", "zona_horaria": ranch.timezone,
                "usuario_exportador": str(actor.public_id), "condicion_copia": "EXPORTACION_AUTORIZADA", "version_conjunto": str(bundle.version)}
        payload, data_hash, workbook_meta = _build_xlsx(meta, rows)
        from .portability import assert_part_limits
        assert_part_limits(payload)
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
        "parts": part_manifests, "evidencias": evidence_manifest(ranch.pk, authorized_ids, sections),
        "limites_por_parte": {"filas": 5000, "bytes": 10000000, "bytes_descomprimidos": 20000000}}
    from .doc005 import complementary_manifest
    bundle.manifest.update(complementary_manifest(ranch.pk, authorized_ids, sections, cutoff, ranch.timezone, requested is not None))
    bundle.manifest["origen"] = context["origen"]
    bundle.save(update_fields=["manifest", "updated_at"])
    audit_snapshot(bundle, "CREATE", actor, ranch, None, request_id, bundle.manifest)
    confirm_operation(actor, ranch, "DATA_EXPORT", values, fingerprint, bundle, bundle.manifest)
    return bundle.manifest


def get_export(actor, ranch_id, export_id):
    bundle = DataExport.objects.filter(pk=export_id, ranch_id=ranch_id).first()
    if bundle is None:
        raise NotFound()
    authorize_export(actor, ranch_id, bundle.sections)
    if bundle.author_id != actor.pk:
        raise NotFound()
    return bundle


def get_part(actor, ranch_id, export_id, part_number):
    bundle = get_export(actor, ranch_id, export_id)
    part = bundle.parts.filter(part_number=part_number).first()
    if part is None:
        raise NotFound()
    return part
