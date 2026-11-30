from django.conf import settings
from django.db import models
from django.db.models import Q
from apps.core.base_models import BaseRegistro


class BirthReservation(BaseRegistro):
    mother = models.ForeignKey('core.Animal', on_delete=models.PROTECT, related_name='birth_reservations')
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    holder = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    device_id = models.UUIDField()
    heartbeat_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=10, default='ACTIVE', choices=[(x, x) for x in ('ACTIVE', 'RELEASED', 'EXPIRED', 'CONSUMED')])

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=['mother'], condition=Q(status='ACTIVE'), name='one_active_birth_reservation'),
            models.CheckConstraint(condition=Q(status__in=['ACTIVE', 'RELEASED', 'EXPIRED', 'CONSUMED']), name='birth_reservation_known_status'),
            models.CheckConstraint(condition=Q(expires_at__gt=models.F('heartbeat_at')), name='birth_reservation_expiry_after_beat'),
        ]


class BirthReview(BaseRegistro):
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    mother = models.ForeignKey('core.Animal', on_delete=models.PROTECT)
    status = models.CharField(max_length=20, default='UNDER_REVIEW')
    reason = models.CharField(max_length=80)
    payload = models.JSONField()

    class Meta:
        app_label = 'core'
