import hashlib
import json
from datetime import timezone as dt_timezone
from uuid import uuid4

from django.db import IntegrityError, models, transaction
from django.utils import timezone
from rest_framework.exceptions import NotAuthenticated, NotFound, PermissionDenied, ValidationError

from apps.accounts.account_lifecycle import disassociate_account
from apps.accounts.models import User
from apps.accounts.services import _advisory_lock
from apps.auditing.services import ambito_cuenta, registrar_auditoria, recurso_de
from apps.core.exceptions import IdempotencyConflict, StateConflict, VersionConflict

from .models import PrivacyRequest, PrivacyTreatmentRecord


def _digest(value):
    return hashlib.sha256(json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(',', ':')).encode()).hexdigest()


def _instant(value):
    return value.astimezone(dt_timezone.utc).isoformat().replace('+00:00', 'Z')


def request_data(row):
    return {
        'id': str(row.id), 'folio': row.folio, 'version': row.version, 'status': row.status,
        'request_type': row.request_type, 'motivo': row.motivo,
        'legal_exception': row.legal_exception, 'legal_exception_ref': row.legal_exception_ref,
        'contact_claim': row.contact_claim, 'contact_claim_verified': row.contact_claim_verified,
        'created_at': _instant(row.created_at), 'verification_digest': row.verification_digest,
        'decision': row.decision or None, 'resolution_motivo': row.resolution_motivo or None,
        'resolved_at': _instant(row.resolved_at) if row.resolved_at else None,
        'resolution_data': row.resolution_data,
    }


def receipt(operation_id, status, received_at, resource_id, version):
    return {
        'operation_id': str(operation_id), 'status': status, 'received_at': _instant(received_at),
        'resource_id': str(resource_id) if resource_id else None, 'resource_version': version,
    }


@transaction.atomic
def create_request(*, requester, values, request_id=None, actor=None):
    actor = actor or requester
    _advisory_lock('privacy-operation', values['operation_id'])
    subjects = User.objects.select_for_update().filter(pk__in={actor.pk, requester.pk}).order_by('pk')
    locked = {user.pk: user for user in subjects}
    requester, actor = locked[requester.pk], locked.get(actor.pk)
    if actor is None or not actor.allows_protected_access:
        raise NotAuthenticated()
    if actor.pk != requester.pk and (not can_govern(actor) or not values.get('verification_reference')):
        raise PermissionDenied()
    material = {key: (str(value) if hasattr(value, 'hex') else value) for key, value in values.items()}
    fingerprint = _digest(material)
    if PrivacyRequest.objects.filter(resolution_operation_id=values['operation_id']).exists():
        raise IdempotencyConflict()
    existing = PrivacyRequest.objects.select_for_update().filter(operation_id=values['operation_id']).first()
    if existing:
        if existing.request_fingerprint != fingerprint or existing.requester_id != requester.pk:
            raise IdempotencyConflict()
        data = request_data(existing)
        return data, receipt(existing.operation_id, 'CONFIRMED', existing.created_at, existing.id, existing.version), False

    now = timezone.now()
    row_id = uuid4()
    folio = f"PR-{now:%Y%m%d}-{row_id.hex[:12].upper()}"
    digest_material = {
        'id': str(row_id), 'folio': folio, 'requester': str(requester.public_id),
        'operation_id': str(values['operation_id']), 'request_type': values['request_type'],
        'motivo': values['motivo'], 'legal_exception': values['legal_exception'],
        'legal_exception_ref': values['legal_exception_ref'], 'contact_claim': values['contact_claim'],
        'created_at': _instant(now),
    }
    try:
        with transaction.atomic():
            row = PrivacyRequest.objects.create(
                id=row_id, folio=folio, requester=requester, submitted_by=actor, operation_id=values['operation_id'],
                request_fingerprint=fingerprint, request_type=values['request_type'], motivo=values['motivo'],
                verification_reference=values.get('verification_reference', ''),
                legal_exception=values['legal_exception'], legal_exception_ref=values['legal_exception_ref'],
                # It remains an unverified declaration and is never used to find or change an account.
                contact_claim=values['contact_claim'], contact_claim_verified=False,
                created_at=now, verification_digest=_digest(digest_material),
            )
    except IntegrityError:
        row = PrivacyRequest.objects.select_for_update().filter(operation_id=values['operation_id']).first()
        if row is None or row.request_fingerprint != fingerprint or row.requester_id != requester.pk:
            raise IdempotencyConflict()
        return request_data(row), receipt(row.operation_id, 'CONFIRMED', row.created_at, row.id, row.version), False
    registrar_auditoria(
        ambito=ambito_cuenta(requester), recurso=recurso_de(row),
        accion='CREATE', actor=actor, request_id=request_id, motivo='',
        version_despues=1,
        despues={'folio': row.folio, 'request_type': row.request_type, 'status': row.status,
                 'verification_digest': row.verification_digest},
    )
    return request_data(row), receipt(row.operation_id, 'CONFIRMED', row.created_at, row.id, row.version), True


