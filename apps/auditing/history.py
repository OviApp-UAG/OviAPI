"""Business-history projections shared by live queries and affiliation snapshots."""
import re
import unicodedata

from django.apps import apps
from django.db.models import Q

from apps.accounts.access_policy import PermissionCode
from .services import es_campo_sensible


RESOURCE_PERMISSIONS = {
    'ANIMAL': (PermissionCode.ANIMAL_READ, 'IDENTIFICATION'),
    'ANIMALFACT': (PermissionCode.ANIMAL_READ, 'INVENTORY'),
    'FOLIOESTANCIA': (PermissionCode.ANIMAL_READ, 'IDENTIFICATION'),
    'MEDICION': (PermissionCode.MEASUREMENT_READ, 'INVENTORY'),
    'PARTO': (PermissionCode.BIRTH_READ, 'BIRTHS'),
    'CRIAPARTO': (PermissionCode.BIRTH_READ, 'BIRTHS'),
    'GESTACION': (PermissionCode.REPRODUCTION_READ, 'REPRODUCTION'),
    'REPRODUCTIVEASSESSMENT': (PermissionCode.REPRODUCTION_READ, 'REPRODUCTION'),
    'PARENTAGE': (PermissionCode.ANIMAL_READ, 'FILIATION'),
    'HEALTHAPPLICATION': (PermissionCode.HEALTH_READ, 'HEALTH'),
    'WITHDRAWALALERT': (PermissionCode.HEALTH_READ, 'HEALTH'),
    'FINANCIALENTRY': (PermissionCode.FINANCE_READ, 'FINANCE'),
    'FINANCIALPAYMENT': (PermissionCode.FINANCE_READ, 'FINANCE'),
    'FORMULAVERSION': (PermissionCode.NUTRITION_READ, 'NUTRITION'),
}
SECTION_PERMISSIONS = {
    'IDENTIFICATION': PermissionCode.ANIMAL_READ,
    'INVENTORY': PermissionCode.ANIMAL_READ,
    'FILIATION': PermissionCode.ANIMAL_READ,
    'BIRTHS': PermissionCode.BIRTH_READ,
    'HEALTH': PermissionCode.HEALTH_READ,
    'REPRODUCTION': PermissionCode.REPRODUCTION_READ,
    'FINANCE': PermissionCode.FINANCE_READ,
    'NUTRITION': PermissionCode.NUTRITION_READ,
}
FIELD_SECTIONS = {
    'HEALTH': 'HEALTH', 'TREATMENT': 'HEALTH', 'WITHDRAWAL': 'HEALTH', 'SANIDAD': 'HEALTH',
    'CLINICAL': 'HEALTH', 'FINANCE': 'FINANCE', 'FINANCIAL': 'FINANCE', 'PAYMENT': 'FINANCE',
    'IMPORTE': 'FINANCE', 'CONTRAPARTE': 'FINANCE', 'SALDO': 'FINANCE',
    'NUTRITION': 'NUTRITION', 'FORMULA': 'NUTRITION', 'PREGNANCY': 'REPRODUCTION',
    'GESTATION': 'REPRODUCTION', 'REPRODUCTIVE': 'REPRODUCTION',
    'PARENTAGE': 'FILIATION', 'FILIATION': 'FILIATION', 'BIRTH': 'BIRTHS',
}


def field_section(resource_type, field):
    key = re.sub('[^A-Z0-9]', '', unicodedata.normalize('NFKD', field).encode('ascii', 'ignore').decode().upper())
    for token, section in FIELD_SECTIONS.items():
        if token in key:
            return section
    return RESOURCE_PERMISSIONS.get(resource_type.upper(), (None, None))[1]


def safe_value(value, sections, resource_type):
    if isinstance(value, dict):
        if value.get('redacted') == 'SENSITIVE':
            return {'redacted': 'SENSITIVE'}
        return {key: safe_value(item, sections, resource_type) for key, item in value.items()
                if not es_campo_sensible(key) and field_section(resource_type, key) in sections}
    if isinstance(value, list):
        return [safe_value(item, sections, resource_type) for item in value]
    return value


def project_event(event, sections):
    changes = []
    for change in event.changes:
        field = change.get('field', '')
        if es_campo_sensible(field) or field_section(event.resource_type, field) not in sections:
            continue
        if change.get('redacted') == 'SENSITIVE':
            continue
        changes.append({key: safe_value(value, sections, event.resource_type) if key in ('before', 'after') else value
                        for key, value in change.items()})
    return {'id': str(event.pk), 'resource_type': event.resource_type, 'resource_id': str(event.resource_id),
            'action': event.action, 'actor_type': event.actor_type,
            'actor_id': str(event.actor.public_id) if event.actor_id else None,
            'fecha_efectiva': event.effective_time.isoformat() if event.effective_time else (event.effective_date.isoformat() if event.effective_date else None),
            'fecha_registro': event.recorded_at.isoformat(), 'motivo': event.reason, 'changes': changes}


def freeze_business_history(ranch_id, cut, sections):
    """Materialize only what existed by the exit, never a later backdated update."""
    Audit = apps.get_model('core', 'Auditoria')
    rows = Audit.objects.filter(scope=f'ranch:{ranch_id}', recorded_at__lte=cut)
    rows = rows.filter(Q(effective_time__isnull=True) | Q(effective_time__lte=cut))
    rows = rows.filter(Q(effective_date__isnull=True) | Q(effective_date__lte=cut.date()))
    return [project_event(row, sections) for row in rows.select_related('actor').order_by('recorded_at', 'id')
            if RESOURCE_PERMISSIONS.get(row.resource_type.upper(), (None, None))[1] in sections]


def animal_resources(ranch_id, animal_id):
    """Include facts stored under their own identity in the animal's history."""
    identities = {animal_id}
    try:
        apps.get_model('core', 'AnimalIdentityAlias')
    except LookupError:
        pass  # Standalone API-056 remains independent of the API-027 migration.
    else:
        from apps.animals.identities import family_ids
        identities = family_ids(animal_id, ranch_id)
    result = Q(resource_id__in=identities, resource_type__iexact='ANIMAL')
    for name in ('Medicion', 'AnimalFact', 'HealthApplication', 'ReproductiveAssessment', 'Parentage', 'FolioEstancia', 'CriaParto'):
        try:
            model = apps.get_model('core', name)
        except LookupError:
            continue
        names = {field.name for field in model._meta.fields}
        if 'animal' not in names:
            continue
        rows = model.objects.filter(animal_id__in=identities)
        if 'ranch' in names:
            rows = rows.filter(ranch_id=ranch_id)
        result |= Q(resource_type__iexact=name, resource_id__in=rows.values('pk'))
    return result
