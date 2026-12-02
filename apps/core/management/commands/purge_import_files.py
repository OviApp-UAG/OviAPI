from django.core.management.base import BaseCommand
from django.utils import timezone
from apps.imports.models import ImportSimulation


class Command(BaseCommand):
    help = "Retira originales XLSX vencidos a 30 días y conserva resúmenes auditables."

    def handle(self, *args, **options):
        count = ImportSimulation.objects.filter(file_expires_at__lte=timezone.now(), original_content__isnull=False).update(original_content=None)
        self.stdout.write(str(count))
