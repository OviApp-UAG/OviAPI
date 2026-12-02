"""Cambios tipados del parto y sus hechos derivados, dentro de la misma transacción."""
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import ValidationError

from apps.accounts.serializers import StrictSerializer, StrictCharField
from apps.accounts.services import _advisory_lock
from apps.animals.completion import CATALOG_ATTRIBUTES, UNKNOWN_CATALOG_CODES
from apps.animals.models import Animal, EstanciaAnimal
from apps.animals.parentage import store_parentage
from apps.animals.registration import CATALOG_VERSION, check_catalogs
from apps.animals.serializers import ParentInput
from apps.core.domain import StrictDate, StrictNumber, TimeWithZoneField, UUID4Field, effective_time, metadata
from apps.core.exceptions import StateConflict, VersionConflict
from apps.core.versioning import BaseVersionField
from .births import validate_mother
from .models import CriaParto, Gestacion, Parto
from .pregnancies import episode_suggestions, events_match


class ChildChange(StrictSerializer):
    animal_id = UUID4Field()
    base_version = BaseVersionField()
    padre = ParentInput(required=False)
    sexo = serializers.ChoiceField(choices=['FEMALE', 'MALE', 'UNDETERMINED'], required=False)
    raza_codigo = StrictCharField(max_length=40, required=False)
    color_codigo = StrictCharField(max_length=40, required=False)
    peso_nacimiento_kg = StrictNumber(max_digits=6, decimal_places=2, min_value=0.01, required=False)
    condicion_nacimiento = serializers.ChoiceField(choices=['LIVE', 'STILLBORN'], required=False)

    def validate(self, values):
        if not set(values).difference(('animal_id', 'base_version')):
            raise ValidationError('Indica un dato de la cría que deba corregirse.')
        return values


class ChildIdentity(StrictSerializer):
    animal_id = UUID4Field()
    base_version = BaseVersionField()


class ReplacementFiles(StrictSerializer):
    old_file_id = UUID4Field()
    new_file_id = UUID4Field()


class BirthChange(StrictSerializer):
    field = serializers.ChoiceField(choices=('fecha_efectiva', 'hora_efectiva', 'gestacion_id', 'crias',
                                            'anular_crias', 'evidence_replace'))
    value = serializers.JSONField(allow_null=True)

    def validate(self, values):
        validators = {
            'fecha_efectiva': StrictDate(), 'hora_efectiva': TimeWithZoneField(max_length=32, allow_null=True),
            'gestacion_id': UUID4Field(allow_null=True),
            'crias': ChildChange(many=True, allow_empty=False, max_length=1000),
            'anular_crias': ChildIdentity(many=True, allow_empty=False, max_length=1000),
            'evidence_replace': ReplacementFiles(),
        }
        values['value'] = validators[values['field']].run_validation(values['value'])
        return values


def validate_fields(changes):
    if len({change['field'] for change in changes}) != len(changes):
        raise ValidationError('Indica cada campo una sola vez.')
    identities = [child['animal_id'] for change in changes if change['field'] in ('crias', 'anular_crias')
                  for child in change['value']]
    if len(set(identities)) != len(identities):
        raise ValidationError('Indica cada cría una sola vez.')


def _amend(actor, record, changes, trail):
    before = {key: getattr(record, key) for key in changes}
    if before == changes:
        return
    for key, val in changes.items():
        setattr(record, key, val)
    key = (type(record), record.pk)
    if key in trail:
        _, initial, latest = trail[key]
        if initial is not None:
            for field, value in before.items():
                initial.setdefault(field, value)
        latest.update(changes)
        trail[key] = (record, initial, latest)
    else:
        record.version += 1
        trail[key] = (record, before, changes.copy())
    record.updated_by = actor
    record.save(update_fields=[*changes, 'version', 'updated_by', 'updated_at'])


def _birth_stay(animal, ranch, *, required=True):
    stay = animal.estancias.select_for_update().filter(ranch=ranch, entry_reason__in=('BIRTH', 'NACIMIENTO')).first()
    if required and (stay is None or stay.status == 'ANNULLED'):
        raise StateConflict()
    return stay


def _has_later_history(animal, stay):
    from apps.finances.models import FinancialEntry, FinancialCostAllocation
    return (animal.estancias.exclude(pk=stay.pk).exists() or stay.status != 'OPEN'
            or animal.facts.exists() or animal.treatments.exists() or animal.assessments.exists()
            or animal.gestaciones.exists() or animal.partos.exists() or animal.descendant_links.exists()
            or animal.mediciones.exclude(created_by_rule='create_birth_atomic').exists()
            or animal.identificadores.exists() or animal.identity_aliases.exists()
            or animal.transferproposalmember_set.exists() or animal.evidence_links.exists()
            or FinancialEntry.objects.filter(animal_id=animal.pk).exists()
            or FinancialCostAllocation.objects.filter(animal_id=animal.pk).exists()
            or hasattr(animal, 'identity_alias'))


