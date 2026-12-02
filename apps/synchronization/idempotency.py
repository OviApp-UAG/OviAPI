"""Business identities shared by online writes and offline delivery."""
from .services import fingerprint_payload


ONLINE_KINDS = {
    'ISOLATION_CREATE': 'ANIMAL_ISOLATION',
    'REINTEGRATION_CREATE': 'ANIMAL_REINTEGRATION',
    'ANIMAL_CREATE': 'ANIMAL_PURCHASE',
    'TREATMENT_CREATE': 'TREATMENT_CREATE',
    'WEIGHT_CREATE': 'WEIGHT_CREATE',
    'BIRTH_CREATE': 'BIRTH_CREATE',
    'TREATMENT_BATCH_CREATE': 'TREATMENT_BATCH_CREATE',
    'WEANING_CREATE': 'WEANING_CREATE',
    'CORRAL_ASSIGNMENT': 'CORRAL_ASSIGNMENT',
    'DEATH_CREATE': 'ANIMAL_DEATH',
    'MISSING_REPORT_CREATE': 'ANIMAL_MISSING',
    'FINANCIAL_ENTRY_CREATE': 'FINANCIAL_ENTRY_CREATE',
}


def parsed_payload(data):
    from .inputs import KIND_INPUT
    schema = KIND_INPUT[data['kind']][0]
    payload = dict(data['payload'])
    if 'operation_id' in schema().fields:
        payload['operation_id'] = str(data['operation_id'])
    if 'base_version' in schema().fields:
        payload['base_version'] = data['base_version']
    parsed = schema(data=payload)
    parsed.is_valid(raise_exception=True)
    return {key: value for key, value in parsed.validated_data.items() if key != 'operation_id'}


def sync_identity(data):
    from apps.core.domain import json_data
    values = parsed_payload(data)
    kind = ONLINE_KINDS[data['kind']]
    if kind == 'BIRTH_CREATE':
        # The birth HTTP service also retains its normalized request fields.
        intent = json_data(values)
    else:
        from .inputs import RANCH_KINDS
        target = data['ranch_id'] if data['kind'] in RANCH_KINDS else data['resource_id']
        intent = {'kind': kind, 'scope': str(target), 'data': values}
    if data.get('declared_evidence'):
        intent = {'capture': intent, 'declared_evidence': data['declared_evidence']}
    return kind, fingerprint_payload(intent)


def matches_sync_operation(operation, data):
    from .queue_links import queue_links
    if operation.queue_links != queue_links(data):
        return False
    if operation.declared_evidence != data.get('declared_evidence', []):
        return False
    if operation.ranch_id != data['ranch_id'] or operation.base_version != data['base_version']:
        return False
    kind, fingerprint = sync_identity(data)
    if operation.kind in (kind, 'BIRTH_REVIEW') and operation.normalized_fingerprint == fingerprint:
        return True
    # Compatibility with receipts written before business fingerprints were shared.
    if operation.offline_authorization_id:
        saved = (operation.response_data or {}).get('review_data')
        if saved and saved.get('kind') in ONLINE_KINDS:
            previous = {**data, **saved, 'ranch_id': operation.ranch_id,
                        'base_version': operation.base_version}
            return sync_identity(previous) == (kind, fingerprint)
    if kind == 'BIRTH_CREATE' and operation.kind == kind:
        # Older online births hashed their derived domain payload. Reconstruct it
        # with the same builder, without requiring today's membership of the author.
        from django.contrib.auth import get_user_model
        from apps.reproduction.births import birth_payload
        from apps.reproduction.services import _normalized_birth_payload
        User = get_user_model()
        values = parsed_payload(data)
        def person(public_id):
            return User.objects.get(public_id=public_id)
        try:
            payload = birth_payload(operation.ranch, values, person(values['responsable_id']),
                evidence_pending=not bool(values.get('evidence_ids')),
                resolve_person=person, validate_catalogs=False)
        except User.DoesNotExist:
            return False
        intent = {'payload': _normalized_birth_payload(payload),
                  'mother_id': str(data['resource_id']), 'ranch_id': str(data['ranch_id'])}
        if values.get('reservation_id'):
            intent['reservation_id'] = str(values['reservation_id'])
        return operation.normalized_fingerprint == fingerprint_payload(intent)
    return False


def receipt_status(operation):
    if operation.kind == 'BIRTH_REVIEW':
        from apps.reproduction.births import receipt_for
        status = receipt_for(operation)['status']
        if status in ('CONFIRMED', 'EVIDENCE_PENDING') and operation.declared_evidence:
            from .evidence_manifest import pending_declared_evidence
            return 'EVIDENCE_PENDING' if pending_declared_evidence(operation) else 'CONFIRMED'
        return status
    if operation.status == 'RECEIVED':
        return 'EVIDENCE_PENDING' if operation.kind == 'FILE_UPLOAD' else 'UNDER_REVIEW'
    if operation.status in ('CONFIRMED', 'EVIDENCE_PENDING'):
        pending = business_evidence_pending(operation)
        if pending:
            return 'EVIDENCE_PENDING'
        if operation.status == 'EVIDENCE_PENDING' and operation.kind in ('ANIMAL_PURCHASE', 'BIRTH_CREATE'):
            return 'CONFIRMED'
    return operation.status


