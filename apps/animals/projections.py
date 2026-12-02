"""Proyecciones desde estancias y hechos persistentes, con fechas efectivas."""
from datetime import datetime, time, timedelta
from collections import defaultdict
from zoneinfo import ZoneInfo
from django.db.models import Case, F, Q, When
from django.db.models.functions import TruncDate
from django.utils import timezone
from rest_framework.exceptions import ValidationError
from rest_framework.exceptions import APIException
from apps.accounts.access_policy import PermissionCode
from apps.core.domain import require_access, ranch_today, json_data
from apps.ranches.models import Ranch
from apps.reproduction.models import CriaParto, Gestacion
from .models import EstanciaAnimal
from .domain_models import AnimalFact, ReproductiveAssessment
from .estado_animal import animal_dimensions
from .inventario import inventory_at, reconcile
from .models import FolioEstancia
from .movement_models import TransferProposalMember


def _gestations_at(ranch, cut):
    no_events = Q(diagnosis_event__isnull=True, breeding_event__isnull=True)
    return Gestacion.objects.filter(ranch=ranch).select_related('breeding_event', 'diagnosis_event').filter(
        Q(diagnosis_event__effective_date__lte=cut) | Q(breeding_event__effective_date__lte=cut)
        | (no_events & Q(created_at__date__lte=cut)),
    ).annotate(projection_date=Case(
        When(diagnosis_event__effective_date__lte=cut, then=F('diagnosis_event__effective_date')),
        When(breeding_event__effective_date__lte=cut, then=F('breeding_event__effective_date')),
        default=TruncDate('created_at'),
    )).order_by('projection_date', 'created_at', 'pk')


def pending_transfers(ranch_id, cut, zone):
    end = datetime.combine(cut + timedelta(days=1), time.min, ZoneInfo(zone))
    now = timezone.now()
    if now < end:
        # Para el día en curso se usa el instante real, no el fin del día.
        window = Q(proposal__proposed_at__lte=now, proposal__expires_at__gt=now)
        open_at_cut = Q(proposal__concluded_at__isnull=True) | Q(proposal__concluded_at__gt=now)
    else:
        window = Q(proposal__proposed_at__lt=end, proposal__expires_at__gte=end)
        open_at_cut = Q(proposal__concluded_at__isnull=True) | Q(proposal__concluded_at__gte=end)
    return set(TransferProposalMember.objects.filter(window & open_at_cut, proposal__origin_id=ranch_id).exclude(
        proposal__status='DRAFT',
    ).values_list('animal_id', flat=True))


class ProjectionContext:
    """Carga el corte en consultas acotadas, no una serie de consultas por animal."""
    def __init__(self, stays, cut):
        self.facts = defaultdict(list)
        self.assessments = defaultdict(list)
        self.children = defaultdict(list)
        self.latest_birth = {}
        self.birth_by_child = {}
        self.gestations = {}
        self.folios = {}
        self.stays = {}
        self.pregnancies_with_birth = set()
        self.pending = set()
        self.identity_details = {}
        self.transferred_identities = {}
        if not stays:
            return
        self.transferred_identities = dict(TransferProposalMember.objects.filter(
            origin_stay__in=stays, destination_folio__isnull=False, proposal__status='ACCEPTED',
        ).values_list('origin_stay_id', 'origin_identity'))
        ranch = stays[0].ranch
        self.pending = pending_transfers(ranch.pk, cut, ranch.timezone)
        identities = [stay.animal_id for stay in stays]
        for stay in sorted(stays, key=lambda row: (row.entry_date, row.created_at)):
            self.stays[stay.animal_id] = stay
        from apps.reproduction.correction_models import AnimalIdentityAlias
        aliases = list(AnimalIdentityAlias.objects.filter(ranch=ranch).values(
            'duplicate_id', 'canonical_id', 'resolution_id'))
        alias_map = {row['duplicate_id']: row['canonical_id'] for row in aliases}
        def canonical(identity):
            seen = set()
            while identity in alias_map and identity not in seen:
                seen.add(identity)
                identity = alias_map[identity]
            return identity
        for identity in identities:
            root = canonical(identity)
            family = {root, *[key for key in alias_map if canonical(key) == root]}
            self.identity_details[identity] = {'canonical_animal_id': str(root), 'is_canonical': root == identity,
                'historical_animal_ids': sorted(str(key) for key in family),
                'identity_resolutions': [str(row['resolution_id']) for row in aliases if row['duplicate_id'] in family]}
        for fact in AnimalFact.objects.filter(stay__ranch=ranch, annulled=False, effective_date__lte=cut).order_by('effective_date', 'created_at'):
            self.facts[fact.stay_id].append(fact)
            # Facts retain the old animal/stay IDs. Current canonical state must
            # nevertheless observe a death/isolation recorded on one of its aliases.
            root_stay = self.stays.get(canonical(fact.animal_id))
            if canonical(fact.animal_id) != fact.animal_id and root_stay is not None and root_stay.pk != fact.stay_id:
                self.facts[root_stay.pk].append(fact)
        for assessment in ReproductiveAssessment.objects.filter(stay__ranch=ranch, annulled=False, effective_date__lte=cut):
            self.assessments[assessment.animal_id].append(assessment)
        from apps.reproduction.models import Parto
        births = list(Parto.objects.filter(ranch=ranch, effective_date__lte=cut).exclude(status='ANNULLED').order_by('effective_date', 'created_at'))
        for birth in births:
            self.latest_birth[birth.mother_id] = birth
            if birth.pregnancy_id:
                self.pregnancies_with_birth.add(birth.pregnancy_id)
        for child in CriaParto.objects.filter(birth__in=births).exclude(animal__registry_status='ANNULLED').select_related('animal', 'birth'):
            self.children[child.birth_id].append(child)
            self.birth_by_child[child.animal_id] = child
        for child in CriaParto.objects.filter(animal_id__in=identities).exclude(birth__status='ANNULLED').select_related('birth'):
            self.birth_by_child[child.animal_id] = child
        for pregnancy in _gestations_at(ranch, cut):
            self.gestations[pregnancy.mother_id] = pregnancy
        cutoff = datetime.combine(cut + timedelta(days=1), time.min, ZoneInfo(ranch.timezone))
        for folio in FolioEstancia.objects.filter(estancia__in=stays, valid_from__lt=cutoff).exclude(status='ANNULLED').filter(
            Q(valid_until__isnull=True) | Q(valid_until__gte=cutoff),
        ).order_by('valid_from'):
            self.folios[folio.estancia_id] = folio


