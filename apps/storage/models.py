"""Referencia confirmada a evidencia privada; no concede acceso por conocer un UUID."""
from django.conf import settings
from django.db import models
from apps.core.base_models import BaseRegistro


class EvidenceFile(BaseRegistro):
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    uploader = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    purpose = models.CharField(max_length=40)
    status = models.CharField(max_length=20, default='PENDING')
    content_type = models.CharField(max_length=80)
    size_bytes = models.PositiveIntegerField()
    sha256 = models.CharField(max_length=64)
    object_key = models.CharField(max_length=1000)

    class Meta:
        app_label = 'core'
