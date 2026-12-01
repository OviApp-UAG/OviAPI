"""Invitaciones internas; pertenecer a una asociación nunca invita a un rancho."""
from django.conf import settings
from django.db import models
from apps.core.base_models import BaseRegistro


class InstitutionalInvitation(BaseRegistro):
    association = models.ForeignKey('core.Association', on_delete=models.PROTECT)
    phone = models.CharField(max_length=16)
    profile = models.CharField(max_length=40)
    profile_version = models.CharField(max_length=20, default='1.0')
    permissions = models.JSONField(default=list)
    ranches = models.ManyToManyField('core.Ranch', blank=True)
    invited_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                  related_name='institutional_invitations_sent')
    accepted_link = models.ForeignKey('core.Vinculo', on_delete=models.PROTECT, null=True)
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=10, default='PENDING', choices=[(x, x) for x in
        ('PENDING', 'ACCEPTED', 'REJECTED', 'CANCELLED', 'EXPIRED')])

    class Meta:
        app_label = 'core'
        indexes = [models.Index(fields=['phone', 'status', 'expires_at'], name='institutional_invitation_inbox')]
