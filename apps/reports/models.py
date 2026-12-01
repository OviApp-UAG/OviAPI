from django.core.exceptions import ValidationError
from django.db import models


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
