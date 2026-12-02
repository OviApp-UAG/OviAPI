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


from django.core.exceptions import ValidationError


class IndicatorSnapshot(models.Model):
    """Immutable response version for one indicator query and source revision."""

    ranch_id = models.UUIDField(db_index=True)
    query_key = models.CharField(max_length=64)
    calculation_version = models.PositiveIntegerField()
    source_data_version = models.CharField(max_length=64)
    payload = models.JSONField()
    emitted_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'reports'
        constraints = [
            models.UniqueConstraint(
                fields=['ranch_id', 'query_key', 'calculation_version'],
                name='indicator_snapshot_version_unique',
            ),
        ]
        ordering = ['calculation_version']

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ValidationError('Las instantáneas de indicadores son inmutables; crea una versión nueva.')
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValidationError('Las instantáneas de indicadores emitidas no se eliminan.')
