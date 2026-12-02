"""Servicios de snapshot, serialización y huellas para API-053."""
import hashlib
from collections import defaultdict
from itertools import chain

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.animals.models import Animal
from apps.core.domain import ranch_today, require_access
from apps.ranches.services import audit_snapshot, lock_ranch, operation_replay, confirm_operation

from .models import DataExport, DataExportPart
from .portability import MANIFEST_COLLECTIONS, bounded_rows, evidence_manifest, manifest_fragments

SCHEMA_VERSION = "DOC-005-1.0"
SECTION_PERMISSION = {
    "ANIMALS": (("animal.read", "INVENTORY"), ("animal.read", "IDENTIFICATION"),
                ("animal.read", "FILIATION")),
    "STAYS": (("animal.read", "INVENTORY"), ("movement.read", "PROCEDURES")),
    "MEASUREMENTS": (("measurement.read", "INVENTORY"),),
    "REPRODUCTION": (("reproduction.read", "REPRODUCTION"), ("birth.read", "BIRTHS")),
    "HEALTH": (("health.read", "HEALTH"),),
    "FINANCES": (("finance.view", "FINANCE"),),
}
MAX_ANIMALS_PER_PART = 500


def authorize_export(actor, ranch_id, sections, *, creating=False, institutional_association_id=None):
    from apps.accounts.access_policy import PermissionCode

    require_access(actor, ranch_id, PermissionCode.EXPORT_READ_ALLOWED,
                   institutional_association_id=institutional_association_id)
    if creating:
        require_access(actor, ranch_id, PermissionCode.EXPORT_EXECUTE)
    for section in sections:
        for code, access_section in SECTION_PERMISSION[section]:
            require_access(actor, ranch_id, PermissionCode(code), section=access_section,
                           institutional_association_id=institutional_association_id)


def _rows_for_group(*args, **kwargs):
    from .doc005 import rows_for_group
    return rows_for_group(*args, **kwargs)


def _build_xlsx(*args, **kwargs):
    from .doc005 import build_workbook
    return build_workbook(*args, **kwargs)


def _add_manifest_parts(bundle, manifest):
    parts, fields = [], {}
    next_number = len(manifest['parts']) + 1
    for field in MANIFEST_COLLECTIONS:
        records = manifest.get(field, [])
        fragments = manifest_fragments(bundle.pk, manifest['fecha_corte'], field, records)
        first = next(fragments, None)
        second = next(fragments, None)
        if second is None:
            continue
        numbers = []
        offset = 0
        for payload, count in chain((first, second), fragments):
            part = DataExportPart.objects.create(
                export=bundle, part_number=next_number, filename=f'oviapp-export-{bundle.pk}-manifest-{next_number}.json',
                content_type='application/json', sha256=hashlib.sha256(payload).hexdigest(),
                byte_size=len(payload), content=payload,
            )
            parts.append({'part_number': part.part_number, 'filename': part.filename, 'content_type': part.content_type,
                'bytes': part.byte_size, 'sha256': part.sha256, 'field': field, 'offset': offset, 'records': count,
                'download': f'/api/v1/ranches/{bundle.ranch_id}/exports/{bundle.pk}/download/'})
            numbers.append(part.part_number)
            next_number += 1
            offset += count
        fields[field] = {'records': len(records), 'parts': numbers}
        del manifest[field]
    if fields:
        manifest.update(manifest_parts=parts, fragmented_fields=fields)


