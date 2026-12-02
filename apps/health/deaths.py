"""API-045: muerte, corrección y anulación autorizada (RF-17, RF-16, RNF-08; REGLAS 7.2; A-26).

- La muerte exige fecha efectiva y responsable; la causa puede quedar Pendiente y no se pide
  foto. Saca al animal del inventario vivo desde su fecha efectiva; la ficha, la genealogía y
  la descendencia se conservan.
- Rancho independiente (o muerte registrada fuera de una afiliación vigente): dueño o
  trabajador con permiso de corrección (`animal.edit_direct`) corrige o anula directamente.
- Rancho afiliado con la muerte registrada durante esa afiliación: la corrección y la
  anulación se solicitan a la asociación (`DEATH_CORRECTION`/`DEATH_ANNULMENT`) y las resuelve
  un administrador o técnico de su ámbito, nunca quien solicitó. La ruta directa responde 409.
- Completar una causa Pendiente no es corregir: lo hace quien captura muertes, en cualquier
  rancho, y no hace reaparecer al animal. Cambiar una causa ya conocida o la fecha sí es corrección.
- La anulación es única: devuelve la situación válida anterior una sola vez; repetirla o
  anular con hechos posteriores incompatibles responde 409. La muerte original queda marcada
  anulada con su autor, fecha y motivo.
"""
from datetime import timedelta

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import NameField, StrictSerializer
from apps.animals.domain_models import AnimalFact
from apps.core.domain import (Command, StrictDate, TimeWithZoneField, UUID4Field, actor_stay, effective_time,
                              evidence_for, json_data, metadata, ranch_today, require_access, write_operation)
from apps.core.exceptions import StateConflict, VersionConflict
from apps.core.versioning import BaseVersionField
from apps.ranches.services import audit_snapshot, base_data, confirm_operation, lock_ranch, operation_replay

from .death_models import DeathCorrectionRequest

SECTION = 'INVENTORY'
DIRECT_PERMISSION = PermissionCode.ANIMAL_EDIT_DIRECT
REQUEST_KINDS = DeathCorrectionRequest.KINDS


# --- Entradas -----------------------------------------------------------------------------

class DeathChanges(StrictSerializer):
    """Solo el evento de muerte: fecha, hora y causa (DOC-002 §1.6.14)."""
    fecha_efectiva = StrictDate(required=False)
    hora_efectiva = TimeWithZoneField(required=False, allow_null=True)
    causa = NameField(min_length=1, max_length=1000, required=False)

    def validate(self, values):
        return validate_changes(values)


def validate_changes(changes):
    if not changes:
        raise serializers.ValidationError('Indica la fecha, la hora o la causa que se corrige.')
    if 'hora_efectiva' in changes and 'fecha_efectiva' not in changes:
        raise serializers.ValidationError({'hora_efectiva': 'Indica la hora junto con su fecha efectiva.'})
    return changes


class DeathCorrectionInput(Command):
    base_version = BaseVersionField()
    fecha_efectiva = StrictDate(required=False)
    hora_efectiva = TimeWithZoneField(required=False, allow_null=True)
    causa = NameField(min_length=1, max_length=1000, required=False)
    motivo = NameField(min_length=10, max_length=1000)

    def validate(self, values):
        validate_changes(_changes_of(values))
        return values


class DeathAnnulInput(Command):
    base_version = BaseVersionField()
    motivo = NameField(min_length=10, max_length=1000)


class DeathRequestInput(Command):
    kind = serializers.ChoiceField(choices=list(REQUEST_KINDS))
    resource_id = UUID4Field()
    resource_version = BaseVersionField()
    proposed_changes = DeathChanges(required=False)
    motivo = NameField(min_length=10, max_length=1000)
    evidence_ids = serializers.ListField(child=UUID4Field(), max_length=20, required=False)
    sin_evidencia_motivo = NameField(min_length=10, max_length=1000, required=False)

    def validate(self, values):
        if (values['kind'] == 'DEATH_CORRECTION') != ('proposed_changes' in values):
            raise serializers.ValidationError({'proposed_changes': 'La corrección propone cambios; la anulación no.'})
        ids = values.get('evidence_ids', [])
        if len(ids) != len(set(ids)):
            raise serializers.ValidationError({'evidence_ids': 'No repitas evidencias.'})
        if not ids and not values.get('sin_evidencia_motivo'):
            raise serializers.ValidationError({'sin_evidencia_motivo': 'Explica por qué no existe evidencia.'})
        return values


