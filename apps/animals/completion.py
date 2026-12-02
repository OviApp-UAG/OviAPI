"""API-016: ficha completa, faltantes explícitos y evidencia pendiente (RF-05, RF-15, RF-20; A-12, A-28).

La ficha de nacimiento o compra es completa solo con sus datos mínimos y su fotografía
(REGLAS 5.1). Lo que no pudo obtenerse se declara como faltante con motivo y responsable;
nunca se rellena con un valor inventado. Si lo único que falta es la foto, la ficha queda
Pendiente de evidencia (MODELO_DE_DATOS, «Calidad y faltantes simultáneos»).

`POST A/completions/` completa solo datos que de verdad faltan, sobre la misma identidad.
La foto no se adjunta aquí: llega por `POST files/` (API-020, ADR-006), que la vincula a la
misma ficha y resuelve su faltante sin otra alta.
"""

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import instant
from apps.accounts.services import _advisory_lock
from apps.core.domain import actor_stay, json_data, metadata, ranch_today, write_operation
from apps.core.exceptions import StateConflict, VersionConflict

from .models import Medicion
from .projections import animal_data, permitted_detail

EVIDENCE_FIELD = 'evidence_ids'
BIRTH_REASONS = {'NACIMIENTO', 'BIRTH'}
UNKNOWN_CATALOG_CODES = {
    'raza_codigo': {'', 'UNKNOWN', 'NO_IDENTIFICADA'},
    'color_codigo': {'', 'UNKNOWN', 'NO_IDENTIFICADO'},
}
CATALOG_ATTRIBUTES = {'raza_codigo': 'breed', 'color_codigo': 'color'}
PARENT_ROLES = {'madre': 'MOTHER', 'padre': 'FATHER'}
DATA_FIELDS = {'sexo', 'peso_actual_kg', 'edad', *CATALOG_ATTRIBUTES}


def registry_status(missing):
    """Resumen único: PROVISIONAL si faltan datos, EVIDENCE_PENDING si solo falta la foto."""
    if not missing:
        return 'COMPLETE'
    if set(missing) == {EVIDENCE_FIELD}:
        return 'EVIDENCE_PENDING'
    return 'PROVISIONAL'


def current_missing(stay):
    """Faltantes vigentes: los declarados pendientes más los que se deducen de los datos."""
    animal = stay.animal
    missing = set(animal.faltantes.filter(status='PENDING').values_list('field', flat=True))
    if animal.sex == 'UNKNOWN':
        missing.add('sexo')
    if not animal.evidence.exists():
        missing.add(EVIDENCE_FIELD)
    missing.update(field for field, attr in CATALOG_ATTRIBUTES.items()
                   if getattr(animal, f'{attr}_code') in UNKNOWN_CATALOG_CODES[field])
    if stay.entry_reason not in BIRTH_REASONS:
        if not Medicion.objects.filter(stay=stay, type='WEIGHT').exists():
            missing.add('peso_actual_kg')
        if animal.birth_date is None and animal.estimation_date is None:
            missing.add('edad')
    return missing


def ficha_detail(actor, ranch_id, stay):
    """Detalle permitido de la ficha con sus faltantes y la alerta de evidencia visibles."""
    animal = stay.animal
    result = permitted_detail(actor, ranch_id, animal_data(stay, ranch_today(stay.ranch)))
    result['observaciones'] = animal.observations
    declared = {row.field: row for row in animal.faltantes.filter(status='PENDING').select_related('responsable')}
    missing = current_missing(stay)
    result['fecha_ingreso'] = stay.entry_date.isoformat()
    result['faltantes'] = [_missing_detail(field, declared.get(field)) for field in sorted(missing)]
    result['evidence_ids'] = sorted(str(pk) for pk in animal.evidence.values_list('pk', flat=True))
    result['evidencia_pendiente'] = EVIDENCE_FIELD in missing
    if animal.estimation_date is not None:
        result['edad_estimada'] = json_data({'edad_anios': animal.estimated_age_years, 'edad_meses': animal.estimated_age_months,
                                             'fecha_estimacion': animal.estimation_date})
    else:
        result['edad_estimada'] = None
    return result


