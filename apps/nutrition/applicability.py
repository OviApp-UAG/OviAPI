"""Alcance explícito de una versión. Las dimensiones proceden de la ficha del animal."""
from apps.animals.estado_animal import GESTACIONES, LACTANCIAS_DECLARABLES, SIN_CRIAS_ACTIVAS


DIMENSIONS = {
    'sexo': {'FEMALE', 'MALE'},
    'gestacion': GESTACIONES,
    'lactancia': LACTANCIAS_DECLARABLES - {SIN_CRIAS_ACTIVAS},
    'sanidad': {'NO_ALERT', 'ISOLATED', 'REINTEGRATED'},
}


def scope_conditions(profile):
    """El valor escalar histórico sigue restringiendo el alcance si pertenece al catálogo."""
    conditions = dict(profile.criteria)
    for dimension in ('gestacion', 'lactancia', 'sanidad'):
        if profile.physiological_state in DIMENSIONS[dimension]:
            conditions.setdefault(dimension, profile.physiological_state)
    # Un criterio materno sólo puede cumplirse en hembras.
    if 'gestacion' in conditions or 'lactancia' in conditions:
        conditions.setdefault('sexo', 'FEMALE')
    return conditions


def matches_conditions(profile, state):
    if profile.species != 'OVINO' or state['etapa'] != profile.category or state['sexo'] not in DIMENSIONS['sexo']:
        return False
    conditions = scope_conditions(profile)
    if not conditions or any(value not in DIMENSIONS.get(key, ()) or state.get(key) != value
                             for key, value in conditions.items()):
        return False
    if ('gestacion' in conditions or 'lactancia' in conditions) and state['sexo'] != 'FEMALE':
        return False
    pregnant = state['gestacion'] in ('CONFIRMED', 'EXPOSED')
    nursing = state['lactancia'] == 'NURSING'
    if state['sexo'] == 'FEMALE':
        if state['lactancia'] == SIN_CRIAS_ACTIVAS or (state['lactancia'] == 'TO_CONFIRM' and (pregnant or profile.criteria)):
            return False
        if pregnant and 'gestacion' not in conditions:
            return False
        if nursing and ('lactancia' not in conditions or state['gestacion'] == 'NO_DIAGNOSIS'):
            return False
    if state['sanidad'] in ('ISOLATED', 'IN_TREATMENT') and 'sanidad' not in conditions:
        return False
    return True


def matches_weight(profile, weight):
    if profile.min_weight_kg is not None and (weight is None or weight < profile.min_weight_kg):
        return False
    if profile.max_weight_kg is not None and (weight is None or weight > profile.max_weight_kg):
        return False
    return True


def more_specific(candidate, other):
    """Inclusión estricta de alcances; dimensiones y kilos no reciben puntajes arbitrarios."""
    own, theirs = scope_conditions(candidate), scope_conditions(other)
    if not theirs.items() <= own.items():
        return False
    low, high = candidate.min_weight_kg, candidate.max_weight_kg
    other_low, other_high = other.min_weight_kg, other.max_weight_kg
    if other_low is not None and (low is None or low < other_low):
        return False
    if other_high is not None and (high is None or high > other_high):
        return False
    return own != theirs or low != other_low or high != other_high
