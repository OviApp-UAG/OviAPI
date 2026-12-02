"""Carga la foto privada para una unidad de parto que aún no tiene registro central."""
from functools import partial

from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.parsers import MultiPartParser

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import StrictSerializer, UUID4Field
from apps.core.domain import DomainAPIView, require_access
from apps.core.exceptions import StateConflict
from apps.ranches.serializers import OperationId
from apps.ranches.services import lock_ranch
from apps.storage.images import MAX_IMAGE_BYTES
from apps.storage.services import Destino
from apps.storage.views import CargaDemasiadoGrande, MULTIPART_OVERHEAD_BYTES, Sha256Field, file_upload_response

from .models import IMPORT_EVIDENCE_PENDING_CODE, ImportBirthEvidence, ImportSimulation, ImportTemplateOrigin, ImportUnit


class ImportBirthEvidenceInput(StrictSerializer):
    file_id = UUID4Field()
    operation_id = OperationId()
    sha256 = Sha256Field(trim_whitespace=False)
    file = serializers.FileField(allow_empty_file=False, use_url=False)


def resolve_destination(ranch_id, import_id, file_id, actor, purpose, unit_id, *, bloquear):
    require_access(actor, ranch_id, PermissionCode.DATA_IMPORT)
    if bloquear:
        lock_ranch(ranch_id)
        require_access(actor, ranch_id, PermissionCode.DATA_IMPORT)
    require_access(actor, ranch_id, PermissionCode.BIRTH_CAPTURE, section="BIRTHS")
    require_access(actor, ranch_id, purpose.adjuntar, section=purpose.seccion)
    simulations = ImportSimulation.objects.filter(pk=import_id, ranch_id=ranch_id, actor=actor)
    units = ImportUnit.objects.filter(pk=unit_id, simulation_id=import_id, unit_type="BIRTH_UNIT")
    if bloquear:
        simulations = simulations.select_for_update()
        units = units.select_for_update()
    simulation = simulations.first()
    unit = units.first() if simulation is not None else None
    if unit is None or str(file_id) != unit.payload.get("evidencia_ref"):
        raise NotFound()
    if not ImportBirthEvidence.objects.filter(unit=unit, file_id=file_id).exists():
        if (unit.status != "NEEDS_REVIEW" or len(unit.errors) != 1
                or unit.errors[0].get("code") != IMPORT_EVIDENCE_PENDING_CODE or unit.result_resource_id is not None):
            raise StateConflict()
        if not ImportTemplateOrigin.objects.filter(ranch_id=ranch_id, origin=simulation.source_origin).filter(
                Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now())).exists():
            raise StateConflict()
    unit.simulation = simulation
    return Destino(ranch_id, import_unit=unit)


def link_upload(unit, file, actor, now):
    """After bytes are verified, make the assignment and confirmation readiness durable together."""
    from .views import _counts

    ImportBirthEvidence.objects.create(unit=unit, file=file, linked_at=now)
    previous_version = unit.version
    unit.status, unit.errors, unit.updated_by = "VALID", [], actor
    unit.version += 1
    unit.save(update_fields=["status", "errors", "version", "updated_by", "updated_at"])
    simulation = unit.simulation
    counts_before, version_before = simulation.summary_counts, simulation.version
    simulation.summary_counts = _counts(simulation.units.all())
    simulation.version += 1
    simulation.updated_by = actor
    simulation.save(update_fields=["summary_counts", "version", "updated_by", "updated_at"])
    return [{"recurso": unit, "antes": {"status": "NEEDS_REVIEW"},
             "despues": {"status": unit.status, "file_id": str(file.pk)},
             "version_antes": previous_version, "version_despues": unit.version},
            {"recurso": simulation, "antes": {"summary_counts": counts_before},
             "despues": {"summary_counts": simulation.summary_counts},
             "version_antes": version_before, "version_despues": simulation.version}]


def require_review_read(actor, stage, file):
    from apps.reproduction.duplicates import authorize
    from apps.reproduction.reservation_models import BirthReview

    unit = ImportUnit.objects.filter(pk=stage.unit_id, unit_type="BIRTH_UNIT", status="NEEDS_REVIEW",
        simulation__ranch_id=file.ranch_id, simulation__actor_id=file.uploader_id).first()
    if unit is None or unit.result_resource_id is None or unit.payload.get("evidencia_ref") != str(file.pk):
        raise NotFound()
    review = BirthReview.objects.filter(pk=unit.result_resource_id, ranch_id=file.ranch_id,
        created_by_id=file.uploader_id, status="UNDER_REVIEW").first()
    if review is None or str(file.pk) not in (review.payload.get("evidence_ids") or []):
        raise NotFound()
    try:
        affiliation = authorize(actor, review.ranch_id, capturer_id=review.created_by_id)
    except PermissionDenied:
        raise NotFound() from None
    if affiliation is not None and (review.created_at < affiliation.active_from
            or review.reason == "AFFILIATION_ENDED_OWNER_REVIEW"):
        raise NotFound()