def can_govern(user):
    return bool(user and user.is_authenticated and user.allows_protected_access and (
        user.is_superuser or user.has_perm('privacy.resolve_privacyrequest')
    ))


def visible_request(*, user, request_id, owner_only=False):
    query = PrivacyRequest.objects.select_related('requester', 'resolved_by')
    if owner_only or not can_govern(user):
        query = query.filter(requester=user)
    row = query.filter(pk=request_id).first()
    if row is None:
        raise NotFound()
    return row


@transaction.atomic
def resolve_request(*, row_id, actor, values, request_id=None):
    _advisory_lock('privacy-operation', values['operation_id'])
    target_id = PrivacyRequest.objects.filter(pk=row_id).values_list('requester_id', flat=True).first()
    if target_id is None:
        raise NotFound()
    subjects = User.objects.select_for_update().filter(pk__in={actor.pk, target_id}).order_by('pk')
    locked = {user.pk: user for user in subjects}
    actor, target = locked.get(actor.pk), locked[target_id]
    row = PrivacyRequest.objects.select_for_update().get(pk=row_id)
    if not can_govern(actor):
        raise PermissionDenied()
    material = {key: (str(value) if hasattr(value, 'hex') else value) for key, value in values.items()}
    fingerprint = _digest(material)
    if row.resolution_operation_id:
        if row.resolution_operation_id != values['operation_id']:
            raise StateConflict()
        if row.resolution_fingerprint != fingerprint:
            raise IdempotencyConflict()
        data = request_data(row)
        return data, receipt(row.resolution_operation_id, 'CONFIRMED', row.resolved_at, row.id, row.version), False
    if PrivacyRequest.objects.filter(operation_id=values['operation_id']).exists() or PrivacyRequest.objects.exclude(pk=row.pk).filter(resolution_operation_id=values['operation_id']).exists():
        raise IdempotencyConflict()
    if row.status != 'IN_REVIEW':
        raise StateConflict()
    if row.version != values['base_version']:
        raise VersionConflict()
    if row.legal_exception and values['decision'] != 'REJECTED' and (
        values['exception_validated'] is not True or not row.legal_exception_ref.strip()
    ):
        raise StateConflict('La excepción legal requiere validación y referencia documental.')

    treatment = values.get('treatment') or {
        'ACCESS': 'ACCESS_ACCOUNT', 'RECTIFICATION': 'RECTIFY_ACCOUNT',
        'OPPOSITION': 'BLOCK_ACCOUNT', 'CANCELLATION': 'DISSOCIATE_ACCOUNT',
        'DISSOCIATION': 'DISSOCIATE_ACCOUNT',
    }[row.request_type]
    allowed_treatments = {
        'ACCESS': {'ACCESS_ACCOUNT'}, 'RECTIFICATION': {'RECTIFY_ACCOUNT'},
        'OPPOSITION': {'BLOCK_ACCOUNT'}, 'CANCELLATION': {'BLOCK_ACCOUNT', 'DISSOCIATE_ACCOUNT'},
        'DISSOCIATION': {'DISSOCIATE_ACCOUNT'},
    }
    approved = values['decision'] in ('APPROVED', 'PARTIALLY_APPROVED')
    if approved and treatment not in allowed_treatments[row.request_type]:
        raise ValidationError({'treatment': 'El tratamiento no corresponde al derecho solicitado.'})
    if approved and values['decision'] == 'PARTIALLY_APPROVED' and not values.get('fields'):
        raise ValidationError({'fields': 'Una aprobación parcial requiere alcance explícito.'})
    if approved and treatment == 'RECTIFY_ACCOUNT' and not values.get('changes'):
        raise ValidationError({'changes': 'Indica los campos y valores rectificados.'})
    if approved and treatment == 'BLOCK_ACCOUNT' and values['decision'] == 'PARTIALLY_APPROVED':
        raise ValidationError({'decision': 'El bloqueo de toda la cuenta requiere una aprobación completa.'})
    if approved and treatment == 'ACCESS_ACCOUNT' and 'credentials' in values.get('fields', []):
        raise ValidationError({'fields': 'Las credenciales de acceso no se entregan.'})
    if approved and treatment == 'DISSOCIATE_ACCOUNT' and values['decision'] == 'APPROVED' and values.get('fields'):
        raise ValidationError({'fields': 'Usa aprobación parcial para limitar los campos disociados.'})
    resolution_data = {'treatment': treatment, 'fields': values.get('fields', [])} if approved else {}
    if approved and treatment == 'ACCESS_ACCOUNT':
        resolution_data['account'] = {'id': str(target.public_id), 'nombre': target.nombre,
            'phone': target.phone, 'email': target.email, 'status': target.status,
            'phone_verified': target.phone_verified, 'email_verified': target.email_verified}
        if values['decision'] == 'PARTIALLY_APPROVED':
            resolution_data['account'] = {key: value for key, value in resolution_data['account'].items()
                                          if key == 'id' or key in values['fields']}
    elif approved and treatment == 'RECTIFY_ACCOUNT':
        changes = values['changes']
        if values.get('fields') and set(changes) - set(values['fields']):
            raise ValidationError({'changes': 'Hay cambios fuera del alcance aprobado.'})
        changed_contacts = {field for field in ('phone', 'email')
                            if field in changes and changes[field] != getattr(target, field)}
        for field, value in changes.items():
            setattr(target, field, value)
            if field in changed_contacts:
                setattr(target, field + '_verified', False)
                setattr(target, field + '_verified_at', None)
        target.version += 1
        target.save()
        if changed_contacts:
            revoke_subject_sessions(target)
        resolution_data['fields'] = sorted(changes)
    elif approved and treatment == 'BLOCK_ACCOUNT':
        if target.status == 'CLOSED':
            raise StateConflict()
        target.status, target.is_active = 'SUSPENDED', False
        target.suspended_at = timezone.now()
        target.version += 1
        target.save(update_fields=['status', 'is_active', 'suspended_at', 'version', 'updated_at'])
        revoke_subject_sessions(target)
    elif approved and treatment == 'DISSOCIATE_ACCOUNT' and values['decision'] == 'PARTIALLY_APPROVED':
        # Retain other data under the documented resolution rather than closing
        # an entire account after approving only one requested field.
        _remove_fields(target, values['fields'])
        revoke_subject_sessions(target)
    previous = row.version
    now = timezone.now()
    row.status = 'RESOLVED'
    row.version += 1
    row.resolution_operation_id = values['operation_id']
    row.resolution_fingerprint = fingerprint
    row.decision = values['decision']
    row.resolution_motivo = values['motivo']
    row.resolution_data = resolution_data
    row.exception_validated = values['exception_validated']
    row.resolved_by = actor
    row.resolved_at = now
    row.save(update_fields=[
        'status', 'version', 'resolution_operation_id', 'resolution_fingerprint', 'decision',
        'resolution_motivo', 'resolution_data', 'exception_validated', 'resolved_by', 'resolved_at',
    ])
    if approved and treatment == 'DISSOCIATE_ACCOUNT' and values['decision'] == 'APPROVED':
        disassociate_account(user_id=target.pk, actor=actor, reason=values['motivo'], request_id=request_id)
        _redact_access_copies(target, DISPOSITION_FIELDS)
    registrar_auditoria(
        ambito=ambito_cuenta(row.requester),
        recurso=recurso_de(row),
        accion='RESOLVE', actor=actor, request_id=request_id, motivo=values['motivo'],
        version_antes=previous, version_despues=row.version,
        antes={'status': 'IN_REVIEW', 'decision': None},
        despues={'status': row.status, 'decision': row.decision, 'exception_validated': row.exception_validated},
    )
    if approved and treatment in ('DISSOCIATE_ACCOUNT', 'BLOCK_ACCOUNT'):
        if treatment == 'DISSOCIATE_ACCOUNT' and values['decision'] == 'PARTIALLY_APPROVED':
            _redact_access_copies(target, values['fields'])
        kind = 'DISSOCIATION' if treatment == 'DISSOCIATE_ACCOUNT' and values['decision'] == 'APPROVED' else treatment
        PrivacyTreatmentRecord.objects.get_or_create(privacy_request=row, defaults={
            'target_user_id': target.public_id, 'treatment_kind': kind, 'applied_at': now,
            'digest_sha256': _digest({'request': str(row.pk), 'kind': kind, 'scope': resolution_data}),
        })
        row.refresh_from_db()
    return request_data(row), receipt(row.resolution_operation_id, 'CONFIRMED', now, row.id, row.version), True


