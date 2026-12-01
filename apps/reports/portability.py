"""Bounded XLSX fragments and authorized, stable evidence references."""
import json
from io import BytesIO
from zipfile import ZipFile
from rest_framework.exceptions import ValidationError


def bounded_rows(rows):
    # Reserve room for metadata, the dictionary and XML escaping. A row is never
    # truncated; large event collections split independently of animal counts.
    fragment = {name: [] for name in rows}
    count, size = 0, 0
    for name, values in rows.items():
        for row in values:
            row_size = len(json.dumps(row, ensure_ascii=False, default=str).encode("utf-8"))
            if row_size > 500_000:
                raise ValidationError({"export": "Una fila supera el límite de un fragmento; revisa su tamaño."})
            if count and (count >= 3500 or size + row_size > 500_000):
                yield fragment
                fragment = {sheet: [] for sheet in rows}
                count, size = 0, 0
            fragment[name].append(row)
            count += 1
            size += row_size
    yield fragment


def assert_part_limits(payload):
    with ZipFile(BytesIO(payload)) as archive:
        expanded = sum(item.file_size for item in archive.infolist())
    if len(payload) > 10_000_000 or expanded > 20_000_000:
        raise ValidationError({"export": "El fragmento excede los límites de XLSX; no se emitió un archivo truncado."})


def evidence_manifest(ranch_id, animal_ids, sections):
    if "ANIMALS" not in sections:
        return []
    from apps.animals.models import Animal
    from apps.storage.models import EvidenceFile
    ids = Animal.objects.filter(pk__in=animal_ids).values_list("evidence__pk", flat=True)
    return [{"file_id": str(item.pk), "version": item.version, "status": item.status,
        "sha256": item.sha256, "content_type": item.content_type, "bytes": item.size_bytes,
        "download": f"/api/v1/files/{item.pk}/download/", "authentication_required": True}
        for item in EvidenceFile.objects.filter(ranch_id=ranch_id, pk__in=ids).order_by("pk")]
