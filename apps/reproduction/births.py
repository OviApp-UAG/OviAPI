from apps.associations.services import q_viva
from django.utils import timezone
from django.db import transaction
from django.db.models import Q
from rest_framework.exceptions import ValidationError
from apps.accounts.access_policy import PermissionCode
from apps.accounts.services import _advisory_lock
from apps.core.domain import actor_stay, metadata, json_data, ranch_today, require_responsible, evidence_for
from apps.core.exceptions import IdempotencyConflict
from apps.ranches.services import lock_ranch, confirm_operation, audit_snapshot
from apps.synchronization.models import Operacion
from apps.synchronization.services import fingerprint_payload
from apps.associations.models import Afiliacion
from apps.reproduction.models import Parto
from .services import create_birth_atomic, BirthDomainError
from .reservation_models import BirthReview


def birth_payload(ranch, values, responsible, *, evidence_pending, resolve_person, validate_catalogs=True):
    offspring = []
    for child in values['crias']:
        from apps.animals.registration import check_catalogs
        if validate_catalogs:
            check_catalogs(child)
        missing = []
        for item in child.get('faltantes', []):
            person = resolve_person(item['responsable_id'])
            missing.append({**item, 'responsable_id': person.pk})
        offspring.append({'client_ref': str(child['client_ref']), 'folio': child['folio'],
            'sex': child['sexo'], 'breed_code': child['raza_codigo'], 'color_code': child['color_codigo'],
            'birth_condition': child['condicion_nacimiento'], 'birth_weight': child.get('peso_nacimiento_kg'),
            'father': child['padre'], 'faltantes': missing})
    payload = {'effective_date': values['fecha_efectiva'], 'effective_time': values.get('hora_efectiva'),
        'pregnancy_id': values.get('gestacion_id'), 'responsible': responsible, 'custodian': ranch.official_owner,
        'offspring': offspring, 'evidence_pending': evidence_pending,
        'extra_count_confirmed': values.get('cantidad_extra_confirmada', False),
        'reason': values.get('motivo') or values.get('motivo_sin_gestacion') or values.get('motivo_historico') or ''}
    payload['request_fields'] = json_data({k: v for k, v in values.items() if k != 'operation_id'})
    return payload


@transaction.atomic
def submit(actor, ranch_id, values, device_id, request_id):
    _advisory_lock('business-operation', f'{actor.pk}:{values["operation_id"]}')
    _advisory_lock('birth-submit', f'{actor.pk}:{values["operation_id"]}')
    ranch = lock_ranch(ranch_id)
    _advisory_lock('parentage-graph', 'global')
    stay = actor_stay(actor, ranch_id, values['madre_id'], PermissionCode.BIRTH_CAPTURE, on=values['fecha_efectiva'], lock=True, section='BIRTHS')
    if stay.animal.sex != 'FEMALE' or values['fecha_efectiva'] > ranch_today(ranch):
        raise ValidationError({'madre_id': 'La madre o la fecha no corresponde al parto.'})
    responsible = require_responsible(ranch_id, values['responsable_id'])
    files = evidence_for(ranch_id, values.get('evidence_ids', []), ['BIRTH'])
    normalized = json_data({k: v for k, v in values.items() if k != 'operation_id'})
    fingerprint = fingerprint_payload(normalized)
    previous = Operacion.objects.filter(author=actor, operation_id=values['operation_id']).first()
    if previous is not None:
        from apps.synchronization.idempotency import pending_online_replay
        if str(previous.ranch_id) != str(ranch_id):
            raise IdempotencyConflict()
        pending = pending_online_replay(previous, 'BIRTH_CREATE', values['madre_id'], values)
        if pending is not None:
            return pending, 202
    if previous is not None and previous.kind == 'BIRTH_REVIEW':
        if previous.normalized_fingerprint != fingerprint:
            raise IdempotencyConflict()
        return previous.response_data, 202
    today = ranch_today(ranch)
    affiliated = Afiliacion.objects.filter(ranch=ranch).filter(q_viva(timezone.now())).exists()
    reason = None
    if Parto.objects.filter(mother=stay.animal, ranch=ranch, effective_date=values['fecha_efectiva']).exclude(status='ANNULLED').exists() and previous is None:
        reason = 'POSSIBLE_DUPLICATE'
    if affiliated and (values['fecha_efectiva'].replace(day=1) != today.replace(day=1) or not values.get('gestacion_id')):
        reason = 'INSTITUTIONAL_REVIEW'
    if reason and previous is None:
        if values.get('reservation_id'):
            from .reservations import consume_for_birth
            consume_for_birth(actor, ranch_id, stay.animal_id, values['reservation_id'], device_id)
        review = BirthReview.objects.create(**metadata(actor), ranch=ranch, mother=stay.animal, reason=reason, payload=normalized)
        body = {'id': str(review.pk), 'version': review.version, 'status': 'UNDER_REVIEW', 'motivo_revision': reason}
        op = confirm_operation(actor, ranch, 'BIRTH_REVIEW', values, fingerprint, review, body)
        op.status = 'UNDER_REVIEW'
        op.save(update_fields=['status'])
        audit_snapshot(review, 'CREATE', actor, ranch, op, request_id, {'status': review.status, 'reason': reason})
        return body, 202
    payload = birth_payload(ranch, values, responsible, evidence_pending=not bool(files),
        resolve_person=lambda public_id: require_responsible(ranch_id, public_id))
    try:
        birth_id, version, op = create_birth_atomic(author=actor, device_id=device_id, ranch=ranch, mother=stay.animal,
            payload=payload, operation_id=values['operation_id'], reservation_id=values.get('reservation_id'),
            request_fingerprint=fingerprint)
    except BirthDomainError as exc:
        from apps.core.exceptions import AnimalFolioConflict, StateConflict
        if exc.code == 'ANIMAL_FOLIO_CONFLICT':
            raise AnimalFolioConflict() from exc
        if exc.code == 'IDEMPOTENCY_CONFLICT':
            raise IdempotencyConflict() from exc
        if exc.code == 'STATE_CONFLICT':
            raise StateConflict() from exc
        from apps.core.domain import domain_error
        domain_error(exc)
    birth = Parto.objects.get(pk=birth_id)
    for child in birth.crias.select_related('animal'):
        child.animal.evidence.add(*files)
    body = {'id': str(birth_id), 'version': version, 'status': birth.status,
            'crias': [{'client_ref': str(c.client_ref), 'animal_id': str(c.animal_id)} for c in birth.crias.all()]}
    return body, 201
