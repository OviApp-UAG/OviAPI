from django.db import models

from apps.core.base_models import BaseRegistro


class IdentifierRequest(BaseRegistro):
    stay = models.ForeignKey('core.EstanciaAnimal', on_delete=models.PROTECT, related_name='identifier_requests')
    previous = models.ForeignKey('core.IdentificadorAnimal', on_delete=models.PROTECT, null=True, related_name='+')
    issued = models.ForeignKey('core.IdentificadorAnimal', on_delete=models.PROTECT, null=True, related_name='+')
    kind = models.CharField(max_length=40)
    action = models.CharField(max_length=16)
    proposed_value = models.CharField(max_length=64)
    issuer = models.CharField(max_length=120, blank=True)
    reason = models.CharField(max_length=1000)
    evidence = models.ManyToManyField('core.EvidenceFile', blank=True, related_name='identifier_requests')
    missing_evidence_reason = models.CharField(max_length=1000, blank=True)
    status = models.CharField(max_length=16, default='PENDING')
    resolution_reason = models.CharField(max_length=1000, blank=True)
    resolved_at = models.DateTimeField(null=True)

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['stay', 'kind'], condition=models.Q(status='PENDING'),
                                               name='uniq_pending_identifier_kind_stay')]
