"""Adjudicación del sobre conservado. El autor del hecho y la autoridad que lo admite son distintos."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PermissionCode as P
from apps.accounts.serializers import NameField, StrictSerializer
from apps.accounts.services import _advisory_lock
from apps.auditing.services import ambito_rancho, registrar_auditoria
from apps.core.domain import UUID4Field, json_data, require_access
from apps.core.exceptions import GlobalSuspensionRequiresSupport, IdempotencyConflict, StateConflict, VersionConflict
from apps.core.versioning import BaseVersionField
from apps.ranches.models import Vinculo
from apps.ranches.services import audit_snapshot, confirm_operation, lock_ranch, require_ranch_access
from .conflicts import READ_PERMISSION, prepare_capture
from .dispatch import domain_capture
from .idempotency import ONLINE_KINDS, business_evidence_pending, parsed_payload
from .inputs import KIND_INPUT, OperationsInput, ZonedDateTimeField
from .models import Operacion
from .queue_links import dependency_rejected
from .restricted import lock_delivery_identity
from .services import fingerprint_payload
from .validation import capture_interval, check_historical_cutoffs, crosses_birth_cutoff, historical_cutoff, validate_references


class ReviewDecision(StrictSerializer):
    operation_id = UUID4Field()
    base_version = BaseVersionField()
    decision = serializers.ChoiceField(choices=('ADMIT', 'REJECT'))
    reason = NameField(min_length=10, max_length=1000)
    verified_capture_at = ZonedDateTimeField(required=False)


def require_reviewer(actor, ranch_id, kind):
    permission, section = READ_PERMISSION[ONLINE_KINDS[kind]]
    require_access(actor, ranch_id, permission, section=section)
    if kind.startswith('TREATMENT'):
        try:
            require_access(actor, ranch_id, P.HEALTH_VALIDATE_CLINICAL, section=section, professional=True)
        except (PermissionDenied, NotFound):
            require_ranch_access(actor, ranch_id, P.ANIMAL_EDIT_DIRECT, owner=True)
    elif kind == 'FINANCIAL_ENTRY_CREATE':
        require_ranch_access(actor, ranch_id, P.FINANCE_AUTHORIZE, owner=True)
    else:
        require_ranch_access(actor, ranch_id, P.ANIMAL_EDIT_DIRECT, owner=True)
    require_access(actor, ranch_id, KIND_INPUT[kind][1], section=section)


def review_summary(operation):
    saved = operation.response_data['review_data']
    return {'review_id': str(operation.pk), 'operation_id': str(operation.operation_id),
            'kind': saved['kind'], 'version': operation.version, 'status': operation.status,
            'author_id': str(operation.author.public_id), 'received_at': operation.received_at,
            'fecha_efectiva': saved['fecha_efectiva'], 'capture_context': saved.get('capture_context'),
            'payload': saved['payload'], 'resource_id': saved.get('resource_id')}


def historical_responsible(operation, captured):
    """Historical attribution only. No permission or session is constructed for the named person."""
    def resolve(ranch_id, public_id):
        if ranch_id != operation.ranch_id:
            raise PermissionDenied()
        if str(public_id) == str(operation.author.public_id):
            return operation.author
        link = Vinculo.objects.select_related('user').filter(
            ranch_id=ranch_id, scope_type='RANCH', user__public_id=public_id, valid_from__lte=captured
            ).filter(Q(valid_until__gt=captured) | Q(status='ACTIVE', valid_until__isnull=True)).first()
        if link is None:
            raise ValidationError({'responsable_id': 'La persona no pertenecía al rancho al capturar.'})
        return link.user
    return resolve


def reviewed_instant(operation, data, values, reviewer):
    auth = operation.offline_authorization
    snapshot = auth.context_snapshot.get(str(operation.ranch_id), {})
    _, permission, section = KIND_INPUT[data['kind']]
    if (auth.user_id != operation.author_id or auth.device_id != operation.device_id
            or auth.session.user_id != operation.author_id or auth.session.device_id != operation.device_id
            or permission.value not in auth.effective_permissions.get(str(operation.ranch_id), ())
            or section not in snapshot.get('sections', ())):
        raise PermissionDenied()
    cutoff = historical_cutoff(auth, operation.ranch_id, require_history=True)
    interval = capture_interval(auth, data['capture_context'])
    check_historical_cutoffs(auth, operation.ranch_id, interval)
    verified = values.get('verified_capture_at')
    bounded = interval and interval[1] - interval[0] <= timedelta(minutes=10)
    if (bounded and auth.issued_at <= interval[0] and interval[1] < cutoff and interval[1] <= operation.received_at
            and not crosses_birth_cutoff(data['kind'], operation.ranch, interval)):
        if verified is None:
            verified = interval[0] + (interval[1] - interval[0]) / 2
    elif verified is None or reviewer.pk == operation.author_id:
        raise ValidationError({'verified_capture_at': 'Una autoridad independiente debe contrastar la captura y documentar su fundamento.'})
    if (verified < auth.issued_at or verified >= cutoff or verified > operation.received_at
            or (bounded and not interval[0] <= verified <= interval[1])):
        raise ValidationError({'verified_capture_at': 'El instante no corresponde al período autorizado.'})
    day = verified.astimezone(ZoneInfo(operation.ranch.timezone)).date()
    payload = data['payload']
    if (data['fecha_efectiva'] > day or any(date.fromisoformat(payload[key]) > day
            for key in ('fecha_peso', 'fecha_pago', 'fecha_estimacion') if payload.get(key))):
        raise ValidationError({'fecha_efectiva': 'El hecho no podía haber ocurrido al capturar.'})
    if payload.get('hora_efectiva'):
        try:
            effective = datetime.combine(data['fecha_efectiva'], time.fromisoformat(payload['hora_efectiva']))
        except ValueError:
            raise ValidationError({'hora_efectiva': 'La hora no es válida.'}) from None
        if timezone.is_naive(effective) or effective > verified:
            raise ValidationError({'hora_efectiva': 'La hora debe incluir zona y preceder a la captura.'})
    return verified


def admit(request, operation, saved, values):
    serializer = OperationsInput(data={**saved, 'operation_id': str(operation.operation_id),
        'authorization_id': str(operation.offline_authorization_id), 'device_id': str(operation.device_id),
        'base_version': operation.base_version, 'capture_context': saved.get('capture_context', {}),
        'declared_evidence': operation.declared_evidence, **operation.queue_links})
    serializer.is_valid(raise_exception=True)
    data = serializer.validated_data
    captured = reviewed_instant(operation, data, values, request.user)
    if operation.queue_links and dependency_rejected(operation.author, operation.ranch_id, operation.queue_links):
        raise StateConflict()
    validate_references(data, operation.offline_authorization)
    data = prepare_capture(request.user, data)
    payload = {**parsed_payload(data), 'operation_id': operation.operation_id}
    resolve_person = historical_responsible(operation, captured)
    request_id = getattr(request, 'request_id', None)
    if data['kind'] == 'BIRTH_CREATE':
        from apps.reproduction.births import process_birth
        body, status, _ = process_birth(operation.author, operation.ranch, payload, operation.device_id, request_id,
            authority=request.user, resolve_responsible=resolve_person, pending_operation=operation, captured_at=captured)
        operation.refresh_from_db()
        operation.status = 'UNDER_REVIEW' if status == 202 else 'CONFIRMED'
    else:
        created = domain_capture(data['kind'], operation.author, operation.ranch, data['resource_id'],
            payload, request_id, authority=request.user, resolve_responsible=resolve_person)
        resource, body = created[:2]
        operation.status, operation.resource_id, operation.resource_version = 'CONFIRMED', resource.pk, resource.version
        audit = created[2] if len(created) == 3 else {}
        audit_snapshot(audit.get('resource', resource), audit.get('action', 'CREATE'), operation.author,
            operation.ranch, operation, request_id, audit.get('after', body),
            before=audit.get('before'), motivo=payload.get('motivo', ''))
    operation.reviewed_capture_at = captured
    operation.capture_contrastada_at = captured
    operation.pending_evidence = business_evidence_pending(operation)
    if operation.status == 'CONFIRMED' and operation.pending_evidence:
        operation.status = 'EVIDENCE_PENDING'
    return body


@transaction.atomic
def resolve_review(request, review_id, values):
    original = Operacion.objects.filter(pk=review_id, offline_authorization__isnull=False).first()
    saved = (original.response_data or {}).get('review_data') if original else None
    # A later domain-specific birth decision may replace its business response.
    kind = (saved or {}).get('kind') or ('BIRTH_CREATE' if original and original.kind == 'BIRTH_REVIEW' else None)
    if kind not in KIND_INPUT:
        raise NotFound()
    require_reviewer(request.user, original.ranch_id, kind)
    _advisory_lock('business-operation', f'{request.user.pk}:{values["operation_id"]}')
    ranch = lock_ranch(original.ranch_id)
    auth, author = lock_delivery_identity(request, original.offline_authorization_id, original.author_id)
    operation = Operacion.objects.select_for_update().get(pk=review_id)
    operation.offline_authorization = auth
    require_reviewer(request.user, ranch.pk, kind)
    fingerprint = fingerprint_payload({'kind': 'SYNC_CAPTURE_REVIEW', 'target': str(operation.pk),
        'values': {key: value for key, value in values.items() if key != 'operation_id'}})
    previous = Operacion.objects.filter(author=request.user, operation_id=values['operation_id']).first()
    if previous is not None:
        if previous.kind != 'SYNC_CAPTURE_REVIEW' or previous.normalized_fingerprint != fingerprint:
            raise IdempotencyConflict()
        return previous.response_data
    if operation.status != 'UNDER_REVIEW' or operation.kind == 'BIRTH_REVIEW' or operation.reviewed_capture_at:
        raise StateConflict()
    if values['base_version'] != operation.version:
        raise VersionConflict()
    saved = (operation.response_data or {}).get('review_data')
    if not saved or saved.get('kind') != kind:
        raise StateConflict()
    if values['decision'] == 'ADMIT':
        if not author.is_active or author.status != 'ACTIVE':
            raise GlobalSuspensionRequiresSupport()
        body = admit(request, operation, saved, values)
        if operation.status != 'UNDER_REVIEW':
            operation.accepted_at = timezone.now()
        operation.response_data = {**json_data(body), 'review_data': saved}
    else:
        operation.status = 'REJECTED'
        operation.safe_error = {'code': 'VALIDATION_ERROR', 'http_status': 400, 'details': []}
    before = operation.version
    operation.version += 1
    operation.updated_by = request.user
    operation.save(update_fields=['status', 'version', 'resource_id', 'resource_version', 'reviewed_capture_at',
        'capture_contrastada_at', 'accepted_at',
        'pending_evidence', 'safe_error', 'response_data', 'updated_by', 'updated_at'])
    result = json_data({'review_id': operation.pk, 'operation_id': operation.operation_id,
        'decision': values['decision'], 'status': operation.status, 'version': operation.version,
        'reviewed_capture_at': operation.reviewed_capture_at, 'resource_id': operation.resource_id})
    decision = confirm_operation(request.user, ranch, 'SYNC_CAPTURE_REVIEW', values, fingerprint, operation, result)
    registrar_auditoria(ambito=ambito_rancho(ranch), recurso=operation, accion='RESOLVE', actor=request.user,
        operacion=decision, motivo=values['reason'], antes={'status': 'UNDER_REVIEW'},
        despues={'status': operation.status, 'decision': values['decision'], 'captured_at': operation.reviewed_capture_at,
                 'resource_id': operation.resource_id}, version_antes=before, version_despues=operation.version,
        resolution_id=decision.pk, request_id=getattr(request, 'request_id', None))
    return result
