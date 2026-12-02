"""Datos persistentes de API-038: referencia de destete versionada por rancho (RF-11, SRS §6.4).

- La referencia inicial de 75 días no se guarda: es la versión 1 implícita de cada rancho.
  Así una consulta nunca escribe (ADR-008) y un rancho nuevo ya tiene referencia.
- Cada cambio crea una versión nueva con motivo; las anteriores no se modifican.
- Una vista previa conserva qué crías existentes cambiarían y con qué versiones; solo se aplica
  con confirmación expresa y no cambia fechas hasta entonces.
- La fecha prevista de una cría existente solo cambia por confirmación; si no se confirma, se fija
  la que ya tenía para que la versión nueva rija solo nacimientos futuros.
- El detalle de destete enlaza el hecho de destete con su peso, destino y fecha prevista.
"""
from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.base_models import BaseRegistro


class WeaningAlertAcknowledgement(models.Model):
    recipient = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    alert_id = models.UUIDField()
    acknowledged_at = models.DateTimeField(auto_now_add=True)
    silenced = models.BooleanField(default=False)

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['recipient', 'ranch', 'alert_id'],
                                               name='weaning_alert_recipient_unique')]


class WeaningReference(BaseRegistro):
    """Versión 2 en adelante de la referencia de destete de un rancho."""
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT, related_name='weaning_references')
    number = models.PositiveIntegerField()
    reference_days = models.PositiveIntegerField()
    effective_from = models.DateField()
    reason = models.CharField(max_length=1000)
    preview = models.OneToOneField('core.WeaningPreview', on_delete=models.PROTECT, related_name='reference')

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=['ranch', 'number'], name='weaning_reference_number_per_ranch'),
            models.CheckConstraint(condition=Q(number__gte=2), name='weaning_reference_number_after_initial'),
            models.CheckConstraint(condition=Q(reference_days__gte=1), name='weaning_reference_days_positive'),
        ]


class WeaningPreview(BaseRegistro):
    """Vista previa de un cambio de referencia; `version` es la `preview_version` del contrato."""
    STATUS_CHOICES = (('PENDING', 'Pendiente'), ('APPLIED', 'Aplicada'))

    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT, related_name='weaning_previews')
    base_number = models.PositiveIntegerField()
    base_days = models.PositiveIntegerField()
    reference_days = models.PositiveIntegerField()
    apply_existing = models.BooleanField()
    reason = models.CharField(max_length=1000)
    offspring = models.JSONField(default=list)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default='PENDING')
    applied_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.CheckConstraint(condition=Q(reference_days__gte=1), name='weaning_preview_days_positive'),
            models.CheckConstraint(condition=Q(status='PENDING', applied_at__isnull=True)
                                   | Q(status='APPLIED', applied_at__isnull=False), name='weaning_preview_applied_state'),
        ]


class WeaningExpectation(BaseRegistro):
    """Referencia fijada a una cría existente al aplicar un cambio; la más reciente rige."""
    SOURCE_CHOICES = (('CONFIRMED', 'Confirmada para existentes'), ('KEPT', 'Conservada al cambiar la referencia'))

    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT, related_name='+')
    animal = models.ForeignKey('core.Animal', on_delete=models.PROTECT, related_name='weaning_expectations')
    reference_number = models.PositiveIntegerField()
    reference_days = models.PositiveIntegerField()
    source = models.CharField(max_length=10, choices=SOURCE_CHOICES)
    preview = models.ForeignKey(WeaningPreview, on_delete=models.PROTECT, related_name='expectations')

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=['preview', 'animal'], name='weaning_expectation_once_per_preview'),
            models.CheckConstraint(condition=Q(reference_days__gte=1), name='weaning_expectation_days_positive'),
        ]
        indexes = [models.Index(fields=['ranch', 'animal', '-created_at'], name='weaning_expectation_lookup')]


class WeaningDetail(BaseRegistro):
    """Peso, destino y fecha prevista de un destete confirmado con `confirm_weaning`."""
    fact = models.OneToOneField('core.AnimalFact', on_delete=models.PROTECT, related_name='weaning_detail')
    measurement = models.OneToOneField('core.Medicion', null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    corral_declared = models.BooleanField()
    destination_corral = models.ForeignKey('core.Corral', null=True, blank=True, on_delete=models.PROTECT, related_name='+')
    reference_number = models.PositiveIntegerField(null=True, blank=True)
    reference_days = models.PositiveIntegerField(null=True, blank=True)
    expected_date = models.DateField(null=True, blank=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.CheckConstraint(condition=Q(corral_declared=True) | Q(destination_corral__isnull=True),
                                   name='weaning_detail_corral_only_if_declared'),
        ]