def _missing_detail(field, row):
    public_field = 'peso_nacimiento_kg' if field == 'birth_weight' else field
    return {'campo': field, 'field': public_field, 'motivo': row.motivo if row else None,
            'faltante_id': str(row.pk) if row else None, 'responsable_id': str(row.responsable.public_id) if row else None,
            'status': 'PENDING', 'recorded_at': instant(row.recorded_at) if row else None,
            'resolved_at': None, 'resolution_reason': None}


def _transferred_out(stay):
    """Una estancia ya entregada por transferencia no se consulta ni se completa desde el origen."""
    from .movement_models import TransferProposalMember
    return TransferProposalMember.objects.filter(origin_stay=stay, destination_folio__isnull=False).exists()


def _check_birth_date_against_family(animal, birth_date):
    """Con fechas exactas, un progenitor no nace después que su cría (REGLAS 5.2)."""
    from .domain_models import Parentage
    parents = Parentage.objects.filter(animal=animal, active=True, parent__isnull=False, parent__birth_date__gte=birth_date)
    children = Parentage.objects.filter(parent=animal, active=True, animal__birth_date__lte=birth_date)
    if parents.exists() or children.exists():
        raise ValidationError({'edad': 'La fecha de nacimiento es incompatible con la filiación registrada.'})


def _apply_data(actor, ranch, stay, data, missing):
    from .registration import CATALOG_VERSION, check_catalogs

    animal = stay.animal
    today = ranch_today(ranch)
    for field in DATA_FIELDS & data.keys():
        if field not in missing:
            raise ValidationError({field: 'El dato no está pendiente en la ficha; usa la corrección correspondiente.'})
    if DATA_FIELDS & data.keys() and stay.status != 'OPEN':
        raise StateConflict()
    if 'sexo' in data:
        animal.sex = data['sexo']
    check_catalogs(data, known_only=True)
    for field, attr in CATALOG_ATTRIBUTES.items():
        if field in data:
            setattr(animal, f'{attr}_code', data[field])
            setattr(animal, f'{attr}_catalog_version', CATALOG_VERSION)
    if 'edad' in data:
        from .estado_animal import AnimalStateValidationError, compute_age
        age = data['edad']
        estimated = None if 'fecha_nacimiento' in age else age
        if age.get('fecha_nacimiento') and age['fecha_nacimiento'] > stay.entry_date:
            raise ValidationError({'edad': 'El nacimiento no puede ser posterior al ingreso.'})
        try:
            compute_age(today, age.get('fecha_nacimiento'), estimated)
        except AnimalStateValidationError:
            raise ValidationError({'edad': 'La edad no es compatible con la fecha de consulta.'}) from None
        if 'fecha_nacimiento' in age:
            _check_birth_date_against_family(animal, age['fecha_nacimiento'])
            animal.birth_date = age['fecha_nacimiento']
        else:
            # La edad aproximada conserva su fecha de estimación; no se convierte en un nacimiento exacto.
            animal.estimated_age_years, animal.estimated_age_months = age['edad_anios'], age['edad_meses']
            animal.estimation_date = age['fecha_estimacion']
    if 'peso_actual_kg' in data:
        if stay.entry_reason in BIRTH_REASONS:
            raise StateConflict()
        if data['fecha_peso'] > today or data['fecha_peso'] < stay.entry_date:
            raise ValidationError({'fecha_peso': 'La fecha del peso no corresponde a la estancia.'})
        Medicion.objects.create(**metadata(actor), animal=animal, stay=stay, type='WEIGHT', value=data['peso_actual_kg'],
                                unit='kg', effective_date=data['fecha_peso'], responsible=actor)


