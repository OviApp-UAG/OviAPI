"""Concurrency decisions and domain-backed resolution of offline conflicts.

Only registered editable captures can be replayed here. Protected corrections
continue through their domain-specific review routes and are never overwritten
by assigning a status to an operation envelope.
"""
from copy import deepcopy

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PermissionCode as P, Scope, ScopeKind, evaluate_access
from apps.accounts.credentials import DatabaseAccreditationReader
from apps.accounts.serializers import NameField, StrictSerializer
from apps.core.domain import UUID4Field, actor_stay, json_data
from apps.core.exceptions import IdempotencyConflict, StateConflict, VersionConflict
from apps.core.versioning import BaseVersionField
from apps.ranches.services import lock_ranch, require_ranch_access
from .models import Operacion
from .services import fingerprint_payload


class CaptureVersionConflict(VersionConflict):
    def __init__(self, conflict):
        self.conflict = conflict
        super().__init__()


def prepare_capture(actor, data):
    """Lock the concrete editable resource, then classify its version history."""
    if data['kind'] != 'CORRAL_ASSIGNMENT':
        return data
    stay = actor_stay(actor, data['ranch_id'], data['resource_id'], P.ANIMAL_CAPTURE,
                      on=data['fecha_efectiva'], lock=True, section='INVENTORY')
    current = stay.animal.version
    base = data['base_version']
    if base == current:
        return data
    detail = {'base_version': base, 'current_version': current,
              'conflicting_fields': ['corral_id'],
              'current_values': {'corral_id': str(stay.corral_id) if stay.corral_id else None},
              'proposed_values': {'corral_id': data['payload']['corral_id']},
              'reason': 'FUTURE_BASE_VERSION' if base > current else 'OVERLAPPING_FIELDS'}
    if base > current:
        raise CaptureVersionConflict(detail)
    # Every intervening version must be explained by an immutable audit entry.
    # Unknown history is a conflict; absence of evidence is not a disjoint edit.
    from apps.auditing.models import Auditoria
    history = list(Auditoria.objects.filter(scope=f'ranch:{data["ranch_id"]}',
        resource_type='Animal', resource_id=data['resource_id'],
        after_version__gt=base, after_version__lte=current).order_by('after_version'))
    covered = {row.after_version for row in history}
    if len(covered) != current - base:
        detail['reason'] = 'INCOMPLETE_VERSION_HISTORY'
        raise CaptureVersionConflict(detail)
    for row in history:
        protected = row.action in {'CORRECT', 'ANNUL', 'CLOSE', 'REVOKE', 'WITHDRAW'}
        fields = {change.get('field') for change in row.changes
                  if change.get('changed') or change.get('before') != change.get('after')}
        if protected or fields.intersection({'corral', 'corral_id', 'stay', 'estancia'}):
            detail['reason'] = 'PROTECTED_EVENT' if protected else 'OVERLAPPING_FIELDS'
            raise CaptureVersionConflict(detail)
    # Rebase only the execution copy. The submitted identity/base version stay
    # durable and the domain service still revalidates status and business rules.
    execution = deepcopy(data)
    execution['base_version'] = current
    if 'base_version' in execution['payload']:
        execution['payload']['base_version'] = current
    return execution


READ_PERMISSION = {
    'CORRAL_ASSIGNMENT': (P.ANIMAL_READ, 'INVENTORY'),
    'WEIGHT_CREATE': (P.MEASUREMENT_READ, 'INVENTORY'),
    'BIRTH_CREATE': (P.BIRTH_READ, 'BIRTHS'),
    'BIRTH_REVIEW': (P.BIRTH_READ, 'BIRTHS'),
    'TREATMENT_CREATE': (P.HEALTH_READ, 'HEALTH'),
    'TREATMENT_BATCH_CREATE': (P.HEALTH_READ, 'HEALTH'),
    'REPRODUCTIVE_ASSESSMENT': (P.REPRODUCTION_READ, 'REPRODUCTION'),
    'FORMULA_EVALUATE': (P.NUTRITION_READ, 'NUTRITION'),
    'DIET_ASSIGNMENT_CREATE': (P.NUTRITION_READ, 'NUTRITION'),
    'FINANCIAL_ENTRY_CREATE': (P.FINANCE_VIEW, 'FINANCE'),
    'ANIMAL_ISOLATION': (P.ISOLATION_READ, 'INVENTORY'),
    'ANIMAL_REINTEGRATION': (P.ISOLATION_READ, 'INVENTORY'),
    'ANIMAL_PURCHASE': (P.ANIMAL_READ, 'INVENTORY'),
    'WEANING_CREATE': (P.ANIMAL_READ, 'INVENTORY'),
    'ANIMAL_DEATH': (P.ANIMAL_READ, 'INVENTORY'),
    'ANIMAL_MISSING': (P.ANIMAL_READ, 'INVENTORY'),
}


