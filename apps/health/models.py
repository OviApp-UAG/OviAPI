import uuid
from django.conf import settings
from django.db import models
from django.db.models import Q
from apps.core.base_models import BaseRegistro


class HealthProduct(BaseRegistro):
    identity = models.UUIDField(default=uuid.uuid4)
    revision = models.PositiveIntegerField(default=1)
    name = models.CharField(max_length=120)
    kind = models.CharField(max_length=40)
    unit = models.CharField(max_length=30)
    active = models.BooleanField(default=True)
    details = models.JSONField(default=dict)

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['identity', 'revision'], name='health_product_identity_revision')]


class HealthApplication(BaseRegistro):
    animal = models.ForeignKey('core.Animal', on_delete=models.PROTECT, related_name='treatments')
    stay = models.ForeignKey('core.EstanciaAnimal', on_delete=models.PROTECT)
    product = models.ForeignKey(HealthProduct, on_delete=models.PROTECT)
    effective_date = models.DateField()
    effective_time = models.DateTimeField(null=True, blank=True)
    effective_offset_minutes = models.SmallIntegerField(null=True, blank=True)
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    amount = models.DecimalField(max_digits=12, decimal_places=3)
    unit = models.CharField(max_length=30)
    route = models.CharField(max_length=80)
    reason = models.CharField(max_length=1000)
    next_date = models.DateField(null=True, blank=True)
    withdrawal_meat_days = models.PositiveIntegerField(null=True, blank=True)
    withdrawal_milk_days = models.PositiveIntegerField(null=True, blank=True)
    withdrawal_verified_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='verified_withdrawals')
    annulled = models.BooleanField(default=False)

    class Meta:
        app_label = 'core'
        constraints = [models.CheckConstraint(condition=Q(amount__gt=0), name='health_application_positive_amount')]


class WithdrawalAlert(BaseRegistro):
    animal = models.ForeignKey('core.Animal', on_delete=models.PROTECT)
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    destination = models.CharField(max_length=5)
    fingerprint = models.CharField(max_length=64)
    data = models.JSONField(default=dict)

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['animal', 'ranch', 'destination', 'fingerprint'], name='withdrawal_alert_content_unique')]


class WithdrawalAcknowledgement(BaseRegistro):
    alert = models.ForeignKey(WithdrawalAlert, on_delete=models.PROTECT)
    alert_version = models.PositiveIntegerField()
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    movement = models.ForeignKey('core.AnimalFact', on_delete=models.PROTECT, related_name='withdrawal_acknowledgements')
    reason = models.CharField(max_length=1000)

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['alert', 'movement'], name='one_withdrawal_ack_per_movement')]