DISPOSITION_FIELDS = frozenset({'nombre', 'phone', 'email', 'credentials'})


def _redact_access_copies(user, fields):
    """Earlier access responses must not re-expose a subsequently suppressed contact."""
    claims = PrivacyRequest.objects.filter(requester=user).exclude(contact_claim='')
    if 'email' in fields:
        claims.filter(contact_claim__contains='@').update(contact_claim='', contact_claim_verified=False)
    if 'phone' in fields:
        claims.exclude(contact_claim__contains='@').update(contact_claim='', contact_claim_verified=False)
    rows = PrivacyRequest.objects.select_for_update().filter(requester=user, resolution_data__has_key='account')
    for row in rows:
        data = row.resolution_data
        account = data['account']
        redact = set(fields) | {field + '_verified' for field in fields if field in ('email', 'phone')}
        if redact.intersection(account):
            data['account'] = {key: value for key, value in account.items() if key not in redact}
            row.save(update_fields=['resolution_data'])


def _remove_fields(user, fields, *, state=None, at=None):
    updates = {}
    for field in fields:
        if field == 'credentials':
            if user.has_usable_password():
                user.set_unusable_password()
                updates['password'] = user.password
        elif field == 'nombre':
            updates.update(nombre='Usuario disociado', first_name='', last_name='')
        elif field in ('phone', 'email'):
            updates[field] = None if field == 'phone' else ''
            updates[field + '_verified'] = False
            updates[field + '_verified_at'] = None
        else:
            raise ValueError('Campo de disociación no admitido.')
    if state == 'CLOSED':
        updates.update(status='CLOSED', is_active=False, closed_at=user.closed_at or at)
    elif state == 'SUSPENDED' and user.status != 'CLOSED':
        updates.update(status='SUSPENDED', is_active=False, suspended_at=user.suspended_at or at)
    changed = {key for key, val in updates.items() if key == 'password' or getattr(user, key) != val}
    if changed:
        for key in changed:
            setattr(user, key, updates[key])
        user.version += 1
        user.save(update_fields=[*changed, 'version', 'updated_at'])


