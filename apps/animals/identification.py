"""API-015: corrección de folio y consulta de identificadores de un animal (REGLAS 5.1).

El folio capturado cambia sin cambiar la identidad del animal (su UUID). El folio anterior
queda retirado y reservado: no vuelve a quedar libre para otro animal del rancho.
"""

from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import IntegrityError, transaction
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.accounts.access_policy import PermissionCode
from apps.core.domain import actor_stay, json_data, metadata, ranch_today, write_operation
from apps.core.exceptions import AnimalFolioConflict, StateConflict, VersionConflict

from .models import FolioEstancia, IdentificadorAnimal, normalize_folio
from .projections import animal_data, permitted_detail

SECTION = 'IDENTIFICATION'


def correct_folio(actor, ranch_id, animal_id, values, request_id):
    def create(ranch):
        stay = actor_stay(actor, ranch_id, animal_id, PermissionCode.ANIMAL_EDIT_DIRECT, lock=True, section=SECTION)
        animal = stay.animal
        if stay.status != 'OPEN' or animal.registry_status in ('ANNULLED', 'UNDER_REVIEW'):
            raise StateConflict()
        if animal.version != values['base_version']:
            raise VersionConflict()
        current = stay.folios.select_for_update().filter(status='EFFECTIVE').first()
        if current is None:
            raise StateConflict()
        folio = values['folio']
        try:
            normalized = normalize_folio(folio)
        except DjangoValidationError as exc:
            raise ValidationError({'folio': exc.messages}) from exc
        if normalized == current.folio_normalizado:
            raise ValidationError({'folio': 'El folio indicado ya es el vigente.'})
        taken = FolioEstancia.objects.filter(ranch_id=ranch_id, folio_normalizado=normalized).exclude(status='ANNULLED')
        if taken.exists():
            raise AnimalFolioConflict()

        now = timezone.now()
        previous_folio, previous_version = current.folio, animal.version
        current.status = 'RETIRED'
        current.valid_until = now
        current.version += 1
        current.updated_by = actor
        current.save(update_fields=['status', 'valid_until', 'version', 'updated_by', 'updated_at'])
        try:
            with transaction.atomic():
                created = FolioEstancia.objects.create(
                    **metadata(actor), estancia=stay, ranch=ranch, folio=folio, folio_normalizado=normalized,
                    valid_from=now, motivo=values['motivo'],
                )
        except IntegrityError as exc:
            if getattr(getattr(exc.__cause__, 'diag', None), 'constraint_name', None) != 'uniq_folio_normalizado_ranch':
                raise
            raise AnimalFolioConflict() from exc
        animal.version += 1
        animal.updated_by = actor
        animal.save(update_fields=['version', 'updated_by', 'updated_at'])
        result = permitted_detail(actor, ranch_id, animal_data(stay, ranch_today(ranch)))
        return animal, result, {
            'action': 'CORRECT',
            'before': {'folio': previous_folio, 'version': previous_version},
            'after': {'folio': created.folio, 'version': animal.version},
        }

    return write_operation(
        actor, ranch_id, PermissionCode.ANIMAL_EDIT_DIRECT, values, 'ANIMAL_FOLIO_CORRECTION', str(animal_id),
        request_id, create, section=SECTION,
    )


def identifier_rows(actor, ranch_id, animal_id, filters):
    stay = actor_stay(actor, ranch_id, animal_id, PermissionCode.ANIMAL_READ, section=SECTION)
    rows = IdentificadorAnimal.objects.filter(animal_id=animal_id, ranch_id=ranch_id)
    if stay.status == 'CLOSED' and stay.exit_date is not None:
        next_day = datetime.combine(stay.exit_date + timedelta(days=1), time.min, ZoneInfo(stay.ranch.timezone))
        rows = rows.filter(created_at__lt=next_day, valid_from__lt=next_day,
                           created_at__lte=stay.updated_at, valid_from__lte=stay.updated_at)
    for name in ('tipo', 'status'):
        if filters.get(name):
            rows = rows.filter(**{name: filters[name]})
    return [json_data({
        'id': row.pk, 'version': row.version, 'created_at': row.created_at,
        'tipo': row.tipo, 'valor': row.valor, 'emisor': row.emisor, 'status': row.status,
        'estado_verificacion': row.verification_status, 'verificado_en': row.verified_at,
        'valid_from': row.valid_from, 'retired_at': row.retired_at,
    }) for row in rows]
