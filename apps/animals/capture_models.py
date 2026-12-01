from django.conf import settings
from django.db import models
from apps.core.base_models import BaseRegistro


class WeightMilestone(models.Model):
    code = models.CharField(max_length=40, primary_key=True)
    label = models.CharField(max_length=120)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = 'core'


class WeightCapture(BaseRegistro):
    measurement = models.OneToOneField('core.Medicion', on_delete=models.PROTECT)
    milestone = models.ForeignKey(WeightMilestone, null=True, on_delete=models.PROTECT)
    extraordinary_confirmed = models.BooleanField(default=False)
    reason = models.CharField(max_length=1000, blank=True)

    class Meta:
        app_label = 'core'


class CorralAssignment(BaseRegistro):
    animal = models.ForeignKey('core.Animal', on_delete=models.PROTECT)
    stay = models.ForeignKey('core.EstanciaAnimal', on_delete=models.PROTECT)
    previous_corral = models.ForeignKey('core.Corral', null=True, on_delete=models.PROTECT, related_name='+')
    corral = models.ForeignKey('core.Corral', null=True, on_delete=models.PROTECT, related_name='+')
    effective_date = models.DateField()
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reason = models.CharField(max_length=1000, blank=True)

    class Meta:
        app_label = 'core'