def settle_birth_review(review, actor, operation, request_id, reason):
    """Reconcile only an import that furnished its own staged file to this review."""
    if review.status not in ("CONFIRMED", "REJECTED"):
        return
    from apps.auditing.services import ambito_rancho, registrar_auditoria
    from .adapters import payload_fingerprint, record_birth_children
    from .models import ImportAppliedIdentity
    from .views import _counts

    pending = ImportUnit.objects.filter(result_resource_id=review.pk, unit_type="BIRTH_UNIT", status="NEEDS_REVIEW",
        simulation__ranch_id=review.ranch_id, simulation__actor_id=review.created_by_id, birth_evidence__isnull=False)
    unit_info = pending.values("pk", "simulation_id").first()
    if not unit_info:
        return
    simulation = ImportSimulation.objects.select_for_update().get(pk=unit_info["simulation_id"])
    unit = pending.select_for_update(of=("self",)).get(pk=unit_info["pk"])
    identity = ImportAppliedIdentity.objects.select_for_update().filter(ranch_id=review.ranch_id,
        origin=simulation.source_origin, unit_key=unit.unit_key, result_resource_id=review.pk,
        content_fingerprint=payload_fingerprint(unit.payload)).first()
    if identity is None or unit.applied_operation_id is None:
        raise StateConflict()
    if review.status == "CONFIRMED":
        if review.admitted_birth_id is None:
            raise StateConflict()
        record_birth_children(simulation, unit, unit.applied_operation_id, review.admitted_birth_id)
        identity.result_resource_id = review.admitted_birth_id
        identity.save(update_fields=["result_resource_id"])

    duplicates = ImportUnit.objects.select_for_update(of=("self",)).filter(
        simulation__ranch_id=review.ranch_id, simulation__source_origin=simulation.source_origin,
        unit_type="BIRTH_UNIT", unit_key=unit.unit_key, status="NEEDS_REVIEW", result_resource_id=review.pk,
        birth_evidence__isnull=True).order_by("simulation_id", "pk")
    copies = [row for row in duplicates if payload_fingerprint(row.payload) == identity.content_fingerprint]
    scope = ambito_rancho(review.ranch_id)
    for target in [unit, *copies]:
        previous_version = target.version
        if review.status == "CONFIRMED":
            target.result_resource_id = review.admitted_birth_id
            target.status, target.errors = ("APPLIED" if target.pk == unit.pk else "SKIPPED_DUPLICATE"), []
        else:
            target.status = "REJECTED"
            target.errors = [{"sheet": "Partos", "row": target.row_numbers[0], "field": None,
                              "code": "DOMAIN_REJECTED", "message": "La revisión del parto se cerró sin admitir el alta."}]
        target.updated_by = actor
        target.version += 1
        target.save(update_fields=["status", "errors", "result_resource_id", "version", "updated_by", "updated_at"])
        registrar_auditoria(ambito=scope, recurso=target, accion="RESOLVE", actor=actor,
            operacion=operation, request_id=request_id, resolution_id=review.pk, motivo=reason,
            version_antes=previous_version,
            version_despues=target.version, antes={"status": "NEEDS_REVIEW"}, despues={"status": target.status})

    simulations = ImportSimulation.objects.select_for_update().filter(
        pk__in={simulation.pk, *(row.simulation_id for row in copies)}).order_by("pk")
    for report in simulations:
        units = list(report.units.all())
        report.summary_counts = _counts(units)
        report.status = ("CONFIRMED" if all(row.status in ("APPLIED", "SKIPPED_DUPLICATE") for row in units)
                         else "PARTIALLY_CONFIRMED")
        report.version += 1
        report.updated_by = actor
        report.save(update_fields=["summary_counts", "status", "version", "updated_by", "updated_at"])


class ImportBirthEvidenceView(DomainAPIView):
    parser_classes = [MultiPartParser]

    def post(self, request, ranch_id, import_id, unit_id):
        require_access(request.user, ranch_id, PermissionCode.DATA_IMPORT)
        try:
            size = int(request.META.get("CONTENT_LENGTH") or 0)
        except ValueError:
            size = 0
        if size > MAX_IMAGE_BYTES + MULTIPART_OVERHEAD_BYTES:
            raise CargaDemasiadoGrande()
        if any(len(request.data.getlist(field)) != 1 for field in request.data):
            raise ValidationError("No se admiten campos repetidos.")
        values = dict(self.input(ImportBirthEvidenceInput))
        file = values.pop("file")
        if file.size > MAX_IMAGE_BYTES:
            raise CargaDemasiadoGrande()
        content = file.read(MAX_IMAGE_BYTES + 1)
        if len(content) > MAX_IMAGE_BYTES:
            raise CargaDemasiadoGrande()
        destination = partial(resolve_destination, ranch_id, import_id, values["file_id"])
        values.update(resource_id=unit_id, import_unit_id=unit_id, purpose="BIRTH")
        response = file_upload_response(request, values, content, import_destination=destination)
        response["Cache-Control"] = "no-store"
        return response