def historic_identity(stay, context):
    if context is not None:
        return context.transferred_identities.get(stay.pk)
    return TransferProposalMember.objects.filter(
        origin_stay=stay, destination_folio__isnull=False, proposal__status='ACCEPTED',
    ).values_list('origin_identity', flat=True).first()


def state_input(stay, cut, context=None):
    animal = stay.animal
    snapshot = historic_identity(stay, context)
    facts = context.facts[stay.pk] if context is not None else list(AnimalFact.objects.filter(stay=stay, annulled=False, effective_date__lte=cut).order_by('effective_date', 'created_at'))
    if context is None:
        from .identities import family_ids
        family = family_ids(animal.pk, stay.ranch_id)
        if len(family) > 1:
            facts = list(AnimalFact.objects.filter(animal_id__in=family, stay__ranch=stay.ranch,
                annulled=False, effective_date__lte=cut).order_by('effective_date', 'created_at'))
    registry_status = animal.registry_status if snapshot is None else snapshot.get('estado_registro')
    inventory = 'ANNULLED' if registry_status == 'ANNULLED' else 'ACTIVE'
    for fact in facts:
        if fact.kind == 'DEATH':
            inventory = 'DEAD'
        elif fact.kind == 'EXIT':
            inventory = 'SLAUGHTERED' if fact.exit_reason == 'SACRIFICIO' else 'EXITED'
        elif fact.kind == 'MISSING':
            inventory = 'MISSING'
        elif fact.kind == 'RECOVERED' and inventory == 'MISSING':
            inventory = 'ACTIVE'
    if stay.exit_date and stay.exit_date <= cut and inventory == 'ACTIVE':
        inventory = 'EXITED'
    birth = context.birth_by_child.get(animal.pk) if context is not None else CriaParto.objects.filter(animal=animal).exclude(birth__status='ANNULLED').select_related('birth').first()
    if birth and birth.birth_condition == 'STILLBORN':
        inventory = 'DEAD'
    pending = context.pending if context is not None else pending_transfers(stay.ranch_id, cut, stay.ranch.timezone)
    if inventory == 'ACTIVE' and animal.pk in pending:
        inventory = 'TRANSFER_PENDING'
    pregnancy = (context.gestations.get(animal.pk) if context is not None
                 else _gestations_at(stay.ranch, cut).filter(mother=animal).last())
    gestation = pregnancy.status if pregnancy else 'NO_DIAGNOSIS'
    ended_by_birth = pregnancy is not None and (pregnancy.pk in context.pregnancies_with_birth if context is not None else pregnancy.partos.filter(effective_date__lte=cut).exclude(status='ANNULLED').exists())
    if ended_by_birth:
        gestation = 'ENDED_BY_BIRTH'
    if pregnancy and gestation == 'ENDED_BY_BIRTH' and not ended_by_birth:
        gestation = 'CONFIRMED'
    if pregnancy and gestation == 'ENDED_BY_LOSS' and pregnancy.ended_at and pregnancy.ended_at.date() > cut:
        gestation = 'CONFIRMED'
    if pregnancy and pregnancy.diagnosis_event and pregnancy.diagnosis_event.effective_date > cut and not ended_by_birth:
        gestation = 'EXPOSED'
    sanitary = 'NO_ALERT'
    for fact in facts:
        if fact.kind == 'ISOLATION':
            sanitary = 'ISOLATED'
        elif fact.kind == 'REINTEGRATION':
            sanitary = 'REINTEGRATED'
    children = []
    latest_birth = context.latest_birth.get(animal.pk) if context is not None else animal.partos.filter(ranch=stay.ranch, effective_date__lte=cut).exclude(status='ANNULLED').order_by('-effective_date').first()
    if latest_birth:
        current_children = (context.children[latest_birth.pk] if context is not None else
                            latest_birth.crias.exclude(animal__registry_status='ANNULLED').select_related('animal'))
        for child in current_children:
            if context is None:
                child_stay = child.animal.estancias.filter(ranch=stay.ranch, entry_date__lte=cut).exclude(status='ANNULLED').order_by('-entry_date').first()
                child_facts = list(child.animal.facts.filter(stay=child_stay, annulled=False, effective_date__lte=cut).order_by('effective_date', 'created_at'))
            else:
                child_stay = context.stays.get(child.animal_id)
                child_facts = context.facts[child_stay.pk] if child_stay else []
            dead = child.birth_condition == 'STILLBORN' or any(f.kind == 'DEATH' for f in child_facts)
            exited = child_stay is None or (child_stay.exit_date is not None and child_stay.exit_date <= cut)
            missing = False
            for fact in child_facts:
                if fact.kind == 'MISSING':
                    missing = True
                elif fact.kind == 'RECOVERED':
                    missing = False
            children.append({'estado_inventario': 'DEAD' if dead else 'EXITED' if exited else 'MISSING' if missing else 'ACTIVE',
                             'destetada': any(f.kind == 'WEANING' for f in child_facts)})
    assessment = [{'id': str(e.pk), 'fecha': e.effective_date, 'hora': e.effective_time, 'registrada': e.created_at,
                   'resultado': e.result, 'version': e.version}
                  for e in (context.assessments[animal.pk] if context is not None else ReproductiveAssessment.objects.filter(animal=animal, stay__ranch=stay.ranch, annulled=False, effective_date__lte=cut))]
    estimated = None
    if snapshot is None and animal.estimation_date:
        estimated = {'edad_anios': animal.estimated_age_years, 'edad_meses': animal.estimated_age_months, 'fecha_estimacion': animal.estimation_date}
    sex = animal.sex if snapshot is None else snapshot.get('sexo', 'UNKNOWN')
    birth_date = animal.birth_date if snapshot is None else snapshot.get('fecha_nacimiento')
    if isinstance(birth_date, str):
        birth_date = datetime.fromisoformat(birth_date).date()
    return {'sexo': sex, 'estado_inventario': inventory, 'fecha_nacimiento': birth_date,
            'edad_estimada': estimated, 'destetado': any(f.kind == 'WEANING' for f in facts),
            'cria_conocida': birth is not None, 'evaluaciones': assessment, 'gestacion': gestation,
            'crias': children, 'ingreso': {'motivo': stay.entry_reason, 'situacion_lactancia': getattr(stay, 'entry_lactation', None)},
            'sanidad': sanitary, 'corral_id': str(stay.corral_id) if stay.corral_id else None}


