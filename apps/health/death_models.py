"""Solicitud institucional de corrección o anulación de una muerte (REGLAS 7.2; API-045)."""
from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.base_models import BaseRegistro


class DeathCorrectionRequest(BaseRegistro):
    """`DEATH_CORRECTION` o `DEATH_ANNULMENT` de un rancho afiliado; limitada al evento de muerte."""

    KINDS = ('DEATH_CORRECTION', 'DEATH_ANNULMENT')

    fact = models.ForeignKey('core.AnimalFact', on_delete=models.PROTECT, related_name='death_requests')
    affiliation = models.ForeignKey('core.Afiliacion', on_delete=models.PROTECT, related_name='death_requests')
    kind = models.CharField(max_length=20)
    resource_version = models.PositiveIntegerField()
    proposed_changes = models.JSONField(default=dict)
    evidence_ids = models.JSONField(default=list)
    reason = models.CharField(max_length=1000)
    no_evidence_reason = models.CharField(max_length=1000, blank=True)
    status = models.CharField(max_length=12, default='PENDING')
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                    related_name='death_requests_resolved')
    resolved_at = models.DateTimeField(null=True, blank=True)
    decision_reason = models.CharField(max_length=1000, blank=True)

    class Meta:
        app_label = 'core'
        indexes = [models.Index(fields=['affiliation', 'status', 'created_at'], name='death_request_worklist')]
        constraints = [
            models.CheckConstraint(condition=Q(kind__in=('DEATH_CORRECTION', 'DEATH_ANNULMENT')), name='death_request_known_kind'),
            models.CheckConstraint(
                condition=(Q(status='PENDING', resolved_at__isnull=True, resolved_by__isnull=True)
                           | Q(status__in=('CANCELLED', 'APPROVED', 'REJECTED'), resolved_at__isnull=False)),
                name='death_request_resolution_state'),
            # Un solo trámite pendiente por muerte: la segunda petición espera la resolución de la primera.
            models.UniqueConstraint(fields=['fact'], condition=Q(status='PENDING'), name='uniq_pending_death_request'),
        ]
