"""Read-only diagnostics for XLSX units with an existing domain command."""

from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PermissionCode
from apps.animals.identities import canonical_id
from apps.core.domain import actor_stay, ranch_today, require_access, require_responsible
from apps.core.exceptions import StateConflict, validation_issues

from .adapters import (
    RESULT_ACCESS, birth_row_values, finance_row_reference, finance_row_values, health_row_values,
    payload_fingerprint, resolve_animal, source_row_fingerprint, stable_id, validate_finance_evidence,
)
from .models import IMPORT_EVIDENCE_PENDING_CODE, ImportAppliedIdentity


HEALTH_COLUMNS = {
    "fecha_efectiva": "fecha_aplicacion", "responsable_id": "responsable_ref",
    "producto_id": "producto_ref", "producto_version": "version_producto",
}
FINANCE_COLUMNS = {"categoria_codigo": "categoria", "comprobante_id": "comprobante_ref",
                   "contraparte.nombre": "contraparte_ref", "contraparte.referencia": "contraparte_ref"}
BIRTH_COLUMNS = {"madre_id": "madre_ref", "fecha_efectiva": "fecha_parto", "gestacion_id": "gestacion_ref"}


def preview_birth(simulation, unit, workbook_refs):
    from apps.reproduction.births import validate_mother

    actor, ranch = simulation.actor, simulation.ranch
    row = unit.row_numbers[0]

    def issue(field, code, message):
        return {"sheet": "Partos", "row": row, "field": field, "code": code, "message": message}

    def resolve_preview(reference):
        if reference in workbook_refs:
            # The corresponding unit can provide the real ID only at confirmation.
            return stable_id(simulation.pk, reference)
        return resolve_animal(simulation, reference)

    try:
        already_applied = ImportAppliedIdentity.objects.filter(ranch=ranch, origin=simulation.source_origin,
            unit_key=unit.unit_key, content_fingerprint=payload_fingerprint(unit.payload)).exists()
        permission = PermissionCode.BIRTH_READ if already_applied else PermissionCode.BIRTH_CAPTURE
        require_access(actor, ranch.pk, permission, section="BIRTHS")
        if already_applied:
            return []
        values = birth_row_values(unit.payload, stable_id(ranch.pk, unit.unit_key), actor, resolve_preview)
        day = values["fecha_efectiva"]
        if day > ranch_today(ranch):
            raise ValidationError({"fecha_efectiva": "No se puede registrar un parto futuro."})
        if unit.payload["madre_ref"] not in workbook_refs:
            stay = actor_stay(actor, ranch.pk, values["madre_id"], permission, section="BIRTHS", on=day)
            validate_mother(ranch, stay.animal, day)
        if unit.payload.get("evidencia_ref"):
            from apps.accounts.serializers import UUID4Field
            from apps.storage.models import EvidenceFile

            try:
                file_id = UUID4Field().run_validation(unit.payload["evidencia_ref"])
                if str(file_id) != unit.payload["evidencia_ref"]:
                    raise ValidationError("La identidad de archivo debe estar en formato UUID canónico.")
                require_access(actor, ranch.pk, PermissionCode.BIRTH_ATTACH_EVIDENCE, section="BIRTHS")
            except (NotFound, PermissionDenied, ValidationError):
                return [issue("evidencia_ref", "INVALID_VALUE", "La evidencia de parto no está disponible en el ámbito autorizado.")]
            if EvidenceFile.objects.filter(pk=file_id, ranch=ranch, uploader=actor).exclude(status="UPLOADING").exists():
                return [issue("evidencia_ref", "INVALID_VALUE", "Usa una identidad de archivo nueva para esta captura de parto.")]
            return [issue("evidencia_ref", IMPORT_EVIDENCE_PENDING_CODE, "Carga la foto privada en la unidad antes de confirmar el parto.")]
    except (NotFound, PermissionDenied):
        return [issue(None, "PERMISSION_DENIED", "La captura no está disponible en el ámbito autorizado.")]
    except StateConflict:
        return [issue(None, "STATE_CONFLICT", "El estado actual impide aplicar el parto.")]
    except ValidationError as exc:
        return [issue(BIRTH_COLUMNS.get(item["field"], item["field"]), item["code"], item["message"])
                for item in validation_issues(exc.detail)]
    return []


