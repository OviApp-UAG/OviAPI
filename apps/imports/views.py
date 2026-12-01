import json
import uuid
from collections import Counter
from datetime import date
from datetime import timedelta
from django.utils import timezone
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.core.exceptions import ValidationError as ModelValidationError
from django.shortcuts import get_object_or_404
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotAuthenticated, NotFound, ValidationError
from rest_framework.parsers import FormParser, MultiPartParser
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.access_policy import PermissionCode
from apps.animals.models import EstanciaAnimal, FolioEstancia
from apps.core.domain import require_access, session_device, write_operation
from apps.core.exceptions import IdempotencyConflict, VersionConflict
from apps.accounts.services import _advisory_lock
from apps.core.pagination import StrictPageNumberPagination
from apps.core.responses import request_id_for
from apps.ranches.models import Ranch
from apps.ranches.services import metadata as metadata_for
from apps.auditing.services import ambito_rancho, registrar_auditoria

from .models import IMPORT_EVIDENCE_PENDING_CODE, ImportAppliedIdentity, ImportBirthEvidence, ImportSimulation, ImportUnit, ImportTemplateOrigin
from .workbook import MAX_COMPRESSED, REQUIRED, SHEETS, read_workbook, stable_key
from .preview import preview_additional_row
from apps.accounts.serializers import StrictSerializer, UUID4Field, instant
from apps.ranches.serializers import OperationId
from apps.core.versioning import BaseVersionField
from .adapters import RESULT_ACCESS, RESULT_OPERATIONS, apply_additional_unit, payload_fingerprint, group_birth_units, stable_id, update_animal, purchase_from_row, _parent, original_export_result, resolve_animal
from apps.ranches.services import operation_replay, confirm_operation


class SimulationInput(StrictSerializer):
    template_version = serializers.ChoiceField(choices=["1.0"])
    operation_id = OperationId()
    file = serializers.FileField(write_only=True)


class ConfirmInput(StrictSerializer):
    unit_ids = serializers.ListField(child=UUID4Field(), allow_empty=False, max_length=5000)
    simulation_version = BaseVersionField()
    operation_id = OperationId()
    base_version = BaseVersionField()

    def validate_unit_ids(self, values):
        if len(set(values)) != len(values):
            raise serializers.ValidationError("No se permiten unidades repetidas.", code="invalid_value")
        return values


def _counts(units):
    counts = {"valid_units": 0, "invalid_units": 0, "review_units": 0, "applied_units": 0, "duplicate_units": 0, "rejected_units": 0}
    for unit in units:
        if unit.status == "VALID": counts["valid_units"] += 1
        elif unit.status == "INVALID": counts["invalid_units"] += 1
        elif unit.status == "NEEDS_REVIEW": counts["review_units"] += 1
        elif unit.status == "APPLIED": counts["applied_units"] += 1
        elif unit.status == "SKIPPED_DUPLICATE": counts["duplicate_units"] += 1
        elif unit.status == "REJECTED": counts["rejected_units"] += 1
    return counts


def _simulation_data(simulation):
    units = list(simulation.units.all())
    counts = _counts(units)
    return {"id": str(simulation.pk), "version": simulation.version, "status": simulation.status,
            "template_version": simulation.template_version, "summary_counts": counts,
            **counts, "total_units": len(units), "rejected_units": counts['invalid_units'] + counts['rejected_units'],
            "summary": simulation.summary_counts}


def _validate_unit_status(value):
    if value not in {"VALID", "INVALID", "NEEDS_REVIEW", "APPLIED", "SKIPPED_DUPLICATE", "REJECTED"}:
        raise ValidationError("Estado de unidad no válido.", code="invalid_value")


def _validate_sheet(value):
    if value not in SHEETS:
        raise ValidationError("Hoja no válida.", code="invalid_value")


def _problem(sheet, row, field, code, message):
    return {"sheet": sheet, "row": row, "field": field, "code": code, "message": message}


def _original_content(upload):
    upload.seek(0)
    return upload.read()


