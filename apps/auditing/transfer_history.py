"""Alcance histórico que nace de estancias efectivamente transferidas."""
from django.db.models import Q

from apps.accounts.access_policy import PermissionCode
from apps.animals.domain_models import AnimalFact
from apps.animals.models import Medicion
from apps.animals.movement_models import TransferProposalMember
from apps.health.models import HealthApplication
from apps.reproduction.models import Parto


def predecessor(stay):
    return TransferProposalMember.objects.filter(
        destination_folio__estancia=stay, animal_id=stay.animal_id,
        proposal__status='ACCEPTED', proposal__concluded_at__isnull=False,
    ).select_related('origin_stay', 'proposal').first()


# Cada campo compartido es escalar. Se excluyen textos libres, archivos,
# identificadores de personas, finanzas y datos de animales distintos.
SHARED_RESOURCES = {
    'MEDICION': (PermissionCode.MEASUREMENT_READ, 'INVENTORY',
                 {'tipo', 'type', 'fecha_efectiva', 'effective_date', 'value', 'valor', 'peso_kg', 'unidad', 'unit'}),
    'HEALTHAPPLICATION': (PermissionCode.HEALTH_READ, 'HEALTH',
                          {'fecha_efectiva', 'effective_date', 'withdrawal_meat_days', 'withdrawal_milk_days',
                           'annulled', 'retiro_carne_dias', 'retiro_leche_dias'}),
    'ANIMALFACT': (PermissionCode.ANIMAL_READ, 'INVENTORY',
                   {'tipo', 'kind', 'fecha_efectiva', 'effective_date', 'annulled'}),
    'PARTO': (PermissionCode.BIRTH_READ, 'BIRTHS', {'fecha_efectiva', 'effective_date', 'status'}),
}


def shared_history(stay, grants):
    match = Q(pk__in=[])
    link = predecessor(stay)
    seen = {stay.pk}
    while link and link.origin_stay_id not in seen:
        origin = link.origin_stay
        seen.add(origin.pk)
        date_range = {'effective_date__range': (origin.entry_date, origin.exit_date)}
        resources = {
            'MEDICION': Medicion.objects.filter(stay=origin, **date_range),
            'HEALTHAPPLICATION': HealthApplication.objects.filter(stay=origin, **date_range),
            'ANIMALFACT': AnimalFact.objects.filter(stay=origin, kind__in=['WEANING', 'ISOLATION', 'REINTEGRATION'], **date_range),
            'PARTO': Parto.objects.filter(mother_id=origin.animal_id, ranch_id=origin.ranch_id, **date_range),
        }
        for resource_type, rows in resources.items():
            if SHARED_RESOURCES[resource_type][:2] in grants:
                match |= Q(scope=f'ranch:{origin.ranch_id}', resource_type__iexact=resource_type,
                           resource_id__in=rows.values('pk'))
        link = predecessor(origin)
    return match


def shared_event(event, projected):
    fields = SHARED_RESOURCES[event.resource_type.upper()][2]
    return {
        **projected, 'actor_id': None, 'actor_type': None, 'scope': None, 'resolution_id': None, 'motivo': '',
        'changes': [
            change for change in projected['changes'] if change['field'] in fields
            and all(value is None or type(value) in (str, int, float, bool)
                    for value in (change.get('before'), change.get('after')))
        ],
        'historial_transferido': True,
        'correccion_historica': event.action in ('CORRECT', 'ANNUL'),
    }