def revoke_subject_sessions(user):
    from apps.accounts.models import SesionDispositivo, TokenRenovacion, DesafioVerificacion
    now = timezone.now()
    sessions = SesionDispositivo.objects.select_for_update().filter(user=user, status='ACTIVE')
    ids = list(sessions.values_list('pk', flat=True))
    sessions.update(status='REVOKED', revoked_at=now, revocation_reason='PRIVACY_TREATMENT')
    TokenRenovacion.objects.filter(session_id__in=ids, revoked_at__isnull=True).update(revoked_at=now)
    DesafioVerificacion.objects.filter(user=user, status='PENDING').update(status='SUPERSEDED')


def privacy_dispositions(*, after=None):
    records = PrivacyTreatmentRecord.objects.select_related('privacy_request').order_by('applied_at', 'id')
    if after:
        records = records.filter(applied_at__gt=after)
    for record in records.iterator():
        if record.recovery_data:
            yield record.recovery_data
            continue
        row = record.privacy_request
        if row is None or row.status != 'RESOLVED' or row.decision not in ('APPROVED', 'PARTIALLY_APPROVED'):
            raise ValueError('No se puede acreditar la resolución de privacidad.')
        yield {'id': str(record.pk), 'target': str(record.target_user_id), 'kind': record.treatment_kind,
               'fields': row.resolution_data.get('fields', []), 'at': _instant(record.applied_at),
               'request': str(row.id), 'version': row.version, 'operation': str(row.resolution_operation_id),
               'fingerprint': row.resolution_fingerprint, 'decision': row.decision, 'digest': record.digest_sha256}


