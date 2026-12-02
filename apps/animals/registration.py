from apps.associations.services import q_viva
from datetime import datetime, time
from zoneinfo import ZoneInfo
from django.utils import timezone
from django.db.models import Q
from rest_framework.exceptions import ValidationError
from apps.accounts.services import _advisory_lock
from apps.core.domain import metadata, require_responsible, ranch_today, evidence_for
from apps.core.exceptions import AnimalFolioConflict, StateConflict
from apps.associations.models import Afiliacion
from apps.ranches.models import Vinculo
from .models import Animal, EstanciaAnimal, FolioEstancia, Medicion, Faltante, normalize_folio
from .parentage import store_parentage
from .estado_animal import compute_age, AnimalStateValidationError
from .domain_models import AnimalCatalogValue
from .completion import UNKNOWN_CATALOG_CODES, registry_status


CATALOG_VERSION = '1.0'


def check_catalogs(values, *, known_only=False):
    for field, kind in [('raza_codigo', 'BREED'), ('color_codigo', 'COLOR')]:
        if field not in values:
            continue
        if known_only and values[field] in UNKNOWN_CATALOG_CODES[field]:
            raise ValidationError({field: 'Indica el dato identificado para completar o editar la ficha.'})
        if not AnimalCatalogValue.objects.filter(
            kind=kind, code=values[field], version=CATALOG_VERSION, active=True,
        ).exists():
            raise ValidationError({field: 'El código no pertenece al catálogo central vigente.'})


def register_purchase(actor, ranch, values, *, authority=None, resolve_responsible=require_responsible):
    _advisory_lock('parentage-graph', 'global')
    # Los códigos reservados expresan desconocimiento explícito, con motivo y responsable.
    missing = {field for field, code in [('raza_codigo', 'NO_IDENTIFICADA'), ('color_codigo', 'NO_IDENTIFICADO')]
               if values[field] == code}
    check_catalogs({field: value for field, value in values.items() if field not in missing}, known_only=True)
    if values['fecha_ingreso'] > ranch_today(ranch):
        raise ValidationError({'fecha_ingreso': 'La fecha no puede ser futura.'})
    owner = require_responsible(ranch.pk, values['propietario_id'])
    now = timezone.now()
    if not Vinculo.objects.filter(user=owner, ranch=ranch, profile='OWNER', status='ACTIVE', valid_from__lte=now).filter(
        Q(valid_until__isnull=True) | Q(valid_until__gt=now),
    ).exists():
        raise ValidationError({'propietario_id': 'El custodio debe ser dueño del rancho.'})
    folio = normalize_folio(values['folio'])
    if FolioEstancia.objects.filter(ranch=ranch, folio_normalizado=folio).exists():
        raise AnimalFolioConflict()
    estimated = None
    if 'fecha_estimacion' in values:
        estimated = {key: values[key] for key in ('edad_anios', 'edad_meses', 'fecha_estimacion')}
    try:
        compute_age(values['fecha_ingreso'], values.get('fecha_nacimiento'), estimated)
    except AnimalStateValidationError:
        raise ValidationError({'fecha_nacimiento': 'Las fechas de edad deben ser compatibles con el ingreso.'}) from None
    files = evidence_for(ranch.pk, values.get('evidence_ids', []), ['PURCHASE', 'ANIMAL'])
    if values['sexo'] == 'UNDETERMINED':
        missing.add('sexo')
    if values.get('peso_actual_kg') is None:
        missing.add('peso_actual_kg')
    if not files:
        missing.add('evidence_ids')
    if values.get('fecha_nacimiento') is None and estimated is None:
        missing.add('edad')
    declared = {item['field']: item for item in values.get('faltantes', [])}
    if not missing <= declared.keys():
        raise ValidationError({'faltantes': 'Explica explícitamente los datos desconocidos: ' + ', '.join(sorted(missing - declared.keys()))})
    if declared.keys() - missing:
        # Un faltante declarado para un dato aportado dejaría la ficha incoherente.
        raise ValidationError({'faltantes': 'Estos datos sí se aportaron; no los declares faltantes: ' + ', '.join(sorted(declared.keys() - missing))})
    if values['motivo_ingreso'] == 'REGULARIZATION' and Afiliacion.objects.filter(ranch=ranch).filter(q_viva(timezone.now())).exists():
        raise StateConflict()
    animal = Animal.objects.create(**metadata(actor), sex='UNKNOWN' if values['sexo'] == 'UNDETERMINED' else values['sexo'],
        breed_code=values['raza_codigo'], color_code=values['color_codigo'], registered_at=timezone.now(),
        registry_status=registry_status(missing), birth_date=values.get('fecha_nacimiento'),
        estimated_age_years=values.get('edad_anios'), estimated_age_months=values.get('edad_meses'), estimation_date=values.get('fecha_estimacion'))
    animal.evidence.set(files)
    stay = EstanciaAnimal.objects.create(**metadata(actor), animal=animal, ranch=ranch, custodian=owner,
        entry_date=values['fecha_ingreso'], entry_reason=values['motivo_ingreso'], entry_lactation=values.get('situacion_lactancia'))
    FolioEstancia.objects.create(**metadata(actor), estancia=stay, ranch=ranch, folio=values['folio'], folio_normalizado=folio,
        valid_from=datetime.combine(stay.entry_date, time.min, ZoneInfo(ranch.timezone)))
    for name, role in [('madre', 'MOTHER'), ('padre', 'FATHER')]:
        if name in values:
            store_parentage(actor, ranch, animal, role, values[name], initial=True, authority=authority)
    for field in missing:
        item = declared[field]
        Faltante.objects.create(**metadata(actor), animal=animal, field=field, motivo=item['motivo'],
            responsable=resolve_responsible(ranch.pk, item['responsable_id']))
    if values.get('peso_actual_kg') is not None:
        if values['fecha_peso'] > ranch_today(ranch) or values['fecha_peso'] < stay.entry_date:
            raise ValidationError({'fecha_peso': 'La fecha del peso no corresponde a la estancia.'})
        Medicion.objects.create(**metadata(actor), animal=animal, stay=stay, type='WEIGHT', value=values['peso_actual_kg'],
            unit='kg', effective_date=values['fecha_peso'], responsible=actor)
    from .completion import ficha_detail
    return animal, ficha_detail(authority or actor, ranch.pk, stay)