# --- Representación -----------------------------------------------------------------------

def _user(user):
    from apps.associations.serializers import usuario_minimo
    return usuario_minimo(user)


def death_data(fact):
    from zoneinfo import ZoneInfo
    zone = ZoneInfo(fact.stay.ranch.timezone)
    return json_data({
        **base_data(fact), 'animal_id': fact.animal_id, 'tipo': 'DEATH',
        'fecha_efectiva': fact.effective_date,
        'hora_efectiva': fact.effective_time.astimezone(zone).time().isoformat() if fact.effective_time else None,
        'precision': 'HORA' if fact.effective_time else 'FECHA',
        'causa': fact.reason or None, 'causa_pendiente': not fact.reason,
        'responsable_id': fact.responsible.public_id,
        'anulada': fact.annulled, 'anulada_en': fact.annulled_at, 'anulada_por': _user(fact.annulled_by),
        'motivo_anulacion': fact.annulment_reason or None,
    })


def deaths_of(actor, ranch_id, animal_id):
    actor_stay(actor, ranch_id, animal_id, PermissionCode.ANIMAL_READ, section=SECTION)
    rows = AnimalFact.objects.filter(stay__animal_id=animal_id, stay__ranch_id=ranch_id, kind='DEATH').select_related(
        'stay__ranch', 'responsible', 'annulled_by').order_by('effective_date', 'created_at')
    return [death_data(row) for row in rows]


# --- Reglas -------------------------------------------------------------------------------

def requires_institution(fact):
    """Muerte registrada durante la afiliación vigente: se corrige por la asociación (REGLAS 7.2)."""
    from apps.associations.services import regla_edicion_nacimiento
    return regla_edicion_nacimiento(rancho_id=fact.stay.ranch_id, registrado_en=fact.created_at)


def _lock(actor, ranch, animal_id, death_id, permission, *, section=SECTION):
    actor_stay(actor, ranch.pk, animal_id, permission, lock=True, section=section)
    fact = AnimalFact.objects.select_for_update(of=('self',)).select_related('stay__ranch', 'stay__animal', 'responsible',
        'annulled_by').filter(pk=death_id, animal_id=animal_id, stay__ranch=ranch, kind='DEATH').first()
    if fact is None:
        raise NotFound()
    return fact


LIVING_STATES = ('ACTIVE', 'TRANSFER_PENDING', 'MISSING')
INCOMPATIBLE_FACTS = ('DEATH', 'EXIT', 'MISSING', 'RECOVERED', 'MISSING_CLOSED', 'ISOLATION', 'REINTEGRATION')


def after_event(day, time):
    later = Q(effective_date__gt=day)
    if time is not None:
        later |= Q(effective_date=day, effective_time__gt=time)
    return later


def require_alive(stay, day, *, time=None, death=None):
    """La muerte cae sobre un animal vivo (o extraviado) en ``day`` y sin hechos vivos posteriores.

    Un extravío puede terminar en muerte; una salida, otra muerte o un parto posteriores son
    incompatibles y deben resolverse antes (REGLAS 7.2). ``death`` es la muerte que se corrige.
    """
    from apps.animals.domain_models import ReproductiveAssessment
    from apps.animals.models import Medicion
    from apps.animals.projections import state_input
    from apps.reproduction.models import Parto
    from .models import HealthApplication

    timing = after_event(day, time)
    later = stay.facts.filter(timing, annulled=False, kind__in=INCOMPATIBLE_FACTS)
    if death is not None:
        later = later.exclude(pk=death.pk)
    births = Parto.objects.filter(timing, mother_id=stay.animal_id, ranch_id=stay.ranch_id).exclude(
        status='ANNULLED')
    if (later.exists() or births.exists() or HealthApplication.objects.filter(timing, stay=stay).exists()
            or Medicion.objects.filter(stay=stay, effective_date__gt=day).exists()
            or ReproductiveAssessment.objects.filter(timing, stay=stay, annulled=False).exists()):
        raise StateConflict()
    # Al adelantar la muerte, el estado en la nueva fecha ya no la incluye; al atrasarla, sí.
    if (death is None or day < death.effective_date) and state_input(stay, day)['estado_inventario'] not in LIVING_STATES:
        raise StateConflict()