def _correct_date(actor, ranch, birth, animals, day, trail, changing_fathers, annulled):
    validate_mother(ranch, birth.mother, day)
    if not EstanciaAnimal.objects.filter(animal=birth.mother, ranch=ranch, entry_date__lte=day).exclude(
            status='ANNULLED').filter(Q(exit_date__isnull=True) | Q(exit_date__gte=day)).exists():
        raise ValidationError({'fecha_efectiva': 'La madre no tenía estancia en ese rancho en la fecha indicada.'})
    if Parto.objects.filter(mother_id=birth.mother_id, ranch=ranch, effective_date=day,
                            status='CONFIRMED').exclude(pk=birth.pk).exists():
        raise StateConflict()
    for animal in animals.values():
        if animal.registry_status == 'ANNULLED' or animal.pk in annulled:
            continue
        stay = _birth_stay(animal, ranch)
        parents = animal.parentages.filter(active=True)
        if animal.pk in changing_fathers:
            parents = parents.exclude(role='FATHER')
        if (animal.birth_date != birth.effective_date or stay.entry_date != birth.effective_date
                or animal.estancias.exclude(ranch=ranch).exclude(status='ANNULLED').exists()
                or (stay.exit_date and stay.exit_date < day)
                or animal.estancias.exclude(pk=stay.pk).filter(entry_date__lt=day).exists()
                or animal.facts.filter(effective_date__lt=day).exists()
                or animal.treatments.filter(effective_date__lt=day).exists()
                or animal.assessments.filter(effective_date__lt=day).exists()
                or animal.mediciones.exclude(created_by_rule='create_birth_atomic').filter(effective_date__lt=day).exists()
                or parents.filter(parent__birth_date__gt=day).exists()
                or animal.descendant_links.filter(active=True, animal__birth_date__lt=day).exists()
                or animal.partos.filter(effective_date__lt=day).exists()):
            raise StateConflict()
        _amend(actor, animal, {'birth_date': day}, trail)
        _amend(actor, stay, {'entry_date': day}, trail)
        for weight in animal.mediciones.select_for_update().filter(type='WEIGHT', stay=stay,
                effective_date=birth.effective_date, created_by_rule='create_birth_atomic'):
            _amend(actor, weight, {'effective_date': day}, trail)


