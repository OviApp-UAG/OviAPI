from rest_framework.exceptions import NotFound, ValidationError

from apps.accounts.access_policy import PermissionCode as P
from apps.associations.services import regla_edicion_parto
from apps.core.domain import actor_stay, write_operation
from apps.core.exceptions import StateConflict
from apps.ranches.services import assert_version
from apps.reproduction.models import CriaParto

from .completion import CATALOG_ATTRIBUTES, current_missing, ficha_detail
from .movement_models import TransferProposalMember
from .registration import CATALOG_VERSION, check_catalogs


def edit_animal(actor, ranch_id, animal_id, values, request_id):
    permission = P.ANIMAL_EDIT_DIRECT
    section = 'IDENTIFICATION'

    def change(ranch):
        stay = actor_stay(actor, ranch.pk, animal_id, permission, lock=True, section=section)
        animal = stay.animal
        if TransferProposalMember.objects.filter(origin_stay=stay, destination_folio__isnull=False).exists():
            raise NotFound()
        if stay.status != 'OPEN' or animal.registry_status in ('ANNULLED', 'UNDER_REVIEW'):
            raise StateConflict()
        assert_version(animal, values)

        catalog_fields = CATALOG_ATTRIBUTES.keys() & values.keys()
        if catalog_fields:
            child = CriaParto.objects.filter(animal=animal, birth__ranch=ranch).exclude(
                birth__status='ANNULLED',
            ).select_related('birth').first()
            if child and regla_edicion_parto(child.birth).requiere_correccion_institucional:
                raise StateConflict()
            missing_fields = catalog_fields & current_missing(stay)
            if missing_fields:
                raise ValidationError({field: 'Completa el dato pendiente desde completions/.' for field in missing_fields})
        check_catalogs(values, known_only=True)

        fields = {'raza_codigo': 'breed_code', 'color_codigo': 'color_code', 'observaciones': 'observations'}
        before = {}
        after = {}
        changes = {}
        for field, attribute in fields.items():
            previous = getattr(animal, attribute)
            if field in values and values[field] != previous:
                before[field] = previous
                after[field] = values[field]
                changes[attribute] = values[field]
        for code in ('breed', 'color'):
            if f'{code}_code' in changes:
                changes[f'{code}_catalog_version'] = CATALOG_VERSION

        if not changes:
            return animal, ficha_detail(actor, ranch_id, stay), {'skip': True}

        for attribute, value in changes.items():
            setattr(animal, attribute, value)
        animal.version += 1
        animal.updated_by = actor
        animal.save(update_fields=[*changes, 'version', 'updated_by', 'updated_at'])
        return animal, ficha_detail(actor, ranch_id, stay), {'action': 'UPDATE', 'before': before, 'after': after}

    return write_operation(actor, ranch_id, permission, values, 'ANIMAL_UPDATE', str(animal_id), request_id,
                           change, section=section)
