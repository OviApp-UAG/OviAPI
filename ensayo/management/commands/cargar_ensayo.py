import json

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import connection

from ensayo.salvaguardas import nombre_base_valido
from ensayo.sintetico import cargar_base_sintetica


class Command(BaseCommand):
    help = 'Carga la base sintética del ensayo de concurrencia. Solo con config.settings_ensayo.'

    def add_arguments(self, parser):
        parser.add_argument('--confirmar', action='store_true', help='Confirma que es una base de ensayo desechable')

    def handle(self, *args, **options):
        if not options['confirmar']:
            raise CommandError('Requerido: --confirmar')
        if not getattr(settings, 'OVIAPI_ENSAYO_ACTIVO', False):
            raise CommandError('Solo se ejecuta con config.settings_ensayo.')
        if not nombre_base_valido(connection.settings_dict['NAME']):
            raise CommandError('La base no es de ensayo (su nombre debe terminar en _ensayo).')
        self.stdout.write(json.dumps(cargar_base_sintetica(), ensure_ascii=False))