def animal_data(stay, cut, context=None):
    from .identities import identity_data
    identity = context.identity_details.get(stay.animal_id) if context is not None else None
    if identity is None:
        identity = identity_data(stay.animal_id, stay.ranch_id)
    cutoff = datetime.combine(cut + timedelta(days=1), time.min, ZoneInfo(stay.ranch.timezone))
    folio = context.folios.get(stay.pk) if context is not None else stay.folios.filter(valid_from__lt=cutoff).exclude(status='ANNULLED').filter(
        Q(valid_until__isnull=True) | Q(valid_until__gte=cutoff),
    ).order_by('-valid_from').first()
    dimensions = animal_dimensions(state_input(stay, cut, context), cut)
    snapshot = historic_identity(stay, context)
    fields = {
        'version': stay.animal.version, 'created_at': stay.animal.created_at,
        'sexo': 'UNDETERMINED' if stay.animal.sex == 'UNKNOWN' else stay.animal.sex,
        'raza_codigo': stay.animal.breed_code, 'color_codigo': stay.animal.color_code,
        'estado_registro': stay.animal.registry_status, 'fecha_nacimiento': stay.animal.birth_date,
    }
    if snapshot is not None:
        fields = {key: snapshot.get(key) for key in fields}
        identity = {}
    return json_data({'id': stay.animal_id, 'ranch_id': stay.ranch_id,
                      'folio': folio.folio if folio else None, **dimensions, **fields, **identity})


