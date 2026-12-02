"""Propuestas de transferencia que todavía no cambian la pertenencia."""
from django.db import models
from apps.core.base_models import BaseRegistro


class TransferProposal(BaseRegistro):
    origin = models.ForeignKey('core.Ranch', on_delete=models.PROTECT, related_name='outgoing_proposals')
    destination = models.ForeignKey('core.Ranch', on_delete=models.PROTECT, related_name='incoming_proposals')
    delivery_date = models.DateField(null=True, blank=True)
    status = models.CharField(max_length=20, default='DRAFT')
    proposed_at = models.DateTimeField(null=True, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)
    concluded_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = 'core'


class TransferProposalMember(BaseRegistro):
    proposal = models.ForeignKey(TransferProposal, on_delete=models.PROTECT, related_name='members')
    animal = models.ForeignKey('core.Animal', on_delete=models.PROTECT)
    origin_stay = models.ForeignKey('core.EstanciaAnimal', on_delete=models.PROTECT)
    destination_folio = models.ForeignKey('core.FolioEstancia', on_delete=models.PROTECT, null=True, blank=True)
    origin_resource_version = models.PositiveIntegerField()

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['proposal', 'animal'], name='transfer_proposal_unique_animal')]