def _make_units(simulation, origin, contents):
    built = []
    source_rows = ImportTemplateOrigin.objects.get(ranch=simulation.ranch, origin=origin).context.get("_source_rows", {})
    animal_refs = {payload.get("id_externo") for _, payload in contents.get("Animales", []) if payload.get("id_externo")}
    birth_refs = set()
    for _, birth_payload in contents.get("Partos", []):
        try:
            refs = json.loads(birth_payload.get("crias_refs", "[]"))
            if isinstance(refs, list):
                birth_refs.update(ref for ref in refs if isinstance(ref, str))
        except (ValueError, TypeError):
            pass
    workbook_refs = animal_refs | birth_refs
    seen_folios = set()
    for sheet, rows in contents.items():
        if sheet in ("Metadatos", "Errores", "Catalogos"):
            continue
        identities = Counter(payload.get("id_externo") for _, payload in rows if payload.get("id_externo"))
        for row_number, payload in rows:
            errors = []
            external = payload.get("id_externo")
            repeated = external is not None and identities[external] > 1
            if repeated:
                errors.append(_problem(sheet, row_number, "id_externo", "POSSIBLE_DUPLICATE",
                    "La identidad externa está repetida en la misma hoja y requiere revisión."))
            if sheet in REQUIRED:
                for field in REQUIRED[sheet]:
                    if payload.get(field) in (None, ""):
                        errors.append(_problem(sheet, row_number, field, "REQUIRED", "Este campo es obligatorio."))
            if sheet == "Animales":
                if payload.get("condicion_nacimiento") and external not in birth_refs:
                    errors.append(_problem(sheet, row_number, "condicion_nacimiento", "INVALID_VALUE",
                        "La condición de nacimiento sólo corresponde a una cría referida por un parto del libro."))
                if payload.get("id_oviapp"):
                    try:
                        identity = uuid.UUID(str(payload["id_oviapp"]))
                        if not EstanciaAnimal.objects.filter(ranch=simulation.ranch, animal_id=identity).exclude(status="ANNULLED").exists():
                            raise ValueError
                    except (ValueError, TypeError):
                        errors.append(_problem(sheet, row_number, "id_oviapp", "NOT_FOUND", "La ficha no existe en el ámbito autorizado."))
                for field in ("sexo", "raza_codigo", "color_codigo", "propietario_ref"):
                    if not payload.get(field):
                        errors.append(_problem(sheet, row_number, field, "REQUIRED", "El alta requiere este dato o una declaración explícita de dato faltante."))
                folio = str(payload.get("folio", "")).strip().upper()
                identity_key = stable_key(origin, sheet, str(payload.get("id_externo") or f"row:{row_number}"))
                prior_identity = ImportAppliedIdentity.objects.filter(ranch=simulation.ranch, origin=origin, unit_key=identity_key).exists()
                if folio and folio in seen_folios:
                    errors.append(_problem(sheet, row_number, "folio", "POSSIBLE_DUPLICATE", "El folio está repetido en el libro y requiere revisión."))
                elif folio and not prior_identity and not payload.get("id_oviapp") and FolioEstancia.objects.filter(ranch=simulation.ranch, folio_normalizado=folio).exclude(status="ANNULLED").exists():
                    errors.append(_problem(sheet, row_number, "folio", "POSSIBLE_DUPLICATE", "El folio ya existe en el rancho y requiere revisión."))
                if folio:
                    seen_folios.add(folio)
                for field, kind in (("raza_codigo", "BREED"), ("color_codigo", "COLOR")):
                    code = payload.get(field)
                    if code:
                        from apps.animals.domain_models import AnimalCatalogValue
                        if not AnimalCatalogValue.objects.filter(kind=kind, code=code, version="1.0", active=True).exists():
                            errors.append(_problem(sheet, row_number, field, "INVALID_VALUE", "El código no pertenece al catálogo central vigente."))
                if payload.get("motivo_ingreso") not in ("COMPRA", "NACIMIENTO", "PURCHASE", "DONATION", "REGULARIZATION"):
                    errors.append(_problem(sheet, row_number, "motivo_ingreso", "INVALID_VALUE", "El motivo de ingreso no pertenece al catálogo v1."))
                if not payload.get("fecha_nacimiento") and not (payload.get("edad_anios") is not None and payload.get("edad_meses") is not None and payload.get("fecha_estimacion")):
                    errors.append(_problem(sheet, row_number, "fecha_nacimiento", "REQUIRED", "Se requiere nacimiento exacto o estimación completa de edad."))
                for field, maximum in (("edad_anios", 100), ("edad_meses", 11)):
                    if payload.get(field) is not None and (type(payload[field]) is not int or not 0 <= payload[field] <= maximum):
                        errors.append(_problem(sheet, row_number, field, "OUT_OF_RANGE", "La edad debe ser un entero en el rango admitido."))
            if sheet == "Pesos":
                ref = payload.get("animal_ref")
                if ref not in animal_refs and ref not in birth_refs:
                    try:
                        animal_id = uuid.UUID(str(ref))
                        if not EstanciaAnimal.objects.filter(ranch=simulation.ranch, animal_id=animal_id).exclude(status="ANNULLED").exists():
                            raise ValueError
                    except (ValueError, TypeError):
                        errors.append(_problem(sheet, row_number, "animal_ref", "NOT_FOUND", "La referencia no existe en el rancho ni en la hoja Animales."))
                try:
                    weight = Decimal(str(payload.get("peso_kg")))
                    if not weight.is_finite() or weight <= 0 or weight > Decimal("9999.99"):
                        raise InvalidOperation
                except (InvalidOperation, TypeError):
                    errors.append(_problem(sheet, row_number, "peso_kg", "OUT_OF_RANGE", "El peso debe ser un número positivo hasta 9999.99 kg."))
            date_fields = {"Animales": ("fecha_ingreso", "fecha_nacimiento", "fecha_estimacion"),
                "Partos": ("fecha_parto",), "Pesos": ("fecha_medicion",), "Sanidad": ("fecha_aplicacion", "proxima_fecha"),
                "Finanzas": ("fecha_hecho", "fecha_pago")}.get(sheet, ())
            for field in date_fields:
                if payload.get(field) in (None, ""):
                    continue
                try:
                    date.fromisoformat(str(payload[field]))
                except (ValueError, TypeError):
                    errors.append(_problem(sheet, row_number, field, "INVALID_FORMAT", "La fecha no es una fecha ISO válida."))
            unit_type = {"Animales": "ANIMAL_ROW", "Partos": "BIRTH_UNIT", "Pesos": "WEIGHT_ROW", "Sanidad": "HEALTH_ROW",
                         "Finanzas": "FINANCE_ROW", "Movimientos": "READ_ONLY_ROW"}[sheet]
            natural_key = f"\0diagnostic:{row_number}" if repeated or not external else external
            unit_key = stable_key(origin, sheet, str(natural_key))
            if unit_type in ("HEALTH_ROW", "FINANCE_ROW") and not errors:
                already_applied = ImportAppliedIdentity.objects.filter(ranch=simulation.ranch, origin=origin, unit_key=unit_key,
                    content_fingerprint=payload_fingerprint(payload)).exists()
                errors.extend(preview_additional_row(simulation, unit_type, sheet, row_number, payload, unit_key,
                    workbook_refs, source_rows.get(f"{sheet}:{external}"), already_applied))
            status = "INVALID" if any(error["code"] != "POSSIBLE_DUPLICATE" for error in errors) else ("NEEDS_REVIEW" if errors else "VALID")
            if sheet == "Movimientos":
                errors.append(_problem(sheet, row_number, "", "NEEDS_REVIEW", "El movimiento requiere confirmación en su flujo autorizado."))
                status = "NEEDS_REVIEW"
            if sheet == "Partos" and not errors:
                try:
                    children = json.loads(payload["crias_refs"])
                    if not isinstance(children, list) or not children:
                        raise ValueError
                    payload["crias_refs"] = children
                except (ValueError, TypeError, json.JSONDecodeError):
                    errors.append(_problem(sheet, row_number, "crias_refs", "INVALID_FORMAT", "Debe ser un arreglo JSON de referencias."))
                    status = "INVALID"
            unit = ImportUnit.objects.create(simulation=simulation, unit_key=unit_key,
                unit_type=unit_type, sheet_name=sheet, row_numbers=[row_number], status=status, payload=payload, errors=errors)
            built.append(unit)
    group_birth_units(simulation, built)
    return list(simulation.units.all())


