"""Carga inicial, idempotente, del catálogo de razas y colores (REGLAS 5.1).

Solo incluye los códigos que aparecen en los ejemplos de DOC-002 y en los datos de prueba.
El resto de las razas y colores se agrega cuando se definan sus códigos oficiales.
"""

from django.core.management.base import BaseCommand
from django.db import transaction

from apps.animals.domain_models import AnimalCatalogValue

CATALOG_VERSION = "1.0"
INITIAL_VALUES = (
    ("BREED", "PELIBUEY", "Pelibuey"),
    ("BREED", "KATAHDIN", "Katahdin"),
    ("COLOR", "BLANCO", "Blanco"),
    ("COLOR", "NEGRO", "Negro"),
)


class Command(BaseCommand):
    help = "Carga los valores iniciales del catálogo de animales (versión 1.0). Se puede repetir sin duplicar."

    @transaction.atomic
    def handle(self, *args, **options):
        created = 0
        for kind, code, label in INITIAL_VALUES:
            _, was_created = AnimalCatalogValue.objects.get_or_create(
                kind=kind, code=code, version=CATALOG_VERSION, defaults={"label": label, "active": True},
            )
            created += was_created
        self.stdout.write(f"Catálogo {CATALOG_VERSION}: {created} creados, {len(INITIAL_VALUES) - created} ya existían.")
