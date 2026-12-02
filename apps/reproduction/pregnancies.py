"""Procedencia de la sugerencia paterna para el alta de un parto (SRS 3.2)."""
from uuid import UUID

from django.db.models import Q

from apps.animals.models import EstanciaAnimal
from apps.ranches.services import base_data


def events_match(episode, day):
    if episode is None:
        return False
    for event, expected in ((episode.breeding_event, 'BREEDING'), (episode.diagnosis_event, 'DIAGNOSIS')):
        if event and (event.ranch_id != episode.ranch_id or event.type != expected or event.effective_date > day):
            return False
    return True


def recorded_father(pregnancy):
    """Devuelve la referencia del episodio. Una etiqueta histórica libre no identifica un animal."""
    if pregnancy is None:
        return None
    event = pregnancy.breeding_event
    certainty = 'DECLARED'
    reference = pregnancy.father_reference
    if event is not None:
        if event.ranch_id != pregnancy.ranch_id or event.type != 'BREEDING' or not isinstance(event.data, dict):
            return None
        mothers = event.data.get('madre_ids')
        if mothers is not None and (not isinstance(mothers, list) or str(pregnancy.mother_id) not in mothers):
            return None
        sires = event.data.get('semental_ids', [])
        if not isinstance(sires, list):
            return None
        if reference:
            if sires and reference not in sires:
                return None
        elif len(sires) == 1:
            reference = sires[0]
        # Un empadre documentado respalda la sugerencia. La prueba genética de cada
        # cría se comprueba en store_parentage al aportar su propia evidencia.
        if event.data.get('certeza') == 'DOCUMENTED':
            certainty = 'DOCUMENTED'
    try:
        sire_id = UUID(str(reference))
    except ValueError:
        return None
    if sire_id.version != 4:
        return None
    return {'tipo': 'PRESUMED', 'animal_id': sire_id, 'certeza': certainty}


def episode_suggestions(rows, ranch_id):
    suggestions = {row.pk: recorded_father(row) for row in rows}
    ids = {item['animal_id'] for item in suggestions.values() if item}
    stays = {}
    for animal_id, start, end in EstanciaAnimal.objects.filter(
            ranch_id=ranch_id, animal_id__in=ids, animal__sex='MALE').exclude(
            Q(status='ANNULLED') | Q(animal__registry_status='ANNULLED')).values_list('animal_id', 'entry_date', 'exit_date'):
        stays.setdefault(animal_id, []).append((start, end))
    for row in rows:
        suggestion = suggestions.get(row.pk)
        if suggestion:
            periods = stays.get(suggestion['animal_id'], ())
            event_day = row.breeding_event.effective_date if row.breeding_event else None
            if not any(not event_day or start <= event_day and (not end or event_day <= end) for start, end in periods):
                suggestions[row.pk] = None
    return suggestions


def pregnancy_data(rows, ranch_id, *, show_fathers):
    suggestions = episode_suggestions(rows, ranch_id) if show_fathers else {}
    return [{**base_data(row), 'madre_id': row.mother_id, 'status': row.effective_status,
             **({'padre_sugerido': suggestions[row.pk]} if show_fathers else {})} for row in rows]