def _check_correction(fact, changes):
    if fact.annulled:
        raise StateConflict()
    day = changes.get('fecha_efectiva', fact.effective_date)
    if day > ranch_today(fact.stay.ranch) or day < fact.stay.entry_date:
        raise ValidationError({'fecha_efectiva': 'La fecha debe estar dentro de la estancia y no ser futura.'})
    if 'fecha_efectiva' in changes:
        require_alive(fact.stay, day, time=effective_time(day, changes.get('hora_efectiva')), death=fact)


def _apply_correction(actor, fact, changes):
    _check_correction(fact, changes)
    if 'fecha_efectiva' in changes:
        fact.effective_date = changes['fecha_efectiva']
        fact.effective_time = effective_time(changes['fecha_efectiva'], changes.get('hora_efectiva'))
    if 'causa' in changes:
        fact.reason = changes['causa']
    fact.version += 1
    fact.updated_by = actor
    fact.save(update_fields=['effective_date', 'effective_time', 'reason', 'version', 'updated_by', 'updated_at'])
    _touch_animal(actor, fact)


def _check_annulment(fact):
    if fact.annulled:
        # Repetir la anulación no reanima dos veces.
        raise StateConflict()
    stay = fact.stay
    if stay.status != 'OPEN' or stay.facts.filter(annulled=False, kind__in=('EXIT', 'DEATH'),
                                                  effective_date__gte=fact.effective_date).exclude(pk=fact.pk).exists():
        raise StateConflict()


def _apply_annulment(actor, fact, reason):
    _check_annulment(fact)
    fact.annulled, fact.annulled_at, fact.annulled_by, fact.annulment_reason = True, timezone.now(), actor, reason
    fact.version += 1
    fact.updated_by = actor
    fact.save(update_fields=['annulled', 'annulled_at', 'annulled_by', 'annulment_reason', 'version', 'updated_by', 'updated_at'])
    _touch_animal(actor, fact)


def _touch_animal(actor, fact):
    animal = fact.stay.animal
    animal.version += 1
    animal.updated_by = actor
    animal.save(update_fields=['version', 'updated_by', 'updated_at'])


def _changes_of(values):
    return {key: values[key] for key in ('fecha_efectiva', 'hora_efectiva', 'causa') if key in values}


# --- Rancho independiente: edición directa -------------------------------------------------

def completes_pending_cause(fact, changes):
    return set(changes) == {'causa'} and not fact.reason


def correct_direct(actor, ranch_id, animal_id, death_id, values, request_id):
    changes = _changes_of(values)
    preview = AnimalFact.objects.filter(pk=death_id, animal_id=animal_id, stay__ranch_id=ranch_id, kind='DEATH').first()
    completing = preview is not None and completes_pending_cause(preview, changes)
    permission = PermissionCode.MORTALITY_CAPTURE if completing else DIRECT_PERMISSION

    def create(ranch):
        fact = _lock(actor, ranch, animal_id, death_id, permission)
        if completes_pending_cause(fact, changes) != completing:
            raise VersionConflict()
        if not completing and requires_institution(fact).requiere_correccion_institucional:
            # Rancho afiliado: la fecha o una causa conocida se corrigen por correction-request.
            raise StateConflict()
        if fact.version != values['base_version']:
            raise VersionConflict()
        before = death_data(fact)
        _apply_correction(actor, fact, changes)
        after = death_data(fact)
        return fact, after, {'action': 'CORRECT', 'before': before, 'after': after}
    return write_operation(actor, ranch_id, permission, values, 'DEATH_CORRECTION', str(death_id), request_id,
                           create, section=SECTION)