def _apply_parents(actor, ranch, animal, data):
    from apps.reproduction.models import CriaParto
    from .domain_models import Parentage
    from .parentage import store_parentage
    for name, parent in data.items():
        if name not in PARENT_ROLES:
            continue
        role = PARENT_ROLES[name]
        if Parentage.objects.filter(animal=animal, role=role, active=True).exclude(kind='UNKNOWN').exists():
            raise StateConflict()
        if name == 'madre' and CriaParto.objects.filter(animal=animal).exclude(birth__status='ANNULLED').exists():
            raise StateConflict()
        store_parentage(actor, ranch, animal, role, parent)


def complete_record(actor, ranch_id, animal_id, values, request_id):
    data = values['values']
    preview = actor_stay(actor, ranch_id, animal_id, PermissionCode.ANIMAL_READ)
    if _transferred_out(preview):
        raise NotFound()
    parents = bool(PARENT_ROLES.keys() & data.keys())
    permission = PermissionCode.ANIMAL_EDIT_DIRECT
    section = 'FILIATION' if parents else 'IDENTIFICATION'

    def create(ranch):
        from .domain_models import Parentage
        stay = actor_stay(actor, ranch_id, animal_id, permission, lock=True, section=section)
        animal = stay.animal
        if _transferred_out(stay):
            raise NotFound()
        if animal.registry_status in ('ANNULLED', 'UNDER_REVIEW'):
            raise StateConflict()
        if animal.version != values['base_version']:
            raise VersionConflict()
        from apps.associations.services import requiere_correccion_animal
        if stay.entry_reason in BIRTH_REASONS and requiere_correccion_animal(ranch.pk, animal):
            # El nacimiento protegido solo admite el trámite resoluble con evidencia.
            raise StateConflict()
        before = {
            'version': animal.version, 'estado_registro': animal.registry_status,
            **{field: getattr(animal, f'{attr}_code') for field, attr in CATALOG_ATTRIBUTES.items() if field in data},
            'parentage': list(Parentage.objects.filter(animal=animal, ranch=ranch, active=True).values(
                'role', 'kind', 'parent_id', 'external_parent_id', 'certainty', 'reason')),
        }
        missing = current_missing(stay)
        _apply_data(actor, ranch, stay, data, missing)
        _apply_parents(actor, ranch, animal, data)
        completed = set(data) - {'fecha_peso'}
        animal.faltantes.filter(field__in=completed, status='PENDING').exclude(
            field__in=[name for name, parent in data.items() if name in PARENT_ROLES and parent['tipo'] == 'UNKNOWN'],
        ).update(status='RESOLVED', resolved_at=timezone.now(), resolution_reason=values['motivo'])
        if DATA_FIELDS & data.keys():
            # Solo los datos de ficha cambian su calidad; la filiación desconocida es admisible.
            animal.registry_status = registry_status(current_missing(stay))
        animal.version += 1
        animal.updated_by = actor
        animal.save(update_fields=['sex', 'birth_date', 'estimated_age_years', 'estimated_age_months', 'estimation_date',
                                   'breed_code', 'color_code', 'breed_catalog_version', 'color_catalog_version',
                                   'registry_status', 'version', 'updated_by', 'updated_at'])
        result = ficha_detail(actor, ranch_id, stay)
        if parents:
            from .parentage import genealogy
            result['genealogy'] = genealogy(actor, ranch_id, animal_id)
        return animal, result, {
            'action': 'CORRECT',
            'before': before,
            'after': {'version': animal.version, 'estado_registro': animal.registry_status, 'values': json_data(data),
                      **{field: data[field] for field in CATALOG_ATTRIBUTES if field in data}},
        }

    # Se conserva el tipo de operación histórico para que los reintentos ya guardados se repitan igual.
    with transaction.atomic():
        if parents:
            # Mismo orden que el alta: grafo de filiación antes del rancho y el animal.
            _advisory_lock('parentage-graph', 'global')
        return write_operation(actor, ranch_id, permission, values, 'ANIMAL_PARENTAGE_COMPLETE', str(animal_id),
                               request_id, create, section=section)