@transaction.atomic
def create_export(actor, ranch_id, values, request_id):
    from datetime import datetime, time
    from zoneinfo import ZoneInfo
    from .doc005 import export_stays_at_cut

    sections = values["sections"]
    authorize_export(actor, ranch_id, sections, creating=True)
    fingerprint, replay = operation_replay(actor, "DATA_EXPORT", values, str(ranch_id), ranch_id=ranch_id)
    ranch = lock_ranch(ranch_id)
    authorize_export(actor, ranch_id, sections, creating=True)
    if replay is not None:
        return replay
    cutoff = values["fecha_corte"]
    if cutoff > ranch_today(ranch):
        raise ValidationError({"fecha_corte": "El corte no puede estar en el futuro."})
    start, end = values.get("fecha_desde"), values.get("fecha_hasta")
    if (start and start > cutoff) or (end and end > cutoff) or (start and end and start > end):
        raise ValidationError({"fecha_hasta": "El periodo debe estar ordenado y contenido en fecha_corte."})
    cut_at = datetime.combine(cutoff, time.max, ZoneInfo(ranch.timezone))
    ids_query = export_stays_at_cut(ranch.pk, cut_at).values_list('animal_id', flat=True).distinct()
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
    context = {"version_plantilla": "1.0", "ranch_id": str(ranch.pk),
        "fecha_corte": cut_at.isoformat(),
        "zona_horaria": ranch.timezone, "usuario_exportador": str(actor.public_id),
        "condicion_copia": "EXPORTACION_AUTORIZADA", "origen": "OVI-EXPORT-" + str(bundle.pk),
        "version_conjunto": str(bundle.version), "fuente_srs": "DOC-005", "fuente_datos": "OviApp"}
    context["_resource_versions"] = {
        str(animal.pk): animal.version for animal in Animal.objects.filter(pk__in=authorized_ids)
        if animal.version == 1 or animal.updated_at <= cut_at
    }
    files = evidence_manifest(actor, ranch.pk, authorized_ids, sections, cut_at)
    evidence_by_target = {
        (target["type"], target["id"]): file["file_id"]
        for file in files for target in file["refs"]
        if target['type'] != 'BIRTH' or file['purpose'] == 'BIRTH'
    }
    origin_record = ImportTemplateOrigin.objects.create(ranch=ranch, origin=context["origen"], template_version="1.0", context=context)
    all_counts = defaultdict(int)
    fragments = []
    for group_number, animal_group in enumerate(groups, 1):
        rows = _rows_for_group(ranch.pk, cutoff, (start, end), animal_group, set(sections),
            include_ranch_events=group_number == 1, selected_only=requested is not None,
            scope_animal_ids=authorized_ids, cut_at=cut_at, evidence=evidence_by_target)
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
        "parts": part_manifests, "evidencias": files,
        "limites_por_parte": {"filas": 5000, "bytes": 10000000, "bytes_descomprimidos": 20000000}}
    from .doc005 import complementary_manifest
    bundle.manifest.update(complementary_manifest(
        ranch.pk, authorized_ids, sections, cutoff, ranch.timezone, requested is not None, start=start, end=end,
    ))
    bundle.manifest["origen"] = context["origen"]
    _add_manifest_parts(bundle, bundle.manifest)
    bundle.save(update_fields=["manifest", "updated_at"])
    operation = confirm_operation(actor, ranch, "DATA_EXPORT", values, fingerprint, bundle, bundle.manifest)
    audit_snapshot(bundle, "CREATE", actor, ranch, operation, request_id, {
        'fecha_corte': bundle.manifest['fecha_corte'], 'schema_version': SCHEMA_VERSION, 'sections': sections,
        'row_counts': dict(all_counts), 'xlsx_part_count': len(part_manifests),
        'manifest_part_count': len(bundle.manifest.get('manifest_parts', ())),
    })
    return bundle.manifest


def get_export(actor, ranch_id, export_id, *, institutional_association_id=None):
    bundle = DataExport.objects.filter(pk=export_id, ranch_id=ranch_id, author=actor).first()
    if bundle is None:
        raise NotFound()
    authorize_export(actor, ranch_id, bundle.sections, institutional_association_id=institutional_association_id)
    return bundle


def get_part(actor, ranch_id, export_id, part_number, *, include_content=True, institutional_association_id=None):
    bundle = get_export(actor, ranch_id, export_id, institutional_association_id=institutional_association_id)
    parts = bundle.parts.all() if include_content else bundle.parts.defer("content")
    part = parts.filter(part_number=part_number).first()
    if part is None:
        raise NotFound()
    return part