class RanchImportsView(APIView):
    parser_classes = [MultiPartParser, FormParser]

    def post(self, request, ranch_id):
        ranch = get_object_or_404(Ranch, pk=ranch_id)
        require_access(request.user, ranch.pk, PermissionCode.DATA_IMPORT)
        parsed = SimulationInput(data=request.data)
        parsed.is_valid(raise_exception=True)
        upload = request.FILES.get("file")
        if upload is None:
            raise ValidationError({"file": "Este campo es obligatorio."})
        if upload.size > MAX_COMPRESSED:
            raise ValidationError({"file": serializers.ErrorDetail("Máximo 10 MB.", code="unsafe_workbook")})
        digest, metadata, contents = read_workbook(upload, ranch)
        operation_id = parsed.validated_data["operation_id"]
        with transaction.atomic():
            _advisory_lock("import-simulation", f"{ranch.pk}:{operation_id}")
            require_access(request.user, ranch.pk, PermissionCode.DATA_IMPORT)
            existing = ImportSimulation.objects.filter(ranch=ranch, operation_id=operation_id).first()
            if existing:
                if existing.actor_id != request.user.pk:
                    raise NotFound()
                if existing.file_sha256 != digest:
                    raise IdempotencyConflict()
                return Response(_simulation_data(existing), status=200)
            simulation = ImportSimulation.objects.create(ranch=ranch, operation_id=operation_id,
                template_version=parsed.validated_data["template_version"], file_sha256=digest,
                file_name=upload.name[:255], source_origin=metadata["origen"], actor=request.user,
                original_content=_original_content(upload), file_expires_at=timezone.now() + timedelta(days=30),
                issued_context=metadata,
                **metadata_for(request.user))
            units = _make_units(simulation, metadata["origen"], contents)
            summary = _counts(units)
            simulation.summary_counts = summary
            simulation.save(update_fields=["summary_counts", "updated_at"])
            registrar_auditoria(ambito=ambito_rancho(ranch), recurso=simulation, accion="CREATE", actor=request.user,
                despues={"status": simulation.status, "file_sha256": digest, "unit_count": len(units)}, version_despues=1,
                request_id=request_id_for(request))
        result = _simulation_data(simulation)
        result["summary_counts"] = summary
        result["units"] = [{"id": str(unit.pk), "sheet": unit.sheet_name, "rows": unit.row_numbers,
                            "unit_type": unit.unit_type, "status": unit.status, "errors": unit.errors} for unit in units]
        return Response(result, status=201)


