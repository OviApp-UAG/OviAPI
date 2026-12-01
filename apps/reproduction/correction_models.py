"""Requests and canonical identities; historical animal rows are never erased."""
from django.conf import settings
from django.db import models
from django.db.models import Q, F
from apps.core.base_models import BaseRegistro


class AnimalConsolidationRequest(BaseRegistro):
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    canonical = models.ForeignKey('core.Animal', on_delete=models.PROTECT, related_name='canonical_requests')
    duplicate = models.ForeignKey('core.Animal', on_delete=models.PROTECT, related_name='duplicate_requests')
    canonical_version = models.PositiveIntegerField()
    duplicate_version = models.PositiveIntegerField()
    reason = models.CharField(max_length=1000)
    evidence_ids = models.JSONField(default=list)
    no_evidence_reason = models.CharField(max_length=1000, blank=True)
    status = models.CharField(max_length=12, default='PENDING')
    decision_reason = models.CharField(max_length=1000, blank=True)
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
        related_name='consolidations_resolved')
    resolved_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.CheckConstraint(condition=~Q(canonical=F('duplicate')), name='consolidation_distinct_rows'),
            models.CheckConstraint(condition=Q(status__in=['PENDING', 'APPROVED', 'REJECTED', 'CANCELLED']),
                name='consolidation_known_status'),
        ]


class AnimalIdentityAlias(BaseRegistro):
    """Immutable mapping, rather than destructive replacement of foreign keys."""
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    duplicate = models.OneToOneField('core.Animal', on_delete=models.PROTECT, related_name='identity_alias')
    canonical = models.ForeignKey('core.Animal', on_delete=models.PROTECT, related_name='identity_aliases')
    resolution = models.OneToOneField(AnimalConsolidationRequest, on_delete=models.PROTECT)

    class Meta:
        app_label = 'core'
        constraints = [models.CheckConstraint(condition=~Q(canonical=F('duplicate')), name='alias_not_itself')]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValueError('An identity resolution cannot be rewritten.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('An identity resolution cannot be deleted.')
