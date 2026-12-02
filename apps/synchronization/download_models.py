from django.conf import settings
from django.db import models

from apps.core.base_models import BaseRegistro


class OfflineDownload(BaseRegistro):
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='offline_downloads')
    authorization = models.ForeignKey('core.AutorizacionOffline', on_delete=models.PROTECT)
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    operation_id = models.UUIDField()
    fingerprint = models.CharField(max_length=64)
    expires_at = models.DateTimeField(db_index=True)
    manifest = models.JSONField(default=dict)
    access_snapshot = models.JSONField(default=dict)
    confirmed_at = models.DateTimeField(null=True)
    confirmation_operation_id = models.UUIDField(null=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=('author', 'operation_id'), name='offline_download_operation_unique'),
            models.UniqueConstraint(fields=('author', 'confirmation_operation_id'), name='offline_confirm_operation_unique'),
        ]


class OfflineDownloadPart(models.Model):
    download = models.ForeignKey(OfflineDownload, on_delete=models.CASCADE, related_name='parts')
    number = models.PositiveIntegerField()
    content = models.BinaryField()

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=('download', 'number'), name='offline_download_part_unique')]