class ImportDetailView(APIView):
    def get(self, request, ranch_id, import_id):
        from apps.synchronization.models import Operacion

        require_access(request.user, ranch_id, PermissionCode.DATA_IMPORT)
        simulation = get_object_or_404(ImportSimulation, pk=import_id, ranch_id=ranch_id)
        data = _simulation_data(simulation)
        last_confirmation = Operacion.objects.filter(
            kind='IMPORT_CONFIRM', ranch_id=ranch_id, resource_id=import_id, status='CONFIRMED',
        ).order_by('-resource_version', 'pk').values_list('response_data', flat=True).first()
        if last_confirmation:
            data = _visible_confirmation(request.user, simulation, {**last_confirmation, **data})
        return Response(data)


class ImportUnitsView(APIView):
    query_param_validators = {"status": _validate_unit_status, "sheet": _validate_sheet}
    pagination_class = StrictPageNumberPagination

    def get(self, request, ranch_id, import_id):
        require_access(request.user, ranch_id, PermissionCode.DATA_IMPORT)
        simulation = get_object_or_404(ImportSimulation, pk=import_id, ranch_id=ranch_id)
        units = simulation.units.all().order_by("sheet_name", "id")
        if request.query_params.get("status"):
            units = units.filter(status=request.query_params["status"])
        if request.query_params.get("sheet"):
            units = units.filter(sheet_name=request.query_params["sheet"])
        paginator = self.pagination_class()
        page = paginator.paginate_queryset(units, request, view=self)
        data = [{"id": str(unit.pk), "sheet": unit.sheet_name, "rows": unit.row_numbers,
                 "unit_type": unit.unit_type, "status": unit.status, "errors": unit.errors} for unit in page]
        return paginator.get_paginated_response(data)