def _restore_disposition(item, user, applied):
    row = PrivacyRequest.objects.select_for_update().filter(pk=item['request']).first()
    if row:
        if user is None or row.requester_id != user.pk:
            raise ValueError('La cuenta restaurada no coincide con el expediente.')
        if row.status == 'RESOLVED':
            if (str(row.resolution_operation_id) != item['operation'] or row.resolution_fingerprint != item['fingerprint']):
                raise ValueError('La resolución restaurada no coincide con el registro protegido.')
        else:
            row.status, row.decision, row.resolved_at = 'RESOLVED', item['decision'], applied
            row.version = item['version']
            row.resolution_operation_id, row.resolution_fingerprint = item['operation'], item['fingerprint']
            treatment = 'DISSOCIATE_ACCOUNT' if item['kind'] == 'DISSOCIATION' else item['kind']
            row.resolution_data = {'treatment': treatment, 'fields': item['fields']}
            row.save(update_fields=['status', 'decision', 'resolved_at', 'version', 'resolution_operation_id',
                                    'resolution_fingerprint', 'resolution_data'])
    record, _ = PrivacyTreatmentRecord.objects.get_or_create(pk=item['id'], defaults={
        'privacy_request': row, 'recovery_data': item, 'target_user_id': item['target'],
        'treatment_kind': item['kind'], 'applied_at': applied, 'digest_sha256': item['digest']})
    if (str(record.target_user_id), record.digest_sha256) != (item['target'], item['digest']):
        raise ValueError('La disposición en el respaldo contradice el registro protegido.')


def reapply_privacy_treatments(*, at=None, dispositions=None):
    """Replay only the approved scope; counters record repeated confirmations."""
    from django.utils.dateparse import parse_datetime
    now = at or timezone.now()
    count = 0
    for item in privacy_dispositions() if dispositions is None else dispositions:
        kind = item['kind']
        if kind not in ('DISSOCIATION', 'DISSOCIATE_ACCOUNT', 'BLOCK_ACCOUNT'):
            raise ValueError('Disposición de privacidad desconocida.')
        fields = DISPOSITION_FIELDS if kind == 'DISSOCIATION' else set(item['fields'])
        if not fields.issubset(DISPOSITION_FIELDS) or (kind == 'DISSOCIATE_ACCOUNT' and not fields):
            raise ValueError('Alcance de privacidad desconocido.')
        with transaction.atomic():
            user = User.objects.select_for_update().filter(public_id=item['target']).first()
            applied = parse_datetime(item['at'])
            if dispositions is not None:
                _restore_disposition(item, user, applied)
            if user is None:
                continue
            state = {'DISSOCIATION': 'CLOSED', 'BLOCK_ACCOUNT': 'SUSPENDED'}.get(kind)
            if kind == 'BLOCK_ACCOUNT':
                fields = set()
            _remove_fields(user, fields, state=state, at=applied)
            if fields:
                _redact_access_copies(user, fields)
            revoke_subject_sessions(user)
            PrivacyTreatmentRecord.objects.filter(pk=item['id']).update(
                reapplied_count=models.F('reapplied_count') + 1, last_reapplied_at=now)
            count += 1
    return count
