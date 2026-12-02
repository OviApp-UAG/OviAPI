"""Business projections used to freeze a ranch's selected offline sections."""
from uuid import UUID
from zoneinfo import ZoneInfo

from django.apps import apps
from django.db.models import Case, Exists, F, OuterRef, Prefetch, Q, Value, When
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PermissionCode
from apps.animals.domain_models import AnimalFact, Parentage, ReproductiveAssessment
from apps.animals.models import EstanciaAnimal, Medicion
from apps.animals.projections import ProjectionContext, animal_data, permitted_detail
from apps.animals.weight_milestones import weight_data
from apps.associations.models import Afiliacion, Solicitud
from apps.auditing.history import ANIMAL_RELATIONS, RESOURCE_PERMISSIONS, project_event
from apps.auditing.models import Auditoria
from apps.finances.models import FinancialEntry
from apps.finances.services import _entry_data
from apps.health.assessments import assessment_data
from apps.health.batch_models import TreatmentBatch
from apps.health.models import HealthApplication
from apps.health.services import treatment_data
from apps.nutrition.models import DietAssignment, FormulaVersion, IngredientVersion, NutritionProfileVersion
from apps.nutrition.services import assignment_list, formula_data, ingredient_data, profile_data
from apps.ranches.services import base_data
from apps.reproduction.birth_corrections import birth_summary
from apps.reproduction.models import CriaParto, Gestacion, Parto
from apps.reproduction.pregnancies import pregnancy_data
from apps.storage.models import EvidenceLink


def _lot_members(ranch_id, lot_ids, grants):
    if not lot_ids:
        return set()
    matches, members = set(), set()
    if (PermissionCode.HEALTH_READ.value, 'HEALTH') in grants:
        rows = TreatmentBatch.objects.filter(pk__in=lot_ids, ranch_id=ranch_id).values_list(
            'pk', 'members__animal_id', 'members__application_id',
        )
        for lot, member, applied in rows:
            matches.add(str(lot))
            if applied:
                members.add(member)
    if (PermissionCode.ANIMAL_READ.value, 'INVENTORY') in grants:
        rows = AnimalFact.objects.filter(stay__ranch_id=ranch_id, kind='WEANING',
                                         group_id__in=lot_ids, annulled=False).values_list('group_id', 'animal_id')
        for lot, member in rows:
            matches.add(str(lot))
            members.add(member)
    if matches != set(lot_ids):
        raise NotFound()
    return members


def _projection(stays, cut, sections):
    support = []
    if stays and 'REPRODUCTION' in sections:
        mothers = Parto.objects.filter(ranch_id=stays[0].ranch_id, mother_id__in=[stay.animal_id for stay in stays],
                                       effective_date__lte=cut).exclude(status='ANNULLED').order_by(
            'mother_id', '-effective_date', '-created_at', '-pk',
        ).distinct('mother_id')
        children = CriaParto.objects.filter(birth_id__in=mothers.values('pk')).exclude(
            animal__registry_status='ANNULLED',
        ).values('animal_id')
        support = list(EstanciaAnimal.objects.filter(ranch_id=stays[0].ranch_id, animal_id__in=children,
            entry_date__lte=cut).exclude(status='ANNULLED').exclude(animal_id__in=[stay.animal_id for stay in stays])
            .select_related('animal', 'ranch').order_by('animal_id', '-entry_date', '-created_at', 'pk').distinct('animal_id'))
    context = ProjectionContext(stays + support, cut)
    for stay in stays:
        yield permitted_detail(None, stay.ranch_id, animal_data(stay, cut, context), sections)


def _inventory(stays, cut, sections, grants):
    yield from _projection(stays, cut, sections)
    if (PermissionCode.MEASUREMENT_READ.value, 'INVENTORY') in grants:
        rows = Medicion.objects.filter(stay__in=stays, type='WEIGHT', effective_date__lte=cut).select_related(
            'animal', 'responsible', 'created_by', 'weightcapture',
        ).order_by('effective_date', 'pk')
        for row in rows.iterator():
            yield weight_data(row, row.animal)


