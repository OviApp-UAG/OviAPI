"""Canonical aliases retain the identifiers used by historic records and offspring."""


def canonical_id(animal_id):
    from apps.reproduction.correction_models import AnimalIdentityAlias
    from apps.core.exceptions import StateConflict
    current, seen = animal_id, set()
    while True:
        if current in seen:
            raise StateConflict()
        seen.add(current)
        parent = AnimalIdentityAlias.objects.filter(duplicate_id=current).values_list('canonical_id', flat=True).first()
        if parent is None:
            return current
        current = parent


def family_ids(animal_id, ranch_id):
    """Only identities linked in the ranch being queried; never opens another ranch."""
    from apps.reproduction.correction_models import AnimalIdentityAlias
    root = canonical_id(animal_id)
    identities = {root, animal_id}
    while True:
        found = set(AnimalIdentityAlias.objects.filter(ranch_id=ranch_id,
            canonical_id__in=identities).values_list('duplicate_id', flat=True))
        new = found - identities
        if not new:
            return identities
        identities.update(new)


def identity_data(animal_id, ranch_id):
    from apps.reproduction.correction_models import AnimalIdentityAlias
    root = canonical_id(animal_id)
    family = family_ids(root, ranch_id)
    return {'canonical_animal_id': str(root), 'is_canonical': root == animal_id,
        'historical_animal_ids': sorted(str(identity) for identity in family),
        'identity_resolutions': [str(value) for value in AnimalIdentityAlias.objects.filter(
            ranch_id=ranch_id, duplicate_id__in=family).values_list('resolution_id', flat=True)]}