def may_read(request, operation):
    permission, section = READ_PERMISSION.get(operation.kind, (None, None))
    if permission is None:
        return False
    return evaluate_access(request.user, Scope(ScopeKind.RANCH, operation.ranch_id),
        permission, section=section, session=request.acting_session,
        accreditation_reader=DatabaseAccreditationReader()).allowed


def conflict_data(operation):
    value = operation.response_data or {}
    return {'conflict_id': str(operation.pk), 'operation_id': str(operation.operation_id), 'version': operation.version,
            'kind': operation.kind, 'ranch_id': str(operation.ranch_id),
            'resource_id': str(operation.resource_id) if operation.resource_id else None,
            'received_at': operation.received_at, 'conflict': value.get('conflict'),
            'status': operation.status}


class ResolutionInput(StrictSerializer):
    operation_id = UUID4Field()
    base_version = BaseVersionField()
    resource_version = BaseVersionField(required=False)
    action = serializers.ChoiceField(choices=('KEEP_CURRENT', 'ACCEPT_PROPOSED', 'MERGE_FIELDS'))
    reason = NameField(min_length=10, max_length=1000)
    fields = serializers.DictField(required=False)

    def validate(self, values):
        if values['action'] != 'KEEP_CURRENT' and 'resource_version' not in values:
            raise ValidationError({'resource_version': 'Indica la versión actual del recurso revisado.'})
        if (values['action'] == 'MERGE_FIELDS') != ('fields' in values):
            raise ValidationError({'fields': 'Los campos se envían solamente en MERGE_FIELDS.'})
        return values


def require_resolver(request, operation):
    if operation.kind == 'CORRAL_ASSIGNMENT':
        return require_ranch_access(request.user, operation.ranch_id, P.ANIMAL_EDIT_DIRECT, owner=True)
    # Generic endpoint cannot bypass institutional or professional authority.
    # Rejection is available to the relevant authority; acceptance must use the
    # concrete protected-domain workflow.
    if operation.kind.startswith('TREATMENT'):
        permission, section = P.HEALTH_VALIDATE_CLINICAL, 'HEALTH'
    elif operation.kind.startswith('FINANCIAL'):
        return require_ranch_access(request.user, operation.ranch_id, P.FINANCE_AUTHORIZE, owner=True)
    else:
        from apps.reproduction.duplicates import authorize
        return authorize(request.user, operation.ranch_id, capturer_id=operation.author_id,
                         section=READ_PERMISSION.get(operation.kind, (None, 'INVENTORY'))[1])
    decision = evaluate_access(request.user, Scope(ScopeKind.RANCH, operation.ranch_id),
        permission, section=section, session=request.acting_session,
        accreditation_reader=DatabaseAccreditationReader())
    if not decision.allowed:
        raise PermissionDenied()
    return decision