def _correct_child(actor, ranch, birth, child, animal, values, day, trail, reviewed, pregnancy, suggested_father):
    from apps.animals.models import Medicion
    stay = _birth_stay(animal, ranch)
    if animal.registry_status == 'ANNULLED' or stay.status != 'OPEN' or animal.estancias.exclude(pk=stay.pk).exists():
        raise StateConflict()
    trail_size = len(trail)
    changes = {}
    check_catalogs(values)
    for external, attribute in CATALOG_ATTRIBUTES.items():
        if external in values:
            changes[f'{attribute}_code'] = values[external]
            changes[f'{attribute}_catalog_version'] = CATALOG_VERSION
    if 'sexo' in values:
        sex = 'UNKNOWN' if values['sexo'] == 'UNDETERMINED' else values['sexo']
        if sex != animal.sex and (animal.descendant_links.exists() or animal.partos.exists() or animal.gestaciones.exists()):
            raise StateConflict()
        changes['sex'] = sex
    if 'condicion_nacimiento' in values and values['condicion_nacimiento'] != child.birth_condition:
        if _has_later_history(animal, stay):
            raise StateConflict()
        _amend(actor, child, {'birth_condition': values['condicion_nacimiento']}, trail)
    weight = animal.mediciones.select_for_update().filter(type='WEIGHT', stay=stay,
        created_by_rule='create_birth_atomic', effective_date=day).first()
    if 'peso_nacimiento_kg' in values:
        if child.birth_condition != 'LIVE':
            raise ValidationError({'peso_nacimiento_kg': 'El peso al nacer requiere una cría viva.'})
        if weight is None:
            weight = Medicion.objects.create(**{**metadata(actor), 'created_by_rule': 'create_birth_atomic'},
                animal=animal, stay=stay, type='WEIGHT', unit='kg', responsible=birth.responsible,
                value=values['peso_nacimiento_kg'], effective_date=day)
            trail[type(weight), weight.pk] = (weight, None, {'value': weight.value, 'effective_date': weight.effective_date})
        else:
            _amend(actor, weight, {'value': values['peso_nacimiento_kg']}, trail)
    if 'condicion_nacimiento' in values and child.birth_condition == 'LIVE' and weight is None and not animal.faltantes.filter(
            field='birth_weight', status='PENDING').exists():
        raise ValidationError({'peso_nacimiento_kg': 'Indica el peso de la cría viva.'})
    if 'padre' in values:
        previous = animal.parentages.filter(role='FATHER', active=True).first()
        from_episode = suggested_father and values['padre'].get('animal_id') == suggested_father['animal_id']
        parent, _ = store_parentage(actor, ranch, animal, 'FATHER', values['padre'], reviewed_request=reviewed,
                                    source_pregnancy=pregnancy if from_episode else None)
        if previous:
            previous.refresh_from_db()
            trail[type(previous), previous.pk] = (previous, {'active': True}, {'active': False, 'retired_at': previous.retired_at})
        trail[type(parent), parent.pk] = (parent, None, {'parent_id': parent.parent_id, 'certainty': parent.certainty,
                                                       'previous_id': previous.pk if previous else None})
    resolved = set()
    resolved.update(field for field in CATALOG_ATTRIBUTES if field in values
                    and values[field] not in UNKNOWN_CATALOG_CODES[field])
    if 'peso_nacimiento_kg' in values or child.birth_condition == 'STILLBORN':
        resolved.add('birth_weight')
    if values.get('sexo') in ('MALE', 'FEMALE'):
        resolved.add('sexo')
    if 'padre' in values and values['padre']['tipo'] in ('INTERNAL', 'EXTERNAL'):
        resolved.add('padre')
    for missing in animal.faltantes.select_for_update().filter(status='PENDING', field__in=resolved):
        _amend(actor, missing, {'status': 'RESOLVED', 'resolved_at': timezone.now(),
            'resolution_reason': 'Dato verificado mediante corrección del parto.'}, trail)
    if animal.registry_status in ('PROVISIONAL', 'COMPLETE', 'EVIDENCE_PENDING'):
        pending = animal.faltantes.filter(status='PENDING').exclude(field='evidence_ids').exists()
        complete = (not pending and changes.get('sex', animal.sex) in ('FEMALE', 'MALE')
                    and all(changes.get(f'{attr}_code', getattr(animal, f'{attr}_code')) not in UNKNOWN_CATALOG_CODES[field]
                            for field, attr in CATALOG_ATTRIBUTES.items())
                    and (weight is not None or child.birth_condition == 'STILLBORN'))
        if complete:
            from .births import offspring_without_birth_evidence
            needs_photo = offspring_without_birth_evidence([birth.pk]).filter(animal=animal).exists()
            changes['registry_status'] = 'EVIDENCE_PENDING' if needs_photo else 'COMPLETE'
        else:
            changes['registry_status'] = 'PROVISIONAL'
    _amend(actor, animal, changes, trail)
    if len(trail) != trail_size and (type(animal), animal.pk) not in trail:
        previous_version = animal.version
        animal.version += 1
        animal.updated_by = actor
        animal.save(update_fields=['version', 'updated_by', 'updated_at'])
        trail[type(animal), animal.pk] = (animal, {'version': previous_version}, {'version': animal.version})


def date_review_versions(birth, changes, *, animals=None):
    fields = {change['field']: change['value'] for change in changes}
    if fields.get('fecha_efectiva', birth.effective_date) == birth.effective_date:
        return None
    if animals is None:
        animals = Animal.objects.select_for_update().filter(pk__in=birth.crias.values('animal_id')).order_by('pk')
    annulled = {item['animal_id'] for item in fields.get('anular_crias', ())}
    versions = {}
    for animal in animals:
        if animal.registry_status == 'ANNULLED' or animal.pk in annulled:
            continue
        stay = _birth_stay(animal, birth.ranch, required=False)
        if stay is None:
            versions[str(animal.pk)] = {'animal': animal.version, 'stay': None, 'weights': {}}
            continue
        weights = animal.mediciones.select_for_update().filter(
            type='WEIGHT', stay=stay, effective_date=birth.effective_date, created_by_rule='create_birth_atomic',
        ).order_by('pk')
        versions[str(animal.pk)] = {
            'animal': animal.version,
            'stay': {str(stay.pk): stay.version},
            'weights': {str(weight.pk): weight.version for weight in weights},
        }
    return versions


