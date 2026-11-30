"""Acreditaciones comprobadas por un responsable; nunca autodeclaradas por HTTP."""
from django.conf import settings
from django.db import models
from django.db.models import Q
from django.utils import timezone

from apps.core.base_models import BaseRegistro


class ProfessionalAccreditation(BaseRegistro):
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='accreditations')
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT, related_name='accreditations')
    reference = models.CharField(max_length=120)
    verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='verified_accreditations')
    valid_from = models.DateTimeField()
    valid_until = models.DateTimeField(null=True, blank=True)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = 'accounts'
        constraints = [
            models.CheckConstraint(condition=~Q(user=models.F('verified_by')), name='accreditation_no_self_verification'),
            models.CheckConstraint(condition=Q(valid_until__isnull=True) | Q(valid_until__gt=models.F('valid_from')), name='accreditation_valid_interval'),
        ]


class DatabaseAccreditationReader:
    def is_verified(self, actor, scope):
        now = timezone.now()
        return ProfessionalAccreditation.objects.filter(
            user=actor, ranch_id=scope.id, active=True, valid_from__lte=now,
        ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now)).exists()
