"""Business-history projections shared by live queries and affiliation snapshots."""
import re
import unicodedata
from collections import defaultdict
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from django.apps import apps
from django.db.models import Q

from apps.accounts.access_policy import PermissionCode, effective_vinculo_permissions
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
    'ESTANCIAANIMAL': (PermissionCode.ANIMAL_READ, 'INVENTORY'),
    'EVENTOREPRODUCTIVO': (PermissionCode.REPRODUCTION_READ, 'REPRODUCTION'),
    'PARENTAGE': (PermissionCode.ANIMAL_READ, 'FILIATION'),
    'HEALTHAPPLICATION': (PermissionCode.HEALTH_READ, 'HEALTH'),
    'WITHDRAWALALERT': (PermissionCode.HEALTH_READ, 'HEALTH'),
    'FINANCIALPERIOD': (PermissionCode.FINANCE_VIEW, 'FINANCE'),
    'FINANCIALENTRY': (PermissionCode.FINANCE_VIEW, 'FINANCE'),
    'FINANCIALPAYMENT': (PermissionCode.FINANCE_VIEW, 'FINANCE'),
    'INGREDIENTVERSION': (PermissionCode.NUTRITION_READ, 'NUTRITION'),
    'NUTRITIONPROFILEVERSION': (PermissionCode.NUTRITION_READ, 'NUTRITION'),
    'FORMULAEVALUATION': (PermissionCode.NUTRITION_READ, 'NUTRITION'),
    'FORMULAVERSION': (PermissionCode.NUTRITION_READ, 'NUTRITION'),
    'DIETASSIGNMENT': (PermissionCode.NUTRITION_READ, 'NUTRITION'),
}
SECTION_PERMISSIONS = {
    'IDENTIFICATION': PermissionCode.ANIMAL_READ,
    'INVENTORY': PermissionCode.ANIMAL_READ,
    'FILIATION': PermissionCode.ANIMAL_READ,
    'BIRTHS': PermissionCode.BIRTH_READ,
    'HEALTH': PermissionCode.HEALTH_READ,
    'REPRODUCTION': PermissionCode.REPRODUCTION_READ,
    'FINANCE': PermissionCode.FINANCE_VIEW,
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
ANIMAL_RELATIONS = {
    'Medicion': ('animal', 'stay__ranch'), 'AnimalFact': ('animal', 'stay__ranch'),
    'HealthApplication': ('animal', 'stay__ranch'), 'ReproductiveAssessment': ('animal', 'stay__ranch'),
    'WithdrawalAlert': ('animal', 'ranch'), 'Parentage': ('animal', 'ranch'),
    'EstanciaAnimal': ('animal', 'ranch'), 'FolioEstancia': ('estancia__animal', 'ranch'),
    'CriaParto': ('animal', 'birth__ranch'), 'Parto': ('mother', 'ranch'), 'Gestacion': ('mother', 'ranch'),
    'DietAssignment': ('stay__animal', 'stay__ranch'),
}


def field_section(resource_type, field, default=None):
    key = re.sub('[^A-Z0-9]', '', unicodedata.normalize('NFKD', field).encode('ascii', 'ignore').decode().upper())
    if any(word in key for word in ('EMAIL', 'TELEFONO', 'PHONE', 'PASSWORD', 'COORDINATES',
                                    'COORDENADAS', 'PRECISEADDRESS', 'DIRECCIONPRECISA', 'LATITUDE', 'LONGITUDE')):
        return 'PRIVATE'
    if resource_type.upper() == 'PARTO' and key in {'CRIAS', 'CLIENTREFS'}:
        return 'IDENTIFICATION'
    if key in {'COUNTERPARTY', 'PRECIO', 'MONTO', 'CONTRAPARTE', 'COSTO', 'PRICE'} or key.endswith('MXN'):
        return 'FINANCE'
    if key == 'AMOUNT' and default not in ('HEALTH', 'NUTRITION') and resource_type.upper() != 'HEALTHAPPLICATION':
        return 'FINANCE'
    if resource_type.upper() in ('ANIMAL', 'ANIMALFACT', 'ESTANCIAANIMAL'):
        if key in {'AMOUNT', 'COUNTERPARTY', 'PRECIO', 'MONTO', 'CONTRAPARTE', 'COSTO', 'PRICE'}:
            return 'FINANCE'
        if key in {'GESTACION', 'LACTANCIA', 'APTITUDREPRODUCTIVA'}:
            return 'REPRODUCTION'
    for token, section in FIELD_SECTIONS.items():
        if token in key:
            return section
    return RESOURCE_PERMISSIONS.get(resource_type.upper(), (None, default))[1]


def safe_value(value, sections, resource_type, default=None):
    if isinstance(value, dict):
        if value.get('redacted') == 'SENSITIVE':
            return {'redacted': 'SENSITIVE'}
        return {key: safe_value(item, sections, resource_type, default) for key, item in value.items()
                if not es_campo_sensible(key) and field_section(resource_type, key, default) in sections}
    if isinstance(value, list):
        return [safe_value(item, sections, resource_type, default) for item in value]
    return value


def project_changes(source, resource_type, sections):
    changes = []
    for change in source:
        field = change.get('field', '')
        if (change.get('redacted') == 'SENSITIVE' or es_campo_sensible(field)
                or field_section(resource_type, field) not in sections):
            continue
        changes.append({key: safe_value(value, sections, resource_type) if key in ('before', 'after') else value
                        for key, value in change.items()})
    return changes


def project_event(event, sections):
    changes = project_changes(event.changes, event.resource_type, sections)
    return {'id': str(event.pk), 'resource_type': event.resource_type, 'resource_id': str(event.resource_id),
            'action': event.action, 'actor_type': event.actor_type, 'scope': event.scope,
            'actor_id': str(event.actor.public_id) if event.actor_id else None,
            'resolution_id': str(event.resolution_id) if event.resolution_id else None,
            'before_version': event.before_version, 'after_version': event.after_version,
            'fecha_efectiva': event.effective_time.isoformat() if event.effective_time else (event.effective_date.isoformat() if event.effective_date else None),
            'fecha_registro': event.recorded_at.isoformat(), 'motivo': event.reason if changes == event.changes else '',
            'changes': changes}


def archive_permissions(actor, association_id, now):
    from apps.associations.policy import vinculos_vigentes
    link = vinculos_vigentes(actor, now).filter(
        scope_type='ASSOCIATION', association_id=association_id, association__status='ACTIVE').first()
    return effective_vinculo_permissions(link) if link else frozenset()


def project_archive(archive, grants):
    # Archive permission grants the basic institutional dossier. Optional domains
    # need both the historic sharing decision and a current individual grant.
    from apps.associations.services import SECCIONES_INSTITUCIONALES
    if PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE not in grants:
        from rest_framework.exceptions import NotFound
        raise NotFound()
    allowed = set(SECCIONES_INSTITUCIONALES)
    allowed.update(section for section in ('FINANCE', 'HEALTH') if SECTION_PERMISSIONS[section] in grants)
    sections = [section for section in archive.sections if section in allowed]
    permitted = set(sections)
    content = {key: archive.content[key] for key in ('schema_version', 'as_of', 'ranch_id', 'association_id')
               if key in archive.content}
    if 'sections' in archive.content:
        content['sections'] = {section: safe_value(data, permitted, '', section)
                               for section, data in archive.content['sections'].items() if section in permitted}
    history = []
    for event in archive.content.get('history', []):
        resource_type = event.get('resource_type', '').upper()
        permission, section = RESOURCE_PERMISSIONS.get(resource_type, (None, None))
        if section not in permitted or (resource_type == 'MEDICION' and permission not in grants):
            continue
        changes = project_changes(event['changes'], resource_type, permitted)
        history.append({**event, 'changes': changes, 'motivo': event.get('motivo', '') if changes == event['changes'] else ''})
    content['history'] = history
    return sections, content


def local_date_at_cut(ranch, cut):
    """Resolve the ranch's zone at that instant, with an inclusive safe fallback."""
    from apps.associations.services import valores_al_corte

    if ranch.version == 1 or ranch.updated_at <= cut:
        return cut.astimezone(ZoneInfo(ranch.timezone)).date()
    values = valores_al_corte(ranch, ('timezone',), cut)
    if values and values['timezone']:
        return cut.astimezone(ZoneInfo(values['timezone'])).date()
    # For date-only events, include only days already begun in every valid zone.
    return (cut.astimezone(timezone.utc) - timedelta(hours=12)).date()


def freeze_business_history(ranch_id, cut, sections, *, since=None, resource_types=None, optional_until=None,
                            ranch=None):
    """Materialize only what existed by the exit, never a later backdated update."""
    Audit = apps.get_model('core', 'Auditoria')
    if ranch is None:
        ranch = apps.get_model('core', 'Ranch').objects.get(pk=ranch_id)
    local_cut = local_date_at_cut(ranch, cut)
    local_optional_until = local_date_at_cut(ranch, optional_until) if optional_until else None
    rows = Audit.objects.filter(scope=f'ranch:{ranch_id}', recorded_at__lte=cut)
    if since is not None:
        rows = rows.filter(recorded_at__gte=since)
    if resource_types is not None:
        from django.db.models.functions import Upper
        rows = rows.alias(audit_type=Upper('resource_type')).filter(audit_type__in=resource_types)
    rows = rows.filter(Q(effective_time__lte=cut) | (Q(effective_time__isnull=True)
        & (Q(effective_date__isnull=True) | Q(effective_date__lte=local_cut))))
    base = set(sections) - {'FINANCE', 'HEALTH'}
    history = []
    for row in rows.select_related('actor').order_by('recorded_at', 'id'):
        allowed = sections
        if optional_until and (row.recorded_at > optional_until
                or (row.effective_time and row.effective_time > optional_until)
                or (not row.effective_time and row.effective_date and row.effective_date > local_optional_until)):
            allowed = base
        if RESOURCE_PERMISSIONS.get(row.resource_type.upper(), (None, None))[1] in allowed:
            history.append(project_event(row, allowed))
    return history


def frozen_animal_index(ranch_id, history, cut):
    from apps.associations.services import valores_al_corte

    ids_by_kind = defaultdict(set)
    for row in history:
        ids_by_kind[row['resource_type'].upper()].add(row['resource_id'])
    index = {}
    for model_name, (animal_path, ranch_path) in ANIMAL_RELATIONS.items():
        kind = model_name.upper()
        if kind in ids_by_kind:
            rows = apps.get_model('core', model_name).objects.filter(
                pk__in=ids_by_kind[kind], created_at__lte=cut, **{f'{ranch_path}_id': ranch_id},
            )
            direct, separator, related = animal_path.partition('__')
            late = Q(updated_at__gt=cut)
            if separator:
                late |= Q(**{f'{direct}__updated_at__gt': cut})
            stable = rows.exclude(late).values_list('pk', f'{animal_path}_id')
            index[kind] = {str(pk): str(animal) for pk, animal in stable if animal is not None}
            for resource in rows.filter(late):
                ids = valores_al_corte(resource, (f'{direct}_id',), cut)
                if not ids or not ids[f'{direct}_id']:
                    continue
                animal = ids[f'{direct}_id']
                if separator:
                    stay = apps.get_model('core', 'EstanciaAnimal').objects.filter(
                        pk=animal, ranch_id=ranch_id, created_at__lte=cut).first()
                    ids = valores_al_corte(stay, (f'{related}_id',), cut) if stay is not None else None
                    animal = ids[f'{related}_id'] if ids else None
                if animal is not None:
                    index[kind][str(resource.pk)] = str(animal)
    return index


def archived_animal_resources(archive, content, animal_id):
    animal = str(animal_id)
    resources = {('ANIMAL', animal)}
    for kind, relations in archive.content.get('animal_index', {}).items():
        resources.update((kind, pk) for pk, related in relations.items() if related == animal)
    sections = content.get('sections', {})
    for section, kind, field in (('BIRTHS', 'PARTO', 'madre_id'), ('FILIATION', 'PARENTAGE', 'animal_id')):
        for record in sections.get(section, {}).get('records', []):
            if record.get(field) == animal:
                resources.add((kind, record['id']))
    # Older archives can establish a relationship from a creation event even
    # if later changes to that resource only record the value that changed.
    animal_fields = {name.upper() for name, (path, _) in ANIMAL_RELATIONS.items() if path == 'animal'}
    for row in content['history']:
        kind = row['resource_type'].upper()
        fields = {'animal', 'animal_id'} if kind in animal_fields else set()
        if kind in {'PARTO', 'GESTACION'}:
            fields = {'mother', 'mother_id', 'madre_id'}
        if any(c['field'] in fields and c.get('after') == animal for c in row['changes']):
            resources.add((kind, row['resource_id']))
    return resources


def animal_resources(ranch_id, animal_id):
    """Include facts stored under their own identity in the animal's history."""
    from apps.animals.identities import family_ids
    identities = family_ids(animal_id, ranch_id)
    result = Q(resource_id__in=identities, resource_type__iexact='ANIMAL')
    for model_name, (animal_path, ranch_path) in ANIMAL_RELATIONS.items():
        model = apps.get_model('core', model_name)
        rows = model.objects.filter(**{f'{animal_path}_id__in': identities, f'{ranch_path}_id': ranch_id})
        result |= Q(resource_type__iexact=model_name, resource_id__in=rows.values('pk'))
    return result
