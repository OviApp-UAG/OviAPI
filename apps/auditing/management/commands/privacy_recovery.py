"""Preserve minimal signed dispositions outside the database being restored."""
from pathlib import Path

from django.core import signing
from django.core.management.base import BaseCommand, CommandError
from django.db import connection, transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.auditing.models import RetentionSuppression
from apps.auditing.retention import reapply_suppressions
from apps.privacy.services import privacy_dispositions, reapply_privacy_treatments


SALT = 'oviapp.privacy-recovery.v1'


class Command(BaseCommand):
    help = 'Exporta disposiciones firmadas o las reconcilia antes de reabrir un respaldo.'

    def add_arguments(self, parser):
        parser.add_argument('action', choices=('export', 'reapply'))
        parser.add_argument('file', type=Path, help='Archivo bajo custodia separada del respaldo.')
        parser.add_argument('--required-through', help='Instante con zona hasta el que debe cubrir el registro.')

    def handle(self, *args, **options):
        path = options['file']
        if options['action'] == 'export':
            if options['required_through']:
                raise CommandError('--required-through solo se usa al reconciliar.')
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ, READ ONLY')
                    cursor.execute('SELECT transaction_timestamp()')
                    covered = cursor.fetchone()[0]
                suppressed = list(RetentionSuppression.objects.order_by('suppressed_at', 'id').values(
                    'model_label', 'object_id', 'category', 'policy_key', 'suppressed_at'))
                for item in suppressed:
                    item['suppressed_at'] = item['suppressed_at'].isoformat()
                ledger = {'schema': 1, 'covered': covered.isoformat(), 'suppressions': suppressed,
                          'privacy': list(privacy_dispositions())}
            try:
                with path.open('x', encoding='ascii') as output:
                    output.write(signing.dumps(ledger, salt=SALT))
            except OSError as exc:
                raise CommandError('No se pudo crear un archivo nuevo para el registro protegido.') from exc
            self.stdout.write(f'Registro firmado con corte {ledger["covered"]}.')
            return
        try:
            required = parse_datetime(options['required_through'] or '')
        except ValueError as exc:
            raise CommandError('El corte de recuperación debe ser una fecha con zona.') from exc
        if required is None or timezone.is_naive(required):
            raise CommandError('Indica --required-through con el último instante que se debe reconciliar, incluida la zona.')
        try:
            ledger = signing.loads(path.read_text(encoding='ascii'), salt=SALT)
        except (OSError, ValueError, signing.BadSignature) as exc:
            raise CommandError('El registro de recuperación no se pudo autenticar.') from exc
        covered = parse_datetime(ledger['covered'])
        if ledger['schema'] != 1 or covered is None or covered < required:
            raise CommandError('El registro no acredita las disposiciones hasta el corte requerido.')
        with transaction.atomic():
            suppressed = reapply_suppressions(dispositions=ledger['suppressions'])
            treatments = reapply_privacy_treatments(dispositions=ledger['privacy'])
        self.stdout.write(f'Tratamientos reconciliados: {treatments}. Supresiones: {suppressed}.')
