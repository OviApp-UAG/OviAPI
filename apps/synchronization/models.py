from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.base_models import BaseRegistro
from apps.ranches.models import Ranch


class AutorizacionOffline(BaseRegistro):
    """Server-issued, bounded offline authority for one authenticated session."""
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="offline_authorizations")
    session = models.ForeignKey("accounts.SesionDispositivo", on_delete=models.PROTECT, related_name="offline_authorizations")
    device_id = models.UUIDField()
    scopes = models.JSONField(default=list)
    effective_permissions = models.JSONField(default=dict)
    context_snapshot = models.JSONField(default=dict)
    access_revision = models.PositiveIntegerField(default=1)
    server_reference_at = models.DateTimeField()
    issued_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    revoked_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = "core"
        indexes = [models.Index(fields=["user", "session", "expires_at"], name="offline_auth_live_idx")]


class Operacion(BaseRegistro):
    STATUS_CHOICES = (
        ("RECEIVED", "Recibida"),
        ("CONFIRMED", "Confirmada"),
        ("CONFLICT", "Conflicto"),
        ("REJECTED", "Rechazada"),
        ("UNDER_REVIEW", "En revisión"),
        ("EVIDENCE_PENDING", "Evidencia pendiente"),
    )

    operation_id = models.UUIDField()
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="operaciones")
    device_id = models.UUIDField(null=True, blank=True)
    ranch = models.ForeignKey(Ranch, null=True, blank=True, on_delete=models.PROTECT, related_name="operaciones")
    association = models.ForeignKey("core.Association", null=True, blank=True, on_delete=models.PROTECT, related_name="operaciones")
    kind = models.CharField(max_length=40)
    normalized_fingerprint = models.CharField(max_length=64)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="RECEIVED")
    received_at = models.DateTimeField()
    base_version = models.PositiveIntegerField(null=True, blank=True)
    resource_id = models.UUIDField(null=True, blank=True)
    resource_version = models.PositiveIntegerField(null=True, blank=True)
    safe_error = models.JSONField(null=True, blank=True)
    response_data = models.JSONField(null=True, blank=True)
    pending_evidence = models.JSONField(default=list, blank=True)
    queue_links = models.JSONField(default=dict, blank=True)
    declared_evidence = models.JSONField(default=list, blank=True)
    reviewed_capture_at = models.DateTimeField(null=True, blank=True)
    capture_contrastada_at = models.DateTimeField(null=True, blank=True)
    capture_window_start_at = models.DateTimeField(null=True, blank=True)
    capture_window_end_at = models.DateTimeField(null=True, blank=True)
    accepted_at = models.DateTimeField(null=True, blank=True)
    temporal_review_reason = models.CharField(max_length=40, blank=True, default="")
    offline_authorization = models.ForeignKey(AutorizacionOffline, null=True, blank=True, on_delete=models.PROTECT, related_name="operations")
    declared_client_at = models.DateTimeField(null=True, blank=True)
    server_reference_at = models.DateTimeField(null=True, blank=True)
    monotonic_elapsed_ms = models.PositiveBigIntegerField(null=True, blank=True)
    boot_context_id = models.UUIDField(null=True, blank=True)
    time_confidence = models.CharField(max_length=24, null=True, blank=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.CheckConstraint(condition=(Q(ranch__isnull=False, association__isnull=True) | Q(ranch__isnull=True, association__isnull=False)), name='operation_exact_scope'),
            models.CheckConstraint(condition=~Q(normalized_fingerprint=""), name="operation_fingerprint_not_empty"),
            models.CheckConstraint(
                condition=Q(device_id__isnull=False) | Q(response_data__isnull=False),
                name='operation_device_or_online_result',
            ),
            models.UniqueConstraint(fields=["author", "operation_id"], name="uniq_operation_author_operation_id"),
        ]