def _births(ranch_id, animal_ids, cut, sections):
    children = CriaParto.objects.exclude(animal__registry_status='ANNULLED').order_by('pk')
    rows = Parto.objects.filter(ranch_id=ranch_id, effective_date__lte=cut).filter(
        Q(mother_id__in=animal_ids) | Q(crias__animal_id__in=animal_ids),
    ).distinct().select_related('ranch', 'responsible', 'created_by').prefetch_related(
        Prefetch('crias', queryset=children, to_attr='effective_children'),
    ).order_by('effective_date', 'pk')
    for row in rows.iterator(chunk_size=100):
        result = birth_summary(row, ())
        if 'REPRODUCTION' not in sections:
            result.pop('gestacion_id')
        if 'IDENTIFICATION' in sections:
            result['client_refs'] = [item for item in result['client_refs'] if UUID(item['animal_id']) in animal_ids]
        else:
            result.pop('client_refs')
        yield result


def _procedures(actor, ranch, affiliation_ids, animal_ids, explicit):
    from apps.health.deaths import visible_requests as death_requests
    from apps.reproduction.birth_requests import visible as birth_requests
    from apps.reproduction.correction_views import visible_requests as consolidations

    if not explicit:
        rows = Solicitud.objects.filter(ranch=ranch).filter(Q(requested_by=actor) | Q(afiliacion_id__in=affiliation_ids))
        for row in rows.order_by('requested_at', 'pk').iterator():
            yield {**base_data(row), 'kind': row.kind, 'status': row.status,
                   'requested_at': row.requested_at, 'resolved_at': row.resolved_at}
    for kind, query, selected in (
        ('BIRTH_CORRECTION', birth_requests, Q(birth__mother_id__in=animal_ids) | Q(birth__crias__animal_id__in=animal_ids)),
        ('ANIMAL_CONSOLIDATION', consolidations, Q(canonical_id__in=animal_ids) | Q(duplicate_id__in=animal_ids)),
        (None, death_requests, Q(fact__animal_id__in=animal_ids)),
    ):
        try:
            rows = query(actor, ranch.pk)
        except (NotFound, PermissionDenied):
            continue
        if explicit:
            rows = rows.filter(selected).distinct()
        for row in rows.order_by('created_at', 'pk').iterator():
            yield {**base_data(row), 'kind': kind or row.kind, 'status': row.status,
                   'requested_at': row.created_at, 'resolved_at': row.resolved_at}


def _filiation(ranch, animal_ids):
    rows = Parentage.objects.filter(ranch=ranch, animal_id__in=animal_ids).select_related('external_parent').order_by('created_at', 'pk')
    for row in rows.iterator():
        ref = row.external_parent
        yield {**base_data(row), 'hijo_id': row.animal_id, 'rol': row.role, 'tipo': row.kind,
               'certeza': row.certainty, 'active': row.active, 'progenitor_id': row.parent_id,
               'referencia_externa': ({'id': ref.pk, 'nombre_o_identificador': ref.name, 'emisor': ref.issuer or None,
                                       'folio': ref.folio or None} if ref else None)}


def _treatments(stays, cut):
    rows = HealthApplication.objects.filter(stay__in=stays, effective_date__lte=cut).select_related(
        'product', 'responsible', 'created_by',
    ).order_by('effective_date', 'pk')
    for row in rows.iterator():
        yield treatment_data(row)


def _reproduction(ranch, stays, animal_ids, cut, sections, grants):
    births = Parto.objects.filter(pregnancy=OuterRef('pk'), status='CONFIRMED')
    rows = Gestacion.objects.filter(ranch=ranch, mother_id__in=animal_ids).select_related('breeding_event').annotate(
        effective_status=Case(When(Exists(births), then=Value('ENDED_BY_BIRTH')), default=F('status')),
    ).order_by('created_at', 'pk')
    for pregnancy in pregnancy_data(list(rows), ranch.pk, show_fathers='FILIATION' in sections):
        yield {'tipo': 'PREGNANCY', **pregnancy}
    assessments = ReproductiveAssessment.objects.filter(stay__in=stays, effective_date__lte=cut).select_related(
        'responsible', 'created_by', 'stay__ranch',
    ).prefetch_related('measurements__responsible', 'evidence').order_by('effective_date', 'pk')
    for row in assessments.iterator(chunk_size=100):
        result = assessment_data(row)
        if (PermissionCode.MEASUREMENT_READ.value, 'INVENTORY') not in grants:
            result.pop('mediciones')
        yield {'tipo': 'REPRODUCTIVE_ASSESSMENT', **result, 'animal_id': row.animal_id}