def annul_direct(actor, ranch_id, animal_id, death_id, values, request_id):
    def create(ranch):
        fact = _lock(actor, ranch, animal_id, death_id, DIRECT_PERMISSION)
        if requires_institution(fact).requiere_correccion_institucional:
            raise StateConflict()
        if fact.version != values['base_version']:
            raise VersionConflict()
        before = death_data(fact)
        _apply_annulment(actor, fact, values['motivo'])
        after = death_data(fact)
        return fact, after, {'action': 'ANNUL', 'before': before, 'after': after}
    return write_operation(actor, ranch_id, DIRECT_PERMISSION, values, 'DEATH_ANNULMENT', str(death_id), request_id,
                           create, section=SECTION)


# --- Rancho afiliado: solicitud a la asociación ---------------------------------------------

def require_requester(actor, ranch_id):
    from apps.associations.policy import vinculos_vigentes
    require_access(actor, ranch_id, PermissionCode.CORRECTION_REQUEST, section=SECTION)
    if not vinculos_vigentes(actor).filter(ranch_id=ranch_id, scope_type='RANCH', profile__in=('OWNER', 'WORKER')).exists():
        raise PermissionDenied()


def request_data(row, *, now=None):
    from apps.associations.services import fecha_limite_baja
    now = now or timezone.now()
    attention = fecha_limite_baja(row.created_at, dias=3)
    return json_data({**base_data(row), 'kind': row.kind, 'ranch_id': row.fact.stay.ranch_id,
        'association_id': row.affiliation.association_id, 'animal_id': row.fact.animal_id, 'resource_id': row.fact_id,
        'resource_version': row.resource_version, 'current_resource_version': row.fact.version,
        'proposed_changes': row.proposed_changes or None, 'motivo': row.reason, 'evidence_ids': row.evidence_ids,
        'sin_evidencia_motivo': row.no_evidence_reason or None, 'status': row.status,
        'requested_by': _user(row.created_by), 'requested_at': row.created_at,
        'resolved_by': _user(row.resolved_by), 'resolved_at': row.resolved_at,
        'resolution_reason': row.decision_reason or None,
        'attention_due_at': attention, 'attention_overdue': row.status == 'PENDING' and now >= attention,
        'reminder_due': row.status == 'PENDING' and now >= fecha_limite_baja(row.created_at, dias=2) - timedelta(days=1)})


def visible_requests(actor, ranch_id):
    from apps.reproduction.duplicates import authorize
    rows = DeathCorrectionRequest.objects.select_related('fact__stay', 'affiliation', 'created_by', 'resolved_by').filter(
        fact__stay__ranch_id=ranch_id)
    try:
        affiliation = authorize(actor, ranch_id, section=SECTION)
    except APIException as exc:
        if exc.status_code not in (403, 404):
            raise
        affiliation = None
    if affiliation is not None:
        return rows.filter(affiliation=affiliation)
    require_requester(actor, ranch_id)
    return rows.filter(created_by=actor)


def _lock_request_fact(ranch, fact_id):
    fact = AnimalFact.objects.select_for_update(of=('self',)).select_related('stay__ranch', 'stay__animal', 'responsible',
        'annulled_by').filter(pk=fact_id, stay__ranch=ranch, kind='DEATH').first()
    if fact is None:
        raise NotFound()
    return fact