def business_evidence_pending(operation):
    """Read actual unresolved evidence, never a client assertion of uploaded IDs."""
    if operation.resource_id is None or operation.status not in ('CONFIRMED', 'EVIDENCE_PENDING'):
        return []
    if operation.declared_evidence:
        from .evidence_manifest import pending_declared_evidence
        return pending_declared_evidence(operation)
    from django.db.models import Q
    from apps.animals.models import Animal
    if operation.kind == 'ANIMAL_PURCHASE':
        animals = Animal.objects.filter(pk=operation.resource_id)
    elif operation.kind in ('BIRTH_CREATE', 'BIRTH_REVIEW'):
        from apps.reproduction.births import offspring_without_birth_evidence, receipt_for
        birth_id = (receipt_for(operation)['resource_id'] if operation.kind == 'BIRTH_REVIEW'
                    else operation.resource_id)
        unresolved = offspring_without_birth_evidence([birth_id]).order_by('animal_id')
        return [{'resource_type': 'Animal', 'resource_id': str(pk), 'field': 'evidence_ids'}
                for pk in unresolved.values_list('animal_id', flat=True)]
    else:
        return []
    unresolved = animals.filter(Q(registry_status='EVIDENCE_PENDING') |
        Q(faltantes__field='evidence_ids', faltantes__status='PENDING')).distinct()
    return [{'resource_type': 'Animal', 'resource_id': str(pk), 'field': 'evidence_ids'}
            for pk in unresolved.order_by('pk').values_list('pk', flat=True)]


def delivery_status(operation):
    status = receipt_status(operation)
    if operation.safe_error and status in ('CONFLICT', 'REJECTED'):
        from apps.core.exceptions import ERRORS
        return operation.safe_error.get('http_status', ERRORS[operation.safe_error['code']][0])
    if status in ('CONFLICT', 'REJECTED'):
        return 409 if status == 'CONFLICT' else 400
    if status == 'UNDER_REVIEW':
        return 202
    if status in ('CONFIRMED', 'EVIDENCE_PENDING'):
        return 200 if operation.kind == 'CORRAL_ASSIGNMENT' else 201
    return 202


def minimal_receipt(operation):
    from apps.accounts.serializers import instant
    from apps.core.exceptions import ERRORS
    status = receipt_status(operation)
    receipt = {'operation_id': str(operation.operation_id), 'status': status,
            'received_at': instant(operation.received_at),
            'resource_id': None, 'resource_version': None,
            'requires_review': status == 'UNDER_REVIEW'}
    if status in ('CONFLICT', 'REJECTED'):
        saved = operation.safe_error or {}
        code = saved.get('code', 'VERSION_CONFLICT' if status == 'CONFLICT' else 'VALIDATION_ERROR')
        receipt['error'] = {'code': code, 'message': ERRORS[code][1], 'details': []}
    return receipt


def public_receipt(operation, actor, session=None):
    from apps.accounts.access_policy import PermissionCode as P, Scope, ScopeKind, evaluate_access
    from apps.accounts.credentials import DatabaseAccreditationReader
    from .conflicts import READ_PERMISSION
    from .restricted import delivery_is_restricted, minimal_restricted_receipt
    if delivery_is_restricted(operation):
        return minimal_restricted_receipt(operation)
    receipt = minimal_receipt(operation)
    if operation.kind == 'FILE_UPLOAD' and operation.status == 'CONFIRMED':
        from rest_framework.exceptions import NotFound, PermissionDenied
        from apps.storage.services import consultar_archivo
        try:
            consultar_archivo(actor, operation.resource_id)
        except (NotFound, PermissionDenied):
            return receipt
        receipt.update(resource_id=str(operation.resource_id), resource_version=operation.resource_version)
        return receipt
    read, section = READ_PERMISSION.get(operation.kind, (None, None))
    if read is None or not evaluate_access(actor, Scope(ScopeKind.RANCH, operation.ranch_id), read,
            session=session, section=section, accreditation_reader=DatabaseAccreditationReader()).allowed:
        return receipt
    if operation.safe_error and 'error' in receipt:
        receipt['error']['details'] = operation.safe_error.get('details', [])
    if receipt['status'] in ('CONFIRMED', 'EVIDENCE_PENDING'):
        receipt['resource_id'] = str(operation.resource_id) if operation.resource_id else None
        receipt['resource_version'] = operation.resource_version
        if operation.kind == 'BIRTH_REVIEW':
            from apps.reproduction.births import receipt_for
            resolved = receipt_for(operation)
            receipt['resource_id'] = resolved['resource_id']
            receipt['resource_version'] = resolved['resource_version']
        if operation.kind in ('BIRTH_CREATE', 'BIRTH_REVIEW') and evaluate_access(
                actor, Scope(ScopeKind.RANCH, operation.ranch_id), P.ANIMAL_READ, session=session,
                section='IDENTIFICATION', accreditation_reader=DatabaseAccreditationReader()).allowed:
            client_refs = (operation.response_data or {}).get('client_refs')
            if client_refs:
                receipt['client_refs'] = client_refs
    return receipt


class PendingReplay(dict):
    """A durable result; replaying it never applies another business fact."""

    def __init__(self, operation):
        self.operation = operation
        super().__init__(minimal_receipt(operation))


def pending_online_replay(operation, kind, target, values):
    """Return a minimal pending receipt, including legacy sync envelopes."""
    from apps.core.exceptions import IdempotencyConflict
    registered = next((key for key, value in ONLINE_KINDS.items() if value == kind), None)
    if registered is None or not operation.offline_authorization_id:
        return None
    payload = {key: value for key, value in values.items() if key != 'operation_id'}
    from apps.core.domain import json_data
    data = {'operation_id': values['operation_id'], 'ranch_id': operation.ranch_id,
            'kind': registered, 'base_version': values.get('base_version'),
            'resource_id': None if registered in ('ANIMAL_CREATE', 'WEANING_CREATE', 'TREATMENT_BATCH_CREATE', 'FINANCIAL_ENTRY_CREATE') else target,
            'payload': json_data(payload), 'declared_evidence': operation.declared_evidence,
            **operation.queue_links}
    if not matches_sync_operation(operation, data):
        raise IdempotencyConflict()
    return PendingReplay(operation)
