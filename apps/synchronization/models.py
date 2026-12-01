from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.base_models import BaseRegistro
from apps.ranches.models import Ranch


class Operacion(BaseRegistro):
    STATUS_CHOICES = (
        ("RECEIVED", "Recibida"),
        ("CONFIRMED", "Confirmada"),
        # ADR-005: recibida y conservada, todavía sin efecto (p. ej. la baja de afiliación, 202).
        ("UNDER_REVIEW", "En revisión"),
        ("CONFLICT", "Conflicto"),
        ("REJECTED", "Rechazada"),
    )

    operation_id = models.UUIDField()
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="operaciones")
    device_id = models.UUIDField(null=True, blank=True)
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="operaciones", null=True, blank=True)
    association = models.ForeignKey("core.Association", on_delete=models.PROTECT, null=True, blank=True)
    kind = models.CharField(max_length=40)
    normalized_fingerprint = models.CharField(max_length=64)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="RECEIVED")
    received_at = models.DateTimeField()
    base_version = models.PositiveIntegerField(null=True, blank=True)
    resource_id = models.UUIDField(null=True, blank=True)
    resource_version = models.PositiveIntegerField(null=True, blank=True)
    safe_error = models.JSONField(null=True, blank=True)
    response_data = models.JSONField(null=True, blank=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.CheckConstraint(condition=(Q(ranch__isnull=False, association__isnull=True) | Q(ranch__isnull=True, association__isnull=False)), name="operation_exact_scope"),
            models.CheckConstraint(condition=~Q(normalized_fingerprint=""), name="operation_fingerprint_not_empty"),
            models.CheckConstraint(
                condition=Q(device_id__isnull=False) | Q(response_data__isnull=False),
                name='operation_device_or_online_result',
            ),
            models.UniqueConstraint(fields=["author", "operation_id"], name="uniq_operation_author_operation_id"),
        ]
