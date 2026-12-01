from django.core.management.base import BaseCommand

from apps.auditing.retention import apply_retention, reapply_suppressions


class Command(BaseCommand):
    help = "Aplica políticas de retención y reaplica supresiones de respaldos restaurados."

    def add_arguments(self, parser):
        parser.add_argument("--reapply-suppressions", action="store_true")
        parser.add_argument("--backup-cutoff", help="Instante ISO-8601 del respaldo restaurado.")

    def handle(self, *args, **options):
        if options["reapply_suppressions"]:
            from django.utils.dateparse import parse_datetime
            cutoff = parse_datetime(options["backup_cutoff"]) if options["backup_cutoff"] else None
            if options["backup_cutoff"] and cutoff is None:
                self.stderr.write("--backup-cutoff debe ser una fecha ISO-8601.")
                return
            result = reapply_suppressions(backup_cutoff=cutoff)
        else:
            result = apply_retention()
        self.stdout.write(self.style.SUCCESS(str(result)))