@transaction.atomic
def resolve_conflict(request, original_id, values):
    from apps.accounts.services import _advisory_lock
    from apps.auditing.services import ambito_rancho, registrar_auditoria
    from apps.ranches.services import metadata
    from .dispatch import apply_capture

    candidates = Operacion.objects.filter(Q(pk=original_id) | Q(operation_id=original_id))
    visible = [candidate for candidate in candidates if may_read(request, candidate)]
    operation = next((candidate for candidate in visible if candidate.pk == original_id), None)
    if operation is None and len(visible) == 1:
        operation = visible[0]
    if operation is None:
        if len(visible) > 1:
            raise StateConflict()
        raise NotFound()
    _advisory_lock('business-operation', f'{request.user.pk}:{values["operation_id"]}')
    ranch = lock_ranch(operation.ranch_id)
    operation = Operacion.objects.select_for_update().get(pk=operation.pk)
    if not may_read(request, operation):
        raise NotFound()
    require_resolver(request, operation)
    fingerprint = fingerprint_payload({'kind': 'SYNC_CONFLICT_RESOLVE', 'target': str(operation.pk),
                                       'data': {key: value for key, value in values.items() if key != 'operation_id'}})
    old = Operacion.objects.filter(author=request.user, operation_id=values['operation_id']).first()
    if old is not None:
        marker = (old.response_data or {}).get('_resolution_fingerprint')
        if marker != fingerprint:
            raise IdempotencyConflict()
        return (old.response_data or {})['resolution_result']
    if operation.status != 'CONFLICT':
        raise StateConflict()
    if operation.version != values['base_version']:
        raise VersionConflict()
    before_version = operation.version
    action = values['action']
    review = (operation.response_data or {}).get('review_data') or {}
    resolution_operation = None
    if action == 'KEEP_CURRENT':
        operation.status = 'REJECTED'
        operation.safe_error = {'code': 'VALIDATION_ERROR', 'http_status': 400, 'details': []}
    else:
        if review.get('kind') != 'CORRAL_ASSIGNMENT':
            raise ValidationError({'action': 'Este hecho protegido se resuelve mediante su trámite de dominio.'})
        proposed = deepcopy(review.get('payload') or {})
        if action == 'MERGE_FIELDS':
            if set(values['fields']) != {'corral_id'}:
                raise ValidationError({'fields': 'La asignación admite únicamente corral_id.'})
            proposed.update(values['fields'])
        execution = {'operation_id': values['operation_id'], 'authorization_id': operation.offline_authorization_id,
                     'device_id': request.auth.device_id, 'ranch_id': operation.ranch_id,
                     'kind': 'CORRAL_ASSIGNMENT', 'resource_id': operation.resource_id,
                     'base_version': values['resource_version'],
                     'fecha_efectiva': review['fecha_efectiva'], 'capture_context': {}, 'payload': proposed}
        proposed.pop('base_version', None)
        # Validate against the same command schema, then execute under the
        # resolver's authority with its own durable operation identity.
        from .inputs import OperationsInput
        serialized = OperationsInput(data=json_data(execution))
        serialized.is_valid(raise_exception=True)
        body, _ = apply_capture(request, serialized.validated_data)
        resolution_operation = Operacion.objects.get(author=request.user, operation_id=values['operation_id'])
        operation.status = resolution_operation.status
        operation.resource_id = resolution_operation.resource_id
        operation.resource_version = resolution_operation.resource_version
        operation.response_data = {'review_data': review, 'result': body}
        operation.safe_error = None
    operation.version += 1
    result = {'operation_id': str(operation.operation_id), 'status': operation.status,
              'version': operation.version, 'resource_id': str(operation.resource_id) if operation.resource_id else None,
              'resource_version': operation.resource_version,
              'resolution': {'operation_id': str(values['operation_id']), 'action': action,
                             'reason': values['reason'], 'resolved_at': timezone.now().isoformat()}}
    response = dict(operation.response_data or {})
    response.update({'status': operation.status, 'resolution': result['resolution']})
    operation.response_data = json_data(response)
    operation.save(update_fields=('status', 'version', 'resource_id', 'resource_version', 'response_data', 'safe_error', 'updated_at'))
    if resolution_operation is None:
        resolution_operation = Operacion.objects.create(**metadata(request.user), author=request.user,
            operation_id=values['operation_id'], device_id=request.auth.device_id, ranch=ranch,
            kind='SYNC_CONFLICT_RESOLVE', normalized_fingerprint=fingerprint, status='CONFIRMED',
            received_at=timezone.now(), resource_id=operation.pk, resource_version=operation.version,
            response_data={})
    # Internal replay markers are excluded from public business receipts.
    resolution_response = dict(resolution_operation.response_data or {})
    resolution_response.update({'_resolution_fingerprint': fingerprint, 'resolution_result': result})
    resolution_operation.response_data = json_data(resolution_response)
    if resolution_operation.author_id == operation.author_id:
        resolution_operation.queue_links = {'supersedes_operation_id': str(operation.operation_id)}
    resolution_operation.save(update_fields=('response_data', 'queue_links', 'updated_at'))
    registrar_auditoria(ambito=ambito_rancho(ranch), recurso=operation, accion='RESOLVE', actor=request.user,
        operacion=resolution_operation, motivo=values['reason'], antes={'status': 'CONFLICT'},
        despues={'status': operation.status, 'action': action}, version_antes=before_version,
        version_despues=operation.version, resolution_id=values['operation_id'])
    return result