def _health_checks(simulation, values, reference, workbook_refs):
    from apps.health.models import HealthProduct

    actor, ranch = simulation.actor, simulation.ranch
    day = values["fecha_efectiva"]
    if day > ranch_today(ranch):
        raise ValidationError({"fecha_efectiva": "No declares una aplicación futura como realizada."})
    require_responsible(ranch.pk, values["responsable_id"])
    # A workbook row can supply the animal only after that unit is applied.
    if reference not in workbook_refs:
        animal_id = resolve_animal(simulation, reference)
        try:
            stay = actor_stay(actor, ranch.pk, animal_id, PermissionCode.HEALTH_CAPTURE, on=day, section="HEALTH")
        except NotFound:
            raise ValidationError({"animal_ref": "La referencia no está disponible para la fecha y el ámbito."}) from None
        if (canonical_id(stay.animal_id) != stay.animal_id
                or stay.animal.facts.filter(kind="DEATH", annulled=False, effective_date__lt=day).exists()):
            raise ValidationError({"animal_ref": "La referencia no está disponible para la fecha y el ámbito."})
    revisions = list(HealthProduct.objects.filter(identity=values["producto_id"]).order_by("-revision"))
    product = next((item for item in revisions if item.revision == values["producto_version"] and item.active), None)
    if product is None or (not revisions[0].active and day >= revisions[0].created_at.date()):
        raise ValidationError({"producto_id": "Producto/versión no disponible."})
    if product.unit != values["unidad"]:
        raise ValidationError({"unidad": "La unidad no corresponde al producto."})
    if product.details.get("via") and product.details["via"] != values["via"]:
        raise ValidationError({"via": "La vía no corresponde al producto."})


def _finance_checks(simulation, values, reference, workbook_refs):
    from apps.finances.models import FinancialPeriod

    ranch = simulation.ranch
    today = ranch_today(ranch)
    dates = {"fecha_hecho": values["fecha_hecho"], "fecha_pago": values.get("fecha_pago")}
    if any(day and day > today for day in dates.values()):
        raise ValidationError({field: "Los hechos y pagos no admiten fechas futuras."
                               for field, day in dates.items() if day and day > today})
    months = {field: day.strftime("%Y-%m") for field, day in dates.items() if day}
    closed = set(FinancialPeriod.objects.filter(ranch=ranch, periodo__in=months.values())
                 .exclude(status__in=(FinancialPeriod.OPEN, FinancialPeriod.PREPARED)).values_list("periodo", flat=True))
    if closed:
        raise ValidationError({field: "El periodo financiero no está abierto."
                               for field, month in months.items() if month in closed})
    if reference and reference not in workbook_refs:
        finance_row_reference(simulation, reference)
    if values.get("comprobante_id"):
        validate_finance_evidence(simulation.actor, ranch.pk, values["comprobante_id"])


def preview_additional_row(simulation, unit_type, sheet, row_number, payload, unit_key, workbook_refs, exported, already_applied):
    """Use the confirmation serializers and check scope without saving a business record."""
    columns = HEALTH_COLUMNS if unit_type == "HEALTH_ROW" else FINANCE_COLUMNS
    actor, ranch_id = simulation.actor, simulation.ranch_id
    try:
        if exported or already_applied:
            permission, section = RESULT_ACCESS[unit_type]
            require_access(actor, ranch_id, permission, section=section)
            if already_applied or source_row_fingerprint(payload) == exported["fingerprint"]:
                return []
            return [{"sheet": sheet, "row": row_number, "field": "id_externo", "code": "POSSIBLE_DUPLICATE",
                     "message": "La fila corresponde a un evento emitido y requiere su flujo de corrección."}]
        operation_id = stable_id(ranch_id, unit_key)
        if unit_type == "HEALTH_ROW":
            values = health_row_values(payload, operation_id)
            require_access(actor, ranch_id, PermissionCode.HEALTH_CAPTURE, section="HEALTH")
            _health_checks(simulation, values, payload["animal_ref"], workbook_refs)
        else:
            values = finance_row_values(payload, operation_id)
            require_access(actor, ranch_id, PermissionCode.FINANCE_CAPTURE, section="FINANCE")
            _finance_checks(simulation, values, payload.get("animal_o_lote_ref"), workbook_refs)
    except (NotFound, PermissionDenied):
        return [{"sheet": sheet, "row": row_number, "field": None, "code": "PERMISSION_DENIED",
                 "message": "La captura no está disponible en el ámbito autorizado."}]
    except StateConflict:
        return [{"sheet": sheet, "row": row_number, "field": None, "code": "STATE_CONFLICT",
                 "message": "El estado actual del ámbito impide aplicar la fila."}]
    except ValidationError as exc:
        return [{"sheet": sheet, "row": row_number, **issue,
                 "field": columns.get(issue["field"], issue["field"])} for issue in validation_issues(exc.detail)]
    return []
