"""Persistencia de artefactos de exportación (API-053)."""
from django.conf import settings
from django.db import models

from apps.core.base_models import BaseRegistro
from apps.ranches.models import Ranch


class DataExport(BaseRegistro):
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="exports")
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="data_exports")
    sections = models.JSONField(default=list)
    cut_at = models.DateField()
    date_from = models.DateField(null=True, blank=True)
    date_to = models.DateField(null=True, blank=True)
    manifest = models.JSONField(default=dict)

    class Meta:
        app_label = "core"
        indexes = [models.Index(fields=["ranch", "created_at"], name="data_export_ranch_date")]


class DataExportPart(BaseRegistro):
    export = models.ForeignKey(DataExport, on_delete=models.PROTECT, related_name="parts")
    part_number = models.PositiveIntegerField()
    filename = models.CharField(max_length=120)
    content_type = models.CharField(max_length=100, default="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    sha256 = models.CharField(max_length=64)
    byte_size = models.PositiveIntegerField()
    content = models.BinaryField()

    class Meta:
        app_label = "core"
        constraints = [models.UniqueConstraint(fields=["export", "part_number"], name="uniq_data_export_part")]