def _finance(ranch, animal_ids, cut, partial):
    rows = FinancialEntry.objects.filter(ranch=ranch, fecha_hecho__lte=cut)
    if partial:
        rows = rows.filter(animal_id__in=animal_ids)
    rows = rows.select_related('actor', 'period').order_by('fecha_hecho', 'pk')
    for row in rows.iterator():
        data = _entry_data(row)
        yield {key: value for key, value in data.items()
               if key not in ('contraparte', 'comprobante_id', 'reparto')}


def _nutrition(ranch, stays, cut):
    for model, represent, kind in ((IngredientVersion, ingredient_data, 'INGREDIENT_VERSION'),
                                   (NutritionProfileVersion, profile_data, 'NUTRITION_PROFILE_VERSION'),
                                   (FormulaVersion, formula_data, 'FORMULA_VERSION')):
        for row in model.objects.filter(ranch=ranch, created_at__date__lte=cut).order_by('created_at', 'pk').iterator():
            yield {'tipo': kind, **represent(row)}
    rows = DietAssignment.objects.filter(stay__in=stays).select_related('formula', 'stay__animal')
    for assignment in assignment_list(rows, cut, None):
        yield {'tipo': 'DIET_ASSIGNMENT', **assignment}


def _history(ranch_id, sections, section, grants, animal_ids, explicit, now, since, cut):
    scope = Q(pk__in=[])
    for kind, permission in RESOURCE_PERMISSIONS.items():
        code, resource_section = permission
        if resource_section != section or (code.value, section) not in grants:
            continue
        match = Q(resource_type__iexact=kind)
        if explicit:
            relation = next((name for name in ANIMAL_RELATIONS if name.upper() == kind), None)
            if kind == 'ANIMAL':
                match &= Q(resource_id__in=animal_ids)
            elif relation is not None:
                animal_field, ranch_field = ANIMAL_RELATIONS[relation]
                related = apps.get_model('core', relation).objects.filter(
                    **{f'{animal_field}_id__in': animal_ids, f'{ranch_field}_id': ranch_id},
                )
                match &= Q(resource_id__in=related.values('pk'))
            else:
                continue
        scope |= match
    rows = Auditoria.objects.filter(scope, scope=f'ranch:{ranch_id}', recorded_at__lte=now).filter(
        Q(effective_time__lte=now) | (Q(effective_time__isnull=True) &
          (Q(effective_date__isnull=True) | Q(effective_date__lte=cut))),
    )
    if since is not None:
        rows = rows.filter(recorded_at__gte=since)
    for row in rows.select_related('actor').order_by('recorded_at', 'pk').iterator():
        event = project_event(row, sections)
        if section == 'BIRTHS':
            excluded = []
            if 'IDENTIFICATION' not in sections or explicit:
                excluded.extend(('cria', 'child', 'ref', 'madre', 'mother'))
            if 'REPRODUCTION' not in sections:
                excluded.extend(('gesta', 'pregn', 'parent', 'father', 'padre'))
            allowed = [change for change in event['changes']
                       if not any(word in change['field'].lower() for word in excluded)]
            if allowed != event['changes']:
                event.update(changes=allowed, motivo='')
        yield {'tipo': 'AUDIT_EVENT', **event}