def detail_visibility(actor, ranch_id):
    visible = set()
    for permission, section in [(PermissionCode.HEALTH_READ, 'HEALTH'), (PermissionCode.REPRODUCTION_READ, 'REPRODUCTION')]:
        try:
            require_access(actor, ranch_id, permission, section=section)
            visible.add(section)
        except APIException as exc:
            if exc.status_code not in (403, 404):
                raise
    return visible


def permitted_detail(actor, ranch_id, detail, visibility=None):
    """La consulta de ficha no amplía permisos clínicos o reproductivos."""
    result = dict(detail)
    visibility = detail_visibility(actor, ranch_id) if visibility is None else visibility
    for permission, section, fields in [
        (PermissionCode.HEALTH_READ, 'HEALTH', ('sanidad',)),
        (PermissionCode.REPRODUCTION_READ, 'REPRODUCTION', ('aptitud_reproductiva', 'gestacion', 'lactancia')),
    ]:
        if section not in visibility:
            for field in fields:
                result.pop(field, None)
    return result


def inventory_rows(actor, ranch_id, cut, filters):
    require_access(actor, ranch_id, PermissionCode.ANIMAL_READ, section='INVENTORY')
    if 'condicion' in filters:
        require_access(actor, ranch_id, PermissionCode.REPRODUCTION_READ, section='REPRODUCTION')
    ranch = Ranch.objects.get(pk=ranch_id)
    if cut > ranch_today(ranch):
        raise ValidationError({'fecha_corte': 'El corte no puede estar en el futuro.'})
    rows, details = [], {}
    stays = list(EstanciaAnimal.objects.filter(ranch=ranch, entry_date__lte=cut).exclude(status='ANNULLED').select_related('animal', 'ranch').order_by('entry_date', 'created_at', 'pk'))
    context = ProjectionContext(stays, cut)
    for stay in stays:
        detail = animal_data(stay, cut, context)
        detail['fecha_ingreso'] = stay.entry_date.isoformat()
        details[str(stay.animal_id)] = detail
        row = {'estancia_id': str(stay.pk), 'animal_id': str(stay.animal_id), 'rancho_id': str(ranch.pk),
               'entrada': stay.entry_date, 'motivo_entrada': stay.entry_reason, 'estado_registro': detail['estado_registro'],
               'posible_duplicado': detail['estado_registro'] == 'UNDER_REVIEW', 'folio': detail['folio'],
               'sexo': detail['sexo'], 'raza_codigo': detail['raza_codigo'], 'etapa': detail['etapa']['etapa'],
               'condicion': detail['gestacion'], 'corral_id': detail['corral_id']}
        row['transferencia_pendiente'] = stay.animal_id in context.pending
        if stay.exit_date:
            row.update(salida=stay.exit_date, motivo_salida='SALIDA')
        birth = context.birth_by_child.get(stay.animal_id)
        if birth and birth.birth_condition == 'STILLBORN':
            row['suma_vivos'] = False  # Mortinata: tiene identidad, pero nunca ingresó al inventario vivo.
        segments = [row]
        for fact in context.facts[stay.pk]:
            current = segments[-1]
            if fact.kind == 'DEATH':
                current['muerte'] = fact.effective_date
            elif fact.kind == 'EXIT':
                current.update(salida=fact.effective_date, motivo_salida=fact.exit_reason or 'SALIDA')
            elif fact.kind == 'MISSING':
                current['extravio'] = fact.effective_date
            elif fact.kind == 'RECOVERED' and 'extravio' in current:
                recovered = {key: value for key, value in row.items() if key not in ('muerte', 'salida', 'motivo_salida', 'extravio')}
                recovered.update(estancia_id=str(fact.pk), entrada=fact.effective_date, motivo_entrada='RECOVERED')
                segments.append(recovered)
        rows.extend(segments)
    normalized = {key: str(value) if key == 'corral_id' else value for key, value in filters.items()}
    summary = inventory_at(rows, str(ranch_id), cut, normalized)
    living = set(summary['animales'])
    for key in ('extraviados', 'muertos', 'salidos'):
        summary[key] = sorted(set(summary[key]) - living)
    summary['animales'] = sorted(living)
    summary['vivos'] = len(living)
    for key in ('provisionales', 'transferencia_pendiente'):
        summary[key] = sorted(set(summary[key]))
    return rows, details, summary