def _apply_unit(actor, simulation, unit, request_id, device_id=None):
    payload = unit.payload
    original = original_export_result(actor, simulation, unit)
    if original is not None:
        return original
    if unit.unit_type == "ANIMAL_ROW":
        from apps.animals.serializers import AnimalPurchaseInput
        if payload.get("id_oviapp"):
            return update_animal(actor, simulation, unit, request_id)
        sex = {"MACHO": "MALE", "HEMBRA": "FEMALE", "INDETERMINADO": "UNDETERMINED"}.get(payload.get("sexo"), payload.get("sexo"))
        reason = {"COMPRA": "PURCHASE"}.get(payload.get("motivo_ingreso"), payload.get("motivo_ingreso"))
        if reason == "NACIMIENTO":
            raise ValidationError({"motivo_ingreso": "Los nacimientos se registran como unidad de parto."})
        missing = []
        if sex == "UNDETERMINED": missing.append({"field": "sexo", "motivo": "El sexo no fue determinado al importar.", "responsable_id": str(actor.public_id)})
        if payload.get("fecha_nacimiento") is None and payload.get("edad_anios") is None:
            missing.append({"field": "edad", "motivo": "No se aportó fecha de nacimiento ni edad estimada.", "responsable_id": str(actor.public_id)})
        missing.append({"field": "peso_actual_kg", "motivo": "La plantilla no aporta un peso de ingreso.", "responsable_id": str(actor.public_id)})
        missing.append({"field": "evidence_ids", "motivo": "No se aportó evidencia autorizada en esta importación.", "responsable_id": str(actor.public_id)})
        values = {"folio": payload["folio"], "sexo": sex,
            "raza_codigo": payload.get("raza_codigo", ""), "color_codigo": payload.get("color_codigo", ""),
            "fecha_ingreso": payload["fecha_ingreso"],
            "motivo_ingreso": reason,
            "propietario_id": payload.get("propietario_ref"), "faltantes": missing}
        if payload.get("fecha_nacimiento"):
            values["fecha_nacimiento"] = payload["fecha_nacimiento"]
        elif payload.get("edad_anios") is not None and payload.get("edad_meses") is not None and payload.get("fecha_estimacion"):
            values.update(edad_anios=payload["edad_anios"], edad_meses=payload["edad_meses"],
                          fecha_estimacion=payload["fecha_estimacion"])
        values["operation_id"] = str(stable_id(simulation.ranch_id, unit.unit_key))
        values["madre"] = _parent(simulation, payload.get("madre_id_o_ref"))
        values["padre"] = _parent(simulation, payload.get("padre_id_o_ref"))
        parsed = AnimalPurchaseInput(data=values)
        parsed.is_valid(raise_exception=True)
        values = parsed.validated_data
        result = write_operation(actor, simulation.ranch_id, PermissionCode.ANIMAL_CAPTURE, values,
            "ANIMAL_PURCHASE", str(simulation.ranch_id), request_id,
            lambda ranch: purchase_from_row(actor, ranch, values, payload))
        return uuid.UUID(result["id"])
    if unit.unit_type == "WEIGHT_ROW":
        from apps.animals.captures import WeightInput, create_weight

        animal_ref = payload.get("animal_ref")
        animal_unit = simulation.units.filter(unit_type="ANIMAL_ROW", payload__id_externo=animal_ref, status__in=["APPLIED", "SKIPPED_DUPLICATE"]).first()
        if animal_unit is not None:
            animal_id = animal_unit.result_resource_id
        else:
            animal_id = resolve_animal(simulation, animal_ref)
        operation_values = {"operation_id": str(stable_id(simulation.ranch_id, unit.unit_key)),
                            "fecha_efectiva": payload["fecha_medicion"], "responsable_id": payload["responsable_ref"],
                            "peso_kg": payload["peso_kg"]}
        if payload.get("hito"):
            operation_values["hito"] = payload["hito"]
        parsed = WeightInput(data=operation_values)
        parsed.is_valid(raise_exception=True)
        values = parsed.validated_data
        result = write_operation(actor, simulation.ranch_id, PermissionCode.MEASUREMENT_CAPTURE, values,
            "MEASUREMENT_CAPTURE", str(animal_id), request_id,
            lambda ranch: create_weight(actor, ranch, animal_id, values), section="INVENTORY")
        return uuid.UUID(result["id"])
    return apply_additional_unit(actor, simulation, unit, request_id, device_id=device_id)


