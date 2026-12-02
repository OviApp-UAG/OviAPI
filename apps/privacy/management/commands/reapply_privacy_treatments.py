from django.core.management.base import BaseCommand

from apps.privacy.services import reapply_privacy_treatments


class Command(BaseCommand):
    help = 'Reaplica disposiciones de privacidad aprobadas después de restaurar una copia.'

    def handle(self, *args, **options):
        count = reapply_privacy_treatments()
        self.stdout.write(self.style.SUCCESS(f'Tratamientos reaplicados: {count}'))
