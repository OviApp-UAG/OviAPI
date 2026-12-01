"""Retira bytes de cargas abandonadas; conserva la identidad del intento."""
from datetime import timedelta
from django.core.management.base import BaseCommand
from django.db import transaction
from django.utils import timezone
from apps.accounts.services import _advisory_lock
from apps.storage.models import EvidenceFile
from apps.storage.backends import almacen


class Command(BaseCommand):
    help = 'Retira cargas sin vínculo ni actividad durante más de 24 horas.'

    def handle(self, **options):
        cutoff = timezone.now() - timedelta(hours=24)
        ids = EvidenceFile.objects.filter(status='UPLOADING', updated_at__lt=cutoff).values_list('pk', flat=True)
        count = 0
        for identity in list(ids):
            with transaction.atomic():
                _advisory_lock('evidence-file', str(identity))
                row = EvidenceFile.objects.select_for_update().filter(
                    pk=identity, status='UPLOADING', updated_at__lt=cutoff, links__isnull=True).first()
                if row is None:
                    continue
                if any(getattr(row, relation.get_accessor_name()).exists()
                       for relation in row._meta.related_objects if relation.many_to_many):
                    continue
                backend = almacen()
                obj = backend.consultar(row.object_key)
                if obj is not None:
                    backend.borrar(row.object_key, obj.version_id)
                row.status, row.rejection_reason = 'REJECTED', 'UPLOAD_EXPIRED'
                row.save(update_fields=['status', 'rejection_reason', 'updated_at'])
                count += 1
        self.stdout.write(str(count))