def _visible_confirmation(actor, simulation, result):
    """El actor conserva el resultado de entrega, con referencias de lectura aún autorizadas."""
    from apps.synchronization.models import Operacion

    rows = result.get('units', [])
    units = list(simulation.units.filter(pk__in=[row['unit_id'] for row in rows]).values_list(
        'pk', 'unit_type', 'unit_key', 'status', 'result_resource_id', 'errors'))
    unit_types = {str(pk): kind for pk, kind, *_ in units}
    operations = {str(pk): stable_id(simulation.ranch_id, key) for pk, _, key, *_ in units}
    originally_pending = {row['unit_id'] for row in rows if row['status'] == 'NEEDS_REVIEW' and row.get('resource_id')}
    settled = {str(pk): (status, resource, errors) for pk, kind, _, status, resource, errors in units
               if str(pk) in originally_pending and kind == 'BIRTH_UNIT' and resource is not None
               and status in ('APPLIED', 'SKIPPED_DUPLICATE', 'REJECTED')}
    receipts = {row.operation_id: row for row in Operacion.objects.filter(
        author=actor, ranch_id=simulation.ranch_id, operation_id__in=operations.values(),
    )}
    visible_types = set()
    for kind in set(unit_types.values()):
        if kind not in RESULT_ACCESS:
            continue
        permission, section = RESULT_ACCESS[kind]
        try:
            require_access(actor, simulation.ranch_id, permission, section=section)
        except APIException as exc:
            if exc.status_code not in (403, 404):
                raise
        else:
            visible_types.add(kind)
    visible_rows, results = [], []
    status_by_unit = {'APPLIED': 'CONFIRMED', 'SKIPPED_DUPLICATE': 'CONFIRMED', 'NEEDS_REVIEW': 'UNDER_REVIEW'}
    for row in rows:
        unit_id = row['unit_id']
        final = settled.get(unit_id)
        if final is not None:
            final_status, resource, errors = final
            row = {**row, 'status': final_status, 'resource_id': str(resource), 'errors': errors}
        can_read = unit_types.get(unit_id) in visible_types
        visible_rows.append({**row, 'resource_id': None} if not can_read and 'resource_id' in row else row)
        status = status_by_unit.get(row['status'], 'REJECTED')
        operation = receipts.get(operations.get(unit_id))
        receipt = None
        if final is not None and operation is not None and operation.kind == 'BIRTH_REVIEW':
            from apps.reproduction.births import receipt_for
            current = receipt_for(operation)
            if ((row['status'] in ('APPLIED', 'SKIPPED_DUPLICATE') and current['resource_id'] == row['resource_id'])
                    or (row['status'] == 'REJECTED' and current['status'] == 'REJECTED')):
                receipt = {key: current[key] for key in ('operation_id', 'status', 'received_at', 'resource_id', 'resource_version')}
                if not can_read:
                    receipt.update(resource_id=None, resource_version=None)
        elif (operation is not None and row.get('resource_id') == str(operation.resource_id)
                and operation.kind in RESULT_OPERATIONS.get(unit_types.get(unit_id), ())
                and operation.status in ('CONFIRMED', 'EVIDENCE_PENDING', 'UNDER_REVIEW')):
            receipt = {'operation_id': str(operation.operation_id), 'status': operation.status,
                'received_at': instant(operation.received_at),
                'resource_id': str(operation.resource_id) if can_read and operation.resource_id else None,
                'resource_version': operation.resource_version if can_read else None}
        results.append({'unit_id': unit_id, 'status': status, 'receipt': receipt, 'errors': [
            {key: error.get(key) for key in ('field', 'code', 'message')} for error in row.get('errors', [])
        ]})
    counts = Counter(row['status'] for row in results)
    current_simulation = {'summary_counts': simulation.summary_counts, 'version': simulation.version,
                          'status': simulation.status} if settled else {}
    return {**result, **current_simulation,
        'units': visible_rows, 'results': results, 'total_units': len(results),
        'valid_units': counts['CONFIRMED'], 'rejected_units': counts['REJECTED'], 'review_units': counts['UNDER_REVIEW']}


