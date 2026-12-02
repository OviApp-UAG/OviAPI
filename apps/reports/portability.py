"""Bounded export fragments and authorized, stable evidence references."""
import json
from io import BytesIO
from zipfile import ZipFile
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError


MAX_MANIFEST_RECORDS = 1_000
MAX_MANIFEST_PART_BYTES = 256_000
MANIFEST_COLLECTIONS = ('historial', 'relaciones', 'evidencias', 'eventos_reproductivos', 'crias_parto',
                        'gestaciones', 'pagos_financieros')


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':')).encode('utf-8')


def manifest_fragments(export_id, cutoff, field, records):
    """Divide una colección conservando el orden y los bytes exactos para verificar la huella."""
    prefix = _json_bytes({'export_id': str(export_id), 'fecha_corte': cutoff, 'field': field})[:-1] + b',"records":['
    suffix = b']}'
    overhead = len(prefix) + len(suffix)
    rows, size = [], overhead
    for record in records:
        encoded = _json_bytes(record)
        if overhead + len(encoded) > MAX_MANIFEST_PART_BYTES:
            raise ValidationError({'export': 'Un registro del manifiesto supera el límite de un fragmento.'})
        if rows and (len(rows) >= MAX_MANIFEST_RECORDS or size + 1 + len(encoded) > MAX_MANIFEST_PART_BYTES):
            yield prefix + b','.join(rows) + suffix, len(rows)
            rows, size = [], overhead
        size += len(encoded) + bool(rows)
        rows.append(encoded)
    if rows:
        yield prefix + b','.join(rows) + suffix, len(rows)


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


def evidence_manifest(actor, ranch_id, animal_ids, sections, cut):
    from django.db.models import Q
    from apps.storage.models import EvidenceLink
    from apps.storage.services import consultar_archivo

    targets = Q(pk__in=[])
    if "ANIMALS" in sections:
        targets |= Q(animal_id__in=animal_ids, purpose__in=('ANIMAL', 'PURCHASE', 'FILIATION', 'GENETIC'))
    if "STAYS" in sections:
        targets |= Q(animal_id__in=animal_ids, purpose__in=('MOVEMENT', 'SALE'))
    if "REPRODUCTION" in sections:
        targets |= Q(birth__mother_id__in=animal_ids, birth__effective_date__lte=cut.date(), birth__status='CONFIRMED')
        targets |= Q(animal_id__in=animal_ids, purpose__in=('CLINICAL', 'REPRODUCTIVE_ASSESSMENT'))
    links = EvidenceLink.objects.filter(
        targets, ranch_id=ranch_id, file__ranch_id=ranch_id, file__status='AVAILABLE',
        file__confirmed_at__lte=cut, linked_at__lte=cut,
    ).filter(Q(unlinked_at__isnull=True) | Q(unlinked_at__gt=cut))
    manifest = {}
    for file_id, animal_id, birth_id, purpose in links.order_by('file_id', 'pk').values_list(
            'file_id', 'animal_id', 'birth_id', 'file__purpose'):
        if file_id not in manifest:
            try:
                item = consultar_archivo(actor, file_id)
            except (NotFound, PermissionDenied):
                continue
            manifest[file_id] = {
                "file_id": item["id"], "version": item["version"], "status": item["status"],
                "purpose": purpose,
                "sha256": item["sha256"], "content_type": item["content_type"], "bytes": item["size_bytes"],
                "download": f"/api/v1/files/{file_id}/download/", "authentication_required": True, "refs": [],
            }
        manifest[file_id]["refs"].append({"type": "ANIMAL" if animal_id else "BIRTH", "id": str(animal_id or birth_id)})
    return list(manifest.values())
