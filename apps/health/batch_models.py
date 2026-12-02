from django.conf import settings
from django.db import models
from apps.core.base_models import BaseRegistro


class TreatmentBatch(BaseRegistro):
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    effective_date = models.DateField()
    effective_hour = models.CharField(max_length=32, blank=True, default='')
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)

    class Meta:
        app_label = 'core'


class TreatmentBatchMember(BaseRegistro):
    batch = models.ForeignKey(TreatmentBatch, on_delete=models.PROTECT, related_name='members')
    animal = models.ForeignKey('core.Animal', on_delete=models.PROTECT)
    stay = models.ForeignKey('core.EstanciaAnimal', on_delete=models.PROTECT)
    application = models.OneToOneField('core.HealthApplication', null=True, on_delete=models.PROTECT)
    excluded_reason = models.CharField(max_length=1000, blank=True)

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['batch', 'animal'], name='treatment_batch_member_unique'),
            models.CheckConstraint(condition=(models.Q(application__isnull=False, excluded_reason='') |
                (models.Q(application__isnull=True) & ~models.Q(excluded_reason=''))), name='treatment_batch_member_result')]


