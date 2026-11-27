import uuid
from datetime import date


from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from apps.accounts.models import User
from apps.core.models import Animal, EstanciaAnimal, FolioEstancia, Ranch
from apps.reproduction.services import create_birth_atomic


class Command(BaseCommand):
    help = "Carga datos sintéticos aislados de D4-PARTO (A-06). No debe usarse en producción."

    def add_arguments(self, parser):
        parser.add_argument("--confirm", action="store_true", help="Confirma que se ejecuta un cargador sintético")

    def handle(self, *args, **options):
        if not options["confirm"]:
            raise CommandError("Requerido: --confirm")
        if not settings.DEBUG:
            raise CommandError("El cargador D4-PARTO está bloqueado cuando DEBUG=false.")

        mother_id = uuid.UUID("00000000-0000-4000-8000-000000006001")
        ranch_id = uuid.UUID("00000000-0000-4000-8000-000000000001")
        operation_id = uuid.UUID("00000000-0000-4000-8000-000000006005")
        device_id = uuid.UUID("00000000-0000-4000-8000-000000006099")

        with transaction.atomic():
            worker, _ = User.objects.get_or_create(username="qa-api002-worker", defaults={"first_name": "Trabajador QA"})
            owner, _ = User.objects.get_or_create(username="qa-api002-owner", defaults={"first_name": "Dueña QA"})

            ranch, created = Ranch.objects.get_or_create(
                id=ranch_id,
                defaults={
                    "name": "Rancho QA A sintético",
                    "country": "México",
                    "state": "Jalisco",
                    "municipality": "Municipio QA",
                    "locality": "Localidad A",
                    "descriptive_location": "Instalación ficticia A",
                    "timezone": "America/Mexico_City",
                    "official_owner": owner,
                    "created_by": owner,
                    "created_by_type": "USER",
                    "updated_by": owner,
                },
            )

            mother, created = Animal.objects.get_or_create(
                id=mother_id,
                defaults={
                    "sex": "FEMALE",
                    "breed_code": "PELIBUEY",
                    "breed_catalog_version": "1.0",
                    "color_code": "BLANCO",
                    "color_catalog_version": "1.0",
                    "registry_status": "PROVISIONAL",
                    "registered_at": timezone.now(),
                    "birth_date": date(2024, 1, 1),
                    "created_by": worker,
                    "created_by_type": "USER",
                    "updated_by": worker,
                },
            )

            EstanciaAnimal.objects.get_or_create(
                id=uuid.UUID("00000000-0000-4000-8000-000000016001"),
                defaults={
                    "animal": mother,
                    "ranch": ranch,
                    "entry_date": date(2026, 10, 1),
                    "entry_reason": "COMPRA",
                    "custodian": worker,
                    "status": "OPEN",
                    "created_by": worker,
                    "updated_by": worker,
                },
            )
            mother_stay = EstanciaAnimal.objects.get(pk="00000000-0000-4000-8000-000000016001")
            FolioEstancia.objects.get_or_create(
                estancia=mother_stay,
                ranch=ranch,
                defaults={
                    "folio": "QA-MADRE-001",
                    "folio_normalizado": "QA-MADRE-001",
                    "valid_from": timezone.now(),
                    "status": "EFFECTIVE",
                    "created_by": worker,
                    "updated_by": worker,
                },
            )

            payload = {
                "mother_id": str(mother_id),
                "ranch_id": str(ranch_id),
                "effective_date": "2026-11-10",
                "effective_time": "18:00:00Z",
                "registration_kind": "HISTORICAL",
                "pregnancy_id": None,
                "evidence_pending": True,
                "reason": "Gestación previa no documentada en el ensayo",
                "responsible": worker,
                "custodian": worker,
                "offspring": [
                    {"client_ref": "00000000-0000-4000-8000-000000006006", "folio": "QA-CRIA-001", "sex": "FEMALE", "breed_code": "PELIBUEY", "color_code": "BLANCO", "birth_condition": "LIVE", "birth_weight": "3.50"},
                    {"client_ref": "00000000-0000-4000-8000-000000006007", "folio": "QA-CRIA-002", "sex": "MALE", "breed_code": "PELIBUEY", "color_code": "BLANCO", "birth_condition": "LIVE", "birth_weight": "3.80"},
                ],
            }

            birth_id, version, operation = create_birth_atomic(
                author=worker,
                device_id=device_id,
                ranch=ranch,
                mother=mother,
                payload=payload,
                operation_id=operation_id,
                base_version=1,
            )

        self.stdout.write(self.style.SUCCESS(
            f"D4-PARTO cargado: parto={birth_id}, version={version}, operation={operation.operation_id}"
        ))