def apply_changes(actor, ranch, birth, changes, *, reviewed=None):
    """Requires locked ranch and birth. Returns exact before/after values for the command's audit."""
    fields = {change['field']: change['value'] for change in changes}
    _advisory_lock('parentage-graph', 'global')
    children = {row.animal_id: row for row in birth.crias.select_for_update().order_by('pk')}
    animals = {a.pk: a for a in Animal.objects.select_for_update().filter(pk__in=children).order_by('pk')}
    day = fields.get('fecha_efectiva', birth.effective_date)
    trail = {}
    for item in (*fields.get('crias', ()), *fields.get('anular_crias', ())):
        animal = animals.get(item['animal_id'])
        if animal is None:
            raise ValidationError({'crias': 'La ficha indicada no forma parte de este parto.'})
        if animal.version != item['base_version']:
            raise VersionConflict()
    if reviewed is not None and day != birth.effective_date:
        if reviewed.reviewed_date_versions != date_review_versions(birth, changes, animals=animals.values()):
            raise VersionConflict()
    pregnancy_id = fields.get('gestacion_id', birth.pregnancy_id)
    pregnancy = birth.pregnancy if pregnancy_id else None
    if pregnancy_id and ('gestacion_id' in fields or day != birth.effective_date):
        pregnancy = Gestacion.objects.select_for_update(of=('self',)).filter(pk=pregnancy_id, ranch=ranch,
            mother=birth.mother).select_related('diagnosis_event', 'breeding_event').first()
        if (not events_match(pregnancy, day) or (pregnancy_id != birth.pregnancy_id and pregnancy.status != 'CONFIRMED')
                or Parto.objects.filter(pregnancy=pregnancy, status='CONFIRMED').exclude(pk=birth.pk).exists()):
            raise ValidationError({'gestacion_id': 'Gestación incompatible con este parto o con su fecha.'})
    if 'evidence_replace' in fields:
        if reviewed is None:
            raise StateConflict()
        from apps.storage.services import validate_birth_evidence_replacement
        validate_birth_evidence_replacement(ranch, birth, **fields['evidence_replace'])
    new_time = birth.effective_time
    if 'hora_efectiva' in fields:
        new_time = effective_time(day, fields['hora_efectiva'])
    elif day != birth.effective_date and new_time:
        local = new_time.astimezone(ZoneInfo(ranch.timezone))
        new_time = local.replace(year=day.year, month=day.month, day=day.day)
    if new_time is not None and new_time.astimezone(ZoneInfo(ranch.timezone)).date() != day:
        raise ValidationError({'hora_efectiva': 'La hora debe corresponder al día efectivo del rancho.'})
    annulled = {item['animal_id'] for item in fields.get('anular_crias', ())}
    if annulled and all(a.registry_status == 'ANNULLED' or a.pk in annulled for a in animals.values()):
        raise ValidationError({'anular_crias': 'Para anular la última cría se requiere revisar el parto completo.'})
    if day != birth.effective_date:
        changing_fathers = {item['animal_id'] for item in fields.get('crias', ()) if 'padre' in item}
        _correct_date(actor, ranch, birth, animals, day, trail, changing_fathers, annulled)
    suggested_father = None
    if pregnancy and any('padre' in item for item in fields.get('crias', ())):
        suggested_father = episode_suggestions([pregnancy], ranch.pk)[pregnancy.pk]
    for item in fields.get('crias', ()):
        animal_id = item['animal_id']
        _correct_child(actor, ranch, birth, children[animal_id], animals[animal_id], item, day, trail, reviewed,
                       pregnancy, suggested_father)
    for item in fields.get('anular_crias', ()):
        animal = animals[item['animal_id']]
        stay = _birth_stay(animal, ranch)
        if animal.registry_status == 'ANNULLED' or _has_later_history(animal, stay):
            raise StateConflict()
        _amend(actor, animal, {'registry_status': 'ANNULLED'}, trail)
        _amend(actor, stay, {'status': 'ANNULLED'}, trail)
        for folio in stay.folios.select_for_update().exclude(status='ANNULLED'):
            _amend(actor, folio, {'status': 'ANNULLED'}, trail)
    before = {'effective_date': birth.effective_date, 'effective_time': birth.effective_time,
              'pregnancy_id': birth.pregnancy_id}
    after = {'effective_date': day, 'effective_time': new_time, 'pregnancy_id': pregnancy_id}
    if trail or before != after or 'evidence_replace' in fields:
        for key, value in after.items():
            setattr(birth, key, value)
        birth.version += 1
        birth.updated_by = actor
        birth.save(update_fields=['effective_date', 'effective_time', 'pregnancy', 'updated_by', 'version', 'updated_at'])
        trail[type(birth), birth.pk] = (birth, before, after)
    return list(trail.values())
