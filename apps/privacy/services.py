import hashlib
import json
from datetime import timezone as dt_timezone
from uuid import uuid4

from django.db import IntegrityError, models, transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound

from apps.accounts.account_lifecycle import disassociate_account
from apps.accounts.models import User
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
    }


def receipt(operation_id, status, received_at, resource_id, version):
    return {
        'operation_id': str(operation_id), 'status': status, 'received_at': _instant(received_at),
        'resource_id': str(resource_id) if resource_id else None, 'resource_version': version,
    }


@transaction.atomic
def create_request(*, requester, values, request_id=None):
    material = {key: (str(value) if hasattr(value, 'hex') else value) for key, value in values.items()}
    fingerprint = _digest(material)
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
                id=row_id, folio=folio, requester=requester, operation_id=values['operation_id'],
                request_fingerprint=fingerprint, request_type=values['request_type'], motivo=values['motivo'],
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
        accion='CREATE', actor=requester, request_id=request_id, motivo='',
        version_despues=1,
        despues={'folio': row.folio, 'request_type': row.request_type, 'status': row.status,
                 'verification_digest': row.verification_digest},
    )
    return request_data(row), receipt(row.operation_id, 'CONFIRMED', row.created_at, row.id, row.version), True


def can_govern(user):
    return bool(user and user.is_authenticated and (
        user.is_superuser or user.has_perm('privacy.resolve_privacyrequest')
    ))


def visible_request(*, user, request_id):
    query = PrivacyRequest.objects.select_related('requester', 'resolved_by')
    if not can_govern(user):
        query = query.filter(requester=user)
    row = query.filter(pk=request_id).first()
    if row is None:
        raise NotFound()
    return row


@transaction.atomic
def resolve_request(*, row_id, actor, values, request_id=None):
    row = PrivacyRequest.objects.select_for_update().select_related('requester').filter(pk=row_id).first()
    if row is None:
        raise NotFound()
    material = {key: (str(value) if hasattr(value, 'hex') else value) for key, value in values.items()}
    fingerprint = _digest(material)
    if row.resolution_operation_id:
        if row.resolution_operation_id != values['operation_id']:
            raise StateConflict()
        if row.resolution_fingerprint != fingerprint:
            raise IdempotencyConflict()
        data = request_data(row)
        return data, receipt(row.resolution_operation_id, 'CONFIRMED', row.resolved_at, row.id, row.version), False
    if row.status != 'IN_REVIEW':
        raise StateConflict()
    if row.version != values['base_version']:
        raise VersionConflict()
    if row.legal_exception and (
        values['exception_validated'] is not True or not row.legal_exception_ref.strip()
    ):
        raise StateConflict('La excepción legal requiere validación y referencia documental.')

    previous = row.version
    now = timezone.now()
    row.status = 'RESOLVED'
    row.version += 1
    row.resolution_operation_id = values['operation_id']
    row.resolution_fingerprint = fingerprint
    row.decision = values['decision']
    row.resolution_motivo = values['motivo']
    row.exception_validated = values['exception_validated']
    row.resolved_by = actor
    row.resolved_at = now
    row.save(update_fields=[
        'status', 'version', 'resolution_operation_id', 'resolution_fingerprint', 'decision',
        'resolution_motivo', 'exception_validated', 'resolved_by', 'resolved_at',
    ])
    if values['decision'] in ('APPROVED', 'PARTIALLY_APPROVED') and row.request_type in ('CANCELLATION', 'DISSOCIATION'):
        user = disassociate_account(
            user_id=row.requester_id, actor=actor, reason=values['motivo'], request_id=request_id,
        )
        if user:
            treatment_digest = _digest({
                'request': str(row.id), 'target_user_id': str(user.public_id),
                'treatment_kind': 'DISSOCIATION', 'applied_at': _instant(now),
            })
            PrivacyTreatmentRecord.objects.get_or_create(
                privacy_request=row,
                defaults={
                    'target_user_id': user.public_id, 'treatment_kind': 'DISSOCIATION',
                    'applied_at': now, 'digest_sha256': treatment_digest,
                },
            )
    registrar_auditoria(
        ambito=ambito_cuenta(row.requester),
        recurso=recurso_de(row),
        accion='RESOLVE', actor=actor, request_id=request_id, motivo=values['motivo'],
        version_antes=previous, version_despues=row.version,
        antes={'status': 'IN_REVIEW', 'decision': None},
        despues={'status': row.status, 'decision': row.decision, 'exception_validated': row.exception_validated},
    )
    return request_data(row), receipt(row.resolution_operation_id, 'CONFIRMED', now, row.id, row.version), True


def reapply_privacy_treatments(*, at=None):
    """Reapply approved account dispositions after restoring an older backup."""
    now = at or timezone.now()
    count = 0
    records = PrivacyTreatmentRecord.objects.select_related('privacy_request').filter(
        privacy_request__status='RESOLVED',
        privacy_request__decision__in=('APPROVED', 'PARTIALLY_APPROVED'),
        privacy_request__request_type__in=('CANCELLATION', 'DISSOCIATION'),
        treatment_kind='DISSOCIATION',
    ).order_by('applied_at', 'id')
    for record in records.iterator():
        user = User.objects.filter(public_id=record.target_user_id).first()
        if user is None:
            continue
        with transaction.atomic():
            user = User.objects.select_for_update().filter(pk=user.pk).first()
            if user is None:
                continue
            # A synthetic neutral actor is not permitted in audit. Reapplication only
            # repairs restored PII and records its run counter; the original disposition
            # remains the immutable authority for this action.
            user.nombre = 'Usuario disociado'
            user.email = ''
            user.phone = None
            user.phone_verified = False
            user.phone_verified_at = None
            user.email_verified = False
            user.email_verified_at = None
            user.set_unusable_password()
            user.status = 'CLOSED'
            user.is_active = False
            user.closed_at = user.closed_at or record.applied_at
            user.version += 1
            user.save(update_fields=[
                'nombre', 'email', 'phone', 'phone_verified', 'phone_verified_at', 'email_verified',
                'email_verified_at', 'password', 'status', 'is_active', 'closed_at', 'version', 'updated_at',
            ])
            from apps.accounts.models import SesionDispositivo, TokenRenovacion
            sessions = SesionDispositivo.objects.select_for_update().filter(user=user, status='ACTIVE')
            ids = list(sessions.values_list('pk', flat=True))
            sessions.update(status='REVOKED', revoked_at=now, revocation_reason='PRIVACY_REAPPLIED')
            TokenRenovacion.objects.filter(session_id__in=ids, revoked_at__isnull=True).update(revoked_at=now)
            PrivacyTreatmentRecord.objects.filter(pk=record.pk).update(
                reapplied_count=models.F('reapplied_count') + 1, last_reapplied_at=now,
            )
            count += 1
    return count