class ImportConfirmView(APIView):
    def post(self, request, ranch_id, import_id):
        require_access(request.user, ranch_id, PermissionCode.DATA_IMPORT)
        parsed = ConfirmInput(data=request.data)
        parsed.is_valid(raise_exception=True)
        data = parsed.validated_data
        report = []
        with transaction.atomic():
            fingerprint, replay = operation_replay(request.user, "IMPORT_CONFIRM", data, str(import_id), ranch_id=ranch_id)
            ranch = get_object_or_404(Ranch.objects.select_for_update(), pk=ranch_id)
            require_access(request.user, ranch.pk, PermissionCode.DATA_IMPORT)
            simulation = get_object_or_404(ImportSimulation.objects.select_for_update(), pk=import_id, ranch=ranch)
            if replay is not None:
                return Response(_visible_confirmation(request.user, simulation, replay))
            origin = ImportTemplateOrigin.objects.filter(origin=simulation.source_origin, ranch=ranch).first()
            if origin is None or (origin.expires_at and origin.expires_at <= timezone.now()) or any(
                simulation.issued_context.get(key) != str(value) for key, value in origin.context.items() if not key.startswith("_")):
                raise ValidationError({"file": "La procedencia emitida ya no coincide; vuelve a simular la plantilla."})
            selected_by_id = {unit.pk: unit for unit in simulation.units.filter(pk__in=data["unit_ids"])}
            if len(selected_by_id) != len(data["unit_ids"]):
                raise NotFound()
            selected = [selected_by_id[unit_id] for unit_id in data["unit_ids"]]
            staged_ids = set(ImportBirthEvidence.objects.filter(unit_id__in=selected_by_id).values_list("unit_id", flat=True))
            protected = [unit for unit in selected if unit.pk in staged_ids or (
                unit.unit_type == "BIRTH_UNIT" and unit.status == "NEEDS_REVIEW"
                and any(issue.get("code") == IMPORT_EVIDENCE_PENDING_CODE for issue in unit.errors))]
            if protected and simulation.actor_id != request.user.pk:
                raise NotFound()
            if any(unit.status == "VALID" or (unit.status == "NEEDS_REVIEW" and unit.result_resource_id is None)
                   for unit in protected):
                require_access(request.user, ranch.pk, PermissionCode.BIRTH_CAPTURE, section="BIRTHS")
                require_access(request.user, ranch.pk, PermissionCode.BIRTH_ATTACH_EVIDENCE, section="BIRTHS")
            if data["simulation_version"] != simulation.version or data["base_version"] != simulation.version:
                raise VersionConflict()
            priority = {"ANIMAL_ROW": 0, "BIRTH_UNIT": 1, "HEALTH_ROW": 2, "FINANCE_ROW": 3, "WEIGHT_ROW": 4}
            selected.sort(key=lambda unit: (priority.get(unit.unit_type, 5), unit.sheet_name, unit.row_numbers))
            for unit in selected:
                if unit.status == "NEEDS_REVIEW" and unit.result_resource_id:
                    report.append({"unit_id": str(unit.pk), "status": unit.status, "resource_id": str(unit.result_resource_id)})
                    continue
                if unit.status == "APPLIED" or unit.status == "SKIPPED_DUPLICATE":
                    report.append({"unit_id": str(unit.pk), "status": unit.status, "resource_id": str(unit.result_resource_id) if unit.result_resource_id else None})
                    continue
                if unit.status != "VALID":
                    unit.status = "NEEDS_REVIEW" if unit.status == "NEEDS_REVIEW" else "REJECTED"
                    unit.save(update_fields=["status", "updated_at"])
                    report.append({"unit_id": str(unit.pk), "status": unit.status, "errors": unit.errors or [_problem(unit.sheet_name, unit.row_numbers[0], "", "NEEDS_REVIEW", "Requiere revisión antes de aplicar.")]})
                    continue
                existing = ImportAppliedIdentity.objects.filter(ranch=ranch, origin=simulation.source_origin, unit_key=unit.unit_key).first()
                if existing:
                    if existing.content_fingerprint != payload_fingerprint(unit.payload):
                        unit.status = "NEEDS_REVIEW"
                        unit.errors = [_problem(unit.sheet_name, unit.row_numbers[0], "", "VERSION_CONFLICT", "La identidad ya tiene otro contenido; compara y confirma una corrección versionada.")]
                        unit.save(update_fields=["status", "errors", "updated_at"])
                        report.append({"unit_id": str(unit.pk), "status": unit.status, "errors": unit.errors})
                        continue
                    unit.status = "SKIPPED_DUPLICATE"
                    unit.result_resource_id = existing.result_resource_id
                    if unit.unit_type == "BIRTH_UNIT" and existing.result_resource_id is not None:
                        from apps.reproduction.reservation_models import BirthReview
                        review_status = BirthReview.objects.filter(pk=existing.result_resource_id, ranch=ranch).values_list("status", flat=True).first()
                        if review_status in ("UNDER_REVIEW", "REJECTED"):
                            unit.status = "NEEDS_REVIEW" if review_status == "UNDER_REVIEW" else "REJECTED"
                            if unit.status == "REJECTED":
                                unit.errors = [_problem(unit.sheet_name, unit.row_numbers[0], None, "DOMAIN_REJECTED",
                                                       "La revisión del parto se cerró sin admitir el alta.")]
                    unit.save(update_fields=["status", "errors", "result_resource_id", "updated_at"])
                    report.append({"unit_id": str(unit.pk), "status": unit.status,
                        "resource_id": str(unit.result_resource_id) if unit.result_resource_id else None, "errors": unit.errors})
                    continue
                try:
                    with transaction.atomic():
                        require_access(request.user, ranch.pk, PermissionCode.DATA_IMPORT)
                        device_id = session_device(request) if unit.unit_type == 'BIRTH_UNIT' else None
                        resource_id = _apply_unit(request.user, simulation, unit, request_id_for(request), device_id)
                        ImportAppliedIdentity.objects.create(ranch=ranch, origin=simulation.source_origin, unit_key=unit.unit_key, result_resource_id=resource_id, content_fingerprint=payload_fingerprint(unit.payload))
                        if unit.status == "VALID":
                            unit.status = "APPLIED"
                        unit.applied_operation_id = stable_id(simulation.ranch_id, unit.unit_key)
                        unit.result_resource_id = resource_id
                        unit.save(update_fields=["status", "applied_operation_id", "result_resource_id", "updated_at"])
                    report.append({"unit_id": str(unit.pk), "status": unit.status, "resource_id": str(unit.result_resource_id)})
                except (APIException, IntegrityError, ModelValidationError) as exc:
                    if isinstance(exc, NotAuthenticated) or getattr(exc, "status_code", 400) >= 500:
                        raise
                    unit.status = "REJECTED"
                    safe_error = getattr(exc, "safe_error", None) or getattr(
                        getattr(exc, "operation", None), "safe_error", None,
                    )
                    if isinstance(safe_error, dict):
                        # The failed domain savepoint is rolled back; the safe
                        # rejection remains durable in this import unit/report.
                        unit.errors = [_problem(unit.sheet_name, unit.row_numbers[0], "", safe_error.get("code", "DOMAIN_REJECTED"),
                            safe_error.get("message", "La unidad no cumple las reglas actuales del rancho."))]
                    else:
                        unit.errors = [_problem(unit.sheet_name, unit.row_numbers[0], "", "DOMAIN_REJECTED", "La unidad no cumple las reglas actuales del rancho.")]
                    unit.save(update_fields=["status", "errors", "updated_at"])
                    report.append({"unit_id": str(unit.pk), "status": unit.status, "errors": unit.errors})
            previous_status = simulation.status
            simulation.version += 1
            units = list(simulation.units.all())
            simulation.summary_counts = _counts(units)
            terminal = all(unit.status in ("APPLIED", "SKIPPED_DUPLICATE", "REJECTED") for unit in units)
            simulation.status = "CONFIRMED" if terminal and all(unit.status in ("APPLIED", "SKIPPED_DUPLICATE") for unit in units) else "PARTIALLY_CONFIRMED"
            simulation.save(update_fields=["version", "summary_counts", "status", "updated_at"])
            registrar_auditoria(ambito=ambito_rancho(ranch), recurso=simulation, accion="UPDATE", actor=request.user,
                antes={"status": previous_status}, despues={"status": simulation.status, "summary_counts": simulation.summary_counts},
                version_antes=simulation.version - 1, version_despues=simulation.version,
                request_id=request_id_for(request))
            result = {"id": str(simulation.pk), "version": simulation.version,
                "status": simulation.status, "summary_counts": simulation.summary_counts, "units": report}
            confirm_operation(request.user, ranch, "IMPORT_CONFIRM", data, fingerprint, simulation, result)
        return Response(_visible_confirmation(request.user, simulation, result))