def selection_rows(actor, ranch, selection, access, now, limit):
    sections = set(selection['sections'])
    grants = {tuple(pair) for pair in access['grants']}
    cut = now.astimezone(ZoneInfo(ranch.timezone)).date()
    explicit = bool(selection['animal_ids'] or selection['lote_ids'])
    selected = set(selection['animal_ids'])
    selected.update(str(pk) for pk in _lot_members(ranch.pk, selection['lote_ids'], grants))
    stays = EstanciaAnimal.objects.filter(ranch=ranch, entry_date__lte=cut).exclude(
        Q(status='ANNULLED') | Q(animal__registry_status='ANNULLED'),
    ).order_by('animal_id', '-entry_date', '-created_at', 'pk').distinct('animal_id')
    if explicit:
        stays = stays.filter(animal_id__in=selected)
    stays = list(stays.select_related('animal', 'ranch')[:limit + 1])
    if len(stays) > limit:
        raise ValidationError({'selection': 'Reduce la selección de animales para preparar la copia completa.'})
    animal_ids = {stay.animal_id for stay in stays}
    if explicit and {str(pk) for pk in animal_ids} != selected:
        raise NotFound()
    affiliation_ids = [row['id'] for row in access['context']['affiliations']]
    states = {
        'IDENTIFICATION': lambda: _projection(stays, cut, sections),
        'INVENTORY': lambda: _inventory(stays, cut, sections, grants),
        'BIRTHS': lambda: _births(ranch.pk, animal_ids, cut, sections),
        'FILIATION': lambda: _filiation(ranch, animal_ids),
        'PROCEDURES': lambda: _procedures(actor, ranch, affiliation_ids, animal_ids, explicit),
        'HEALTH': lambda: _treatments(stays, cut),
        'REPRODUCTION': lambda: _reproduction(ranch, stays, animal_ids, cut, sections, grants),
        'FINANCE': lambda: _finance(ranch, animal_ids, cut, explicit),
        'NUTRITION': lambda: _nutrition(ranch, stays, cut),
    }
    since = Afiliacion.objects.filter(id__in=affiliation_ids).order_by('-active_from').values_list('active_from', flat=True).first()
    coverage = {section: {'state': 'PARTIAL' if explicit else 'COMPLETE', 'animal_count': len(stays)}
                for section in selection['sections']}
    def records(section):
        yield from states[section]()
        yield from _history(ranch.pk, sections, section, grants, animal_ids, explicit, now, since, cut)

    return animal_ids, coverage, ((section, records(section)) for section in selection['sections'])


def photo_links(ranch_id, selection, animal_ids, now):
    if not selection['include_photos']:
        return [], [], {}
    sections = set(selection['sections'])
    targets = Q(pk__in=[])
    if 'IDENTIFICATION' in sections:
        targets |= Q(animal_id__in=animal_ids, purpose__in=('ANIMAL', 'PURCHASE'))
    if 'FILIATION' in sections:
        targets |= Q(animal_id__in=animal_ids, purpose__in=('FILIATION', 'GENETIC'))
    if 'BIRTHS' in sections:
        targets |= Q(birth__mother_id__in=animal_ids, purpose__in=('BIRTH', 'CORRECTION'))
        targets |= Q(birth__crias__animal_id__in=animal_ids, purpose__in=('BIRTH', 'CORRECTION'))
    rows = EvidenceLink.objects.filter(targets, ranch_id=ranch_id, file__ranch_id=ranch_id,
        unlinked_at__isnull=True, linked_at__lte=now, file__status='AVAILABLE',
        file__purpose=F('purpose'), file__content_type__startswith='image/',
    ).select_related('file').order_by('file_id', 'pk').distinct()
    files, links, records = {}, [], {}
    for link in rows.iterator():
        file = link.file
        files[file.pk] = {'file_id': str(file.pk), 'version': file.version,
                          'size_bytes': file.size_bytes, 'sha256': file.stored_sha256}
        links.append(str(link.pk))
        section = 'BIRTHS' if link.birth_id else ('FILIATION' if link.purpose in ('GENETIC', 'FILIATION') else 'IDENTIFICATION')
        records.setdefault(section, []).append({'tipo': 'PHOTO_REFERENCE', 'file_id': str(file.pk),
            'animal_id': link.animal_id, 'birth_id': link.birth_id, 'purpose': link.purpose})
        if len(files) > 200 or file.size_bytes > 5_000_000:
            raise ValidationError({'include_photos': 'Reduce la selección a 200 fotos de hasta 5 MB.'})
    return list(files.values()), links, records
