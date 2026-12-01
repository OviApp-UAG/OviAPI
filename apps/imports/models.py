import uuid

from django.conf import settings
from django.db import models

from apps.core.base_models import BaseRegistro
from apps.ranches.models import Ranch


IMPORT_EVIDENCE_PENDING_CODE = "EVIDENCE_PENDING"


class ImportTemplateOrigin(models.Model):
    """Servidor-side record of a personalized template issuance."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="import_template_origins")
    origin = models.CharField(max_length=120, unique=True)
    template_version = models.CharField(max_length=20, default="1.0")
    context = models.JSONField(default=dict)
    issued_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "core"


class ImportSimulation(BaseRegistro):
    STATUS_CHOICES = (
        ("SIMULATED", "Simulada"),
        ("PARTIALLY_CONFIRMED", "Parcialmente confirmada"),
        ("CONFIRMED", "Confirmada"),
    )

    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="import_simulations")
    operation_id = models.UUIDField()
    template_version = models.CharField(max_length=20, default="1.0")
    file_sha256 = models.CharField(max_length=64)
    file_name = models.CharField(max_length=255)
    original_content = models.BinaryField(null=True)
    file_expires_at = models.DateTimeField(null=True)
    issued_context = models.JSONField(default=dict)
    source_origin = models.CharField(max_length=120)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES, default="SIMULATED")
    summary_counts = models.JSONField(default=dict)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="import_simulations")

    class Meta:
        app_label = "core"
        constraints = [models.UniqueConstraint(fields=["ranch", "operation_id"], name="uniq_import_operation_ranch")]


class ImportUnit(BaseRegistro):
    UNIT_TYPES = (
        ("ANIMAL_ROW", "Fila de animal"),
        ("BIRTH_UNIT", "Unidad de parto"),
        ("WEIGHT_ROW", "Fila de peso"),
        ("HEALTH_ROW", "Fila sanitaria"),
        ("FINANCE_ROW", "Fila financiera"),
        ("READ_ONLY_ROW", "Fila de solo lectura"),
    )
    STATUS_CHOICES = (
        ("VALID", "Válida"), ("INVALID", "Inválida"), ("NEEDS_REVIEW", "Requiere revisión"),
        ("APPLIED", "Aplicada"), ("SKIPPED_DUPLICATE", "Duplicada"), ("REJECTED", "Rechazada"),
    )

    simulation = models.ForeignKey(ImportSimulation, on_delete=models.CASCADE, related_name="units")
    unit_key = models.CharField(max_length=64)
    unit_type = models.CharField(max_length=24, choices=UNIT_TYPES)
    sheet_name = models.CharField(max_length=40)
    row_numbers = models.JSONField(default=list)
    status = models.CharField(max_length=24, choices=STATUS_CHOICES)
    payload = models.JSONField(default=dict)
    errors = models.JSONField(default=list)
    applied_operation_id = models.UUIDField(null=True, blank=True)
    result_resource_id = models.UUIDField(null=True, blank=True)

    class Meta:
        app_label = "core"
        constraints = [models.UniqueConstraint(fields=["simulation", "unit_key"], name="uniq_import_unit_key")]


class ImportAppliedIdentity(models.Model):
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="import_applied_identities")
    origin = models.CharField(max_length=120)
    unit_key = models.CharField(max_length=64)
    result_resource_id = models.UUIDField(null=True, blank=True)
    applied_at = models.DateTimeField(auto_now_add=True)
    content_fingerprint = models.CharField(max_length=64, default="")

    class Meta:
        app_label = "core"
        constraints = [models.UniqueConstraint(fields=["ranch", "origin", "unit_key"], name="uniq_import_identity_origin")]


class ImportBirthEvidence(models.Model):
    """Vínculo durable de una foto al parto aún sin alta de la unidad XLSX."""

    unit = models.OneToOneField(ImportUnit, on_delete=models.PROTECT, related_name="birth_evidence", primary_key=True)
    file = models.OneToOneField("core.EvidenceFile", on_delete=models.PROTECT, related_name="import_birth_evidence")
    linked_at = models.DateTimeField()

    class Meta:
        app_label = "core"