@transaction.atomic
def create_request(actor, ranch_id, values, request_id):
    kind = 'DEATH_REQUEST'
    fingerprint, replay = operation_replay(actor, kind, values, str(ranch_id), ranch_id=ranch_id)
    ranch = lock_ranch(ranch_id)
    require_requester(actor, ranch_id)
    fact = _lock_request_fact(ranch, values['resource_id'])
    if replay is not None:
        return replay
    rule = requires_institution(fact)
    if not rule.requiere_correccion_institucional:
        raise StateConflict()
    if fact.version != values['resource_version']:
        raise VersionConflict()
    if DeathCorrectionRequest.objects.filter(fact=fact, status='PENDING').exists():
        raise StateConflict()
    changes = values.get('proposed_changes', {})
    # Se valida ahora contra el estado actual; la resolución vuelve a comprobarlo.
    if values['kind'] == 'DEATH_CORRECTION':
        _check_correction(fact, changes)
    else:
        _check_annulment(fact)
    evidence = values.get('evidence_ids', [])
    evidence_for(ranch.pk, evidence, ['CORRECTION'])
    row = DeathCorrectionRequest.objects.create(**metadata(actor), fact=fact, affiliation_id=rule.afiliacion_id,
        kind=values['kind'], resource_version=fact.version, proposed_changes=json_data(changes),
        evidence_ids=json_data(evidence), reason=values['motivo'], no_evidence_reason=values.get('sin_evidencia_motivo', ''))
    result = request_data(row)
    operation = confirm_operation(actor, ranch, kind, values, fingerprint, row, result)
    audit_snapshot(row, 'CREATE', actor, ranch, operation, request_id, result, motivo=row.reason)
    return result


@transaction.atomic
def decide_request(actor, ranch_id, row_id, values, request_id, *, cancel=False, expected_association_id=None):
    from apps.reproduction.duplicates import authorize
    kind = 'DEATH_REQUEST_CANCEL' if cancel else 'DEATH_REQUEST_RESOLVE'
    fingerprint, replay = operation_replay(actor, kind, values, str(row_id), ranch_id=ranch_id)
    ranch = lock_ranch(ranch_id)
    row = DeathCorrectionRequest.objects.select_for_update(of=('self',)).select_related('created_by', 'affiliation').filter(
        pk=row_id, fact__stay__ranch=ranch).first()
    if row is None:
        raise NotFound()
    if cancel:
        require_requester(actor, ranch_id)
        if row.created_by_id != actor.pk:
            raise NotFound()
    else:
        affiliation = authorize(actor, ranch_id, capturer_id=row.created_by_id, section=SECTION,
                                expected_association_id=expected_association_id)
        if affiliation is None or affiliation.pk != row.affiliation_id:
            raise NotFound()
    fact = row.fact = _lock_request_fact(ranch, row.fact_id)
    if replay is not None:
        return replay
    if row.status != 'PENDING':
        raise StateConflict()
    if row.version != values['base_version']:
        raise VersionConflict()
    if not cancel and (values['resource_version'] != fact.version
                       or (values['decision'] == 'APPROVE' and row.resource_version != fact.version)):
        raise VersionConflict()
    before = request_data(row)
    row.status = 'CANCELLED' if cancel else ('APPROVED' if values['decision'] == 'APPROVE' else 'REJECTED')
    row.resolved_at, row.resolved_by, row.decision_reason = timezone.now(), actor, values['motivo']
    row.version += 1
    row.updated_by = actor
    row.save()
    resource, trail = None, None
    if row.status == 'APPROVED':
        if requires_institution(fact).afiliacion_id != row.affiliation_id:
            raise StateConflict()
        fact_before = death_data(fact)
        if row.kind == 'DEATH_CORRECTION':
            changes = DeathChanges().run_validation(row.proposed_changes)
            _apply_correction(actor, fact, changes)
        else:
            _apply_annulment(actor, fact, row.reason)
        resource = death_data(fact)
        trail = (fact_before, resource)
    snapshot = request_data(row)
    result = snapshot if cancel else {'request': snapshot, 'resource': resource}
    operation = confirm_operation(actor, ranch, kind, values, fingerprint, row, result)
    if trail is not None:
        audit_snapshot(fact, 'CORRECT' if row.kind == 'DEATH_CORRECTION' else 'ANNUL', actor, ranch, operation, request_id,
                       trail[1], before=trail[0], motivo=values['motivo'])
    audit_snapshot(row, 'CANCEL' if cancel else 'RESOLVE', actor, ranch, operation, request_id, snapshot,
                   before=before, motivo=values['motivo'])
    return result


def institutional_rows(affiliation):
    return DeathCorrectionRequest.objects.filter(affiliation=affiliation).select_related(
        'fact__stay', 'affiliation', 'created_by', 'resolved_by')
