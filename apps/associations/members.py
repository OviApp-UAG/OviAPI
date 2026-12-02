"""Administración institucional en transacciones; no concede vínculos de rancho."""
from datetime import timedelta
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, NotAuthenticated, PermissionDenied, ValidationError
from apps.accounts.access_policy import (
    PROFILE_CATALOG, PermissionCode, ProfileCode, evaluate_access, effective_vinculo_permissions, vinculo_is_active,
)
from apps.accounts.delivery import mask_destination
from apps.accounts.services import _advisory_lock
from apps.accounts.sensitive_action_policy import Scope, ScopeKind
from apps.accounts.serializers import instant
from apps.auditing.services import registrar_auditoria, ambito_asociacion
from apps.core.exceptions import IdempotencyConflict, StateConflict, VersionConflict
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import base_data, metadata, PROFILE_PUBLIC
from apps.synchronization.models import Operacion
from apps.synchronization.services import fingerprint_payload
from .models import Association, Afiliacion
from .member_models import InstitutionalInvitation
from .services import estado_efectivo, q_viva


def require_admin(actor, association_id, now):
    current = get_user_model().objects.filter(pk=actor.pk, is_active=True, status='ACTIVE').first()
    if current is None:
        raise NotAuthenticated()
    if not Association.objects.filter(pk=association_id, status='ACTIVE').exists():
        raise NotFound()
    link = Vinculo.objects.select_for_update().filter(
        user=actor, association_id=association_id, scope_type='ASSOCIATION', status='ACTIVE', valid_from__lte=now,
    ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now)).first()
    if link is None:
        raise NotFound()
    decision = evaluate_access(current, Scope(ScopeKind.ASSOCIATION, association_id),
        PermissionCode.VINCULO_MANAGE_INSTITUTIONAL_MEMBERS,
        required_profile=ProfileCode.ASSOCIATION_ADMIN, now=now)
    if not decision.allowed:
        raise PermissionDenied()
    return link


def validate_assignments(association_id, profile, ranch_ids):
    ids = set(ranch_ids)
    if len(ids) != len(ranch_ids):
        raise ValidationError({'ranch_ids': 'No repitas ranchos.'})
    if not ids:
        return ids
    if profile not in (ProfileCode.EVALUATOR_TECH.value, ProfileCode.ASSOCIATION_VET.value):
        raise ValidationError({'ranch_ids': 'Solo técnicos y veterinarios reciben asignaciones.'})
    affiliations = list(Afiliacion.objects.select_for_update().filter(
        association_id=association_id, ranch_id__in=ids, status__in=('PENDING', 'ACTIVE', 'WITHDRAWAL_PENDING'),
    ).order_by('ranch_id', 'id'))
    now = timezone.now()
    allowed = {
        row.ranch_id for row in affiliations
        if (row.status == 'PENDING' and profile == ProfileCode.EVALUATOR_TECH.value)
        or (row.active_from is not None and row.active_from <= now and estado_efectivo(row, now) != 'ENDED')
    }
    if not ids <= allowed:
        raise NotFound()
    return ids


def member_data(link):
    from .views import institutional_member_data
    return institutional_member_data(link, timezone.now())


def invitation_data(invitation):
    status = invitation.status
    if status == 'PENDING' and invitation.expires_at <= timezone.now():
        status = 'EXPIRED'
    return {**base_data(invitation), 'association_id': str(invitation.association_id),
        'profile': PROFILE_PUBLIC.get(invitation.profile, invitation.profile),
        'permissions': invitation.permissions, 'status': status,
        'expires_at': instant(invitation.expires_at),
        'ranch_ids': sorted(str(ranch.pk) for ranch in invitation.ranches.all())}


def named_assignment_ranches(association_id, now):
    affiliations = Afiliacion.objects.filter(association_id=association_id, ranch_id=OuterRef('pk'))
    return Ranch.objects.annotate(
        show_assignment_name=Exists(affiliations.filter(q_viva(now) | Q(status='PENDING'))),
    )


def assignment_ranch_names(ranches):
    return {str(ranch.pk): ranch.name for ranch in ranches if ranch.show_assignment_name}


def sent_invitation_data(invitation):
    return {
        **invitation_data(invitation),
        'phone_hint': mask_destination('PHONE', invitation.phone),
        'ranch_names': assignment_ranch_names(invitation.ranches.all()),
    }


def replay(actor, values, kind, association_id, target):
    _advisory_lock('business-operation', f'{actor.pk}:{values["operation_id"]}')
    fingerprint = fingerprint_payload({'kind': kind, 'association_id': association_id,
        'target': target, 'data': {key: value for key, value in values.items() if key != 'operation_id'}})
    previous = Operacion.objects.filter(author=actor, operation_id=values['operation_id']).first()
    if previous is None:
        return fingerprint, None
    if previous.kind != kind or previous.association_id != association_id or previous.normalized_fingerprint != fingerprint:
        raise IdempotencyConflict()
    return fingerprint, previous


def confirm(actor, values, kind, association_id, fingerprint, resource, data):
    return Operacion.objects.create(**metadata(actor), author=actor, association_id=association_id,
        kind=kind, operation_id=values['operation_id'], normalized_fingerprint=fingerprint,
        status='CONFIRMED', received_at=timezone.now(), base_version=values.get('base_version'),
        resource_id=resource.pk, resource_version=resource.version, response_data=data)


def audit(actor, resource, association_id, action, before, after, previous, op, reason=''):
    registrar_auditoria(ambito=ambito_asociacion(association_id), recurso=resource, accion=action,
        actor=actor, antes=before, despues=after, version_antes=previous,
        version_despues=resource.version, motivo=reason, operacion=op)


def receipt(op):
    return {'operation_id': str(op.operation_id), 'status': op.status,
        'resource_id': str(op.resource_id), 'resource_version': op.resource_version,
        'received_at': instant(op.received_at)}


@transaction.atomic
def invite(actor, association_id, values):
    association = Association.objects.select_for_update().filter(pk=association_id).first()
    if association is None:
        raise NotFound()
    now = timezone.now()
    administrator = require_admin(actor, association_id, now)
    kind = 'INSTITUTIONAL_INVITATION_CREATE'
    fingerprint, previous = replay(actor, values, kind, association_id, None)
    if previous is not None:
        return previous.response_data, previous
    assigned = validate_assignments(association_id, values['profile'], values['ranch_ids'])
    if InstitutionalInvitation.objects.filter(association_id=association_id, phone=values['telefono'],
            status='PENDING', expires_at__gt=now).exists():
        raise StateConflict()
    profile = PROFILE_CATALOG['1.1'][values['profile']]
    row = InstitutionalInvitation.objects.create(**metadata(actor), association=association,
        phone=values['telefono'], profile=values['profile'], profile_version='1.1', invited_by=actor,
        permissions=sorted(permission.value for permission in (profile.max_permissions & effective_vinculo_permissions(administrator))),
        expires_at=now + timedelta(days=7))
    row.ranches.set(assigned)
    body = invitation_data(row)
    op = confirm(actor, values, kind, association_id, fingerprint, row, body)
    audit(actor, row, association_id, 'CREATE', {}, body, None, op)
    return body, op


@transaction.atomic
def edit_member(actor, association_id, member_id, values, action):
    if not Association.objects.select_for_update().filter(pk=association_id).exists():
        raise NotFound()
    now = timezone.now()
    administrator = require_admin(actor, association_id, now)
    kind = 'INSTITUTIONAL_MEMBER_' + action
    fingerprint, previous = replay(actor, values, kind, association_id, member_id)
    if previous is not None:
        return previous.response_data, previous
    target = Vinculo.objects.select_for_update().filter(pk=member_id, association_id=association_id,
                                                     scope_type='ASSOCIATION').first()
    if target is None:
        raise NotFound()
    if target.user_id == actor.pk:
        raise PermissionDenied()
    if target.version != values['base_version']:
        raise VersionConflict()
    if target.status != 'ACTIVE':
        raise StateConflict()
    before = member_data(target)
    if action == 'ASSIGN':
        if not vinculo_is_active(target, timezone.now()):
            raise StateConflict()
        if target.profile not in (ProfileCode.EVALUATOR_TECH.value, ProfileCode.ASSOCIATION_VET.value):
            raise ValidationError({'ranch_ids': 'Solo técnicos y veterinarios reciben asignaciones.'})
        assigned = validate_assignments(association_id, target.profile, values['ranch_ids'])
        current_ranches = set(target.delegated_ranches.values_list('id', flat=True))
        if assigned - current_ranches and not effective_vinculo_permissions(target) <= effective_vinculo_permissions(administrator):
            raise PermissionDenied()
        if assigned == current_ranches:
            op = confirm(actor, values, kind, association_id, fingerprint, target, before)
            return before, op
        target.delegated_ranches.set(assigned)
    else:
        target.status, target.valid_until = 'REVOKED', min(target.valid_until or now, now)
        target.revocation_reason = values['motivo']
    target.version += 1
    target.access_revision += 1
    target.updated_by = actor
    target.save()
    body = member_data(target)
    op = confirm(actor, values, kind, association_id, fingerprint, target, body)
    audit(actor, target, association_id, 'UPDATE' if action == 'ASSIGN' else 'REVOKE',
          before, body, before['version'], op, values['motivo'])
    return body, op


@transaction.atomic
def edit_sent_invitation(actor, association_id, invitation_id, values, action):
    if not Association.objects.select_for_update().filter(pk=association_id).exists():
        raise NotFound()
    now = timezone.now()
    administrator = require_admin(actor, association_id, now)
    row = InstitutionalInvitation.objects.select_for_update().filter(
        pk=invitation_id, association_id=association_id, invited_by=actor).first()
    if row is None:
        raise NotFound()
    kind = 'INSTITUTIONAL_INVITATION_' + action
    fingerprint, previous = replay(actor, values, kind, association_id, invitation_id)
    if previous is not None:
        return previous.response_data, previous
    if row.version != values['base_version']:
        raise VersionConflict()
    before = invitation_data(row)
    if action == 'CANCEL':
        if before['status'] != 'PENDING':
            raise StateConflict()
        row.status = 'CANCELLED'
    else:
        if before['status'] not in ('PENDING', 'EXPIRED'):
            raise StateConflict()
        profile = PROFILE_CATALOG.get(row.profile_version, {}).get(row.profile)
        if (profile is None or not isinstance(row.permissions, list)
                or any(not isinstance(permission, str) for permission in row.permissions)
                or not set(row.permissions) <= {
                    p.value for p in profile.max_permissions & effective_vinculo_permissions(administrator)}):
            raise PermissionDenied()
        validate_assignments(association_id, row.profile, list(row.ranches.values_list('id', flat=True)))
        if InstitutionalInvitation.objects.filter(association_id=association_id, phone=row.phone,
                status='PENDING', expires_at__gt=now).exclude(pk=row.pk).exists():
            raise StateConflict()
        row.status = 'PENDING'
        row.expires_at = now + timedelta(days=7)
    row.version += 1
    row.updated_by = actor
    row.save(update_fields=['status', 'expires_at', 'version', 'updated_by', 'updated_at'])
    body = invitation_data(row)
    op = confirm(actor, values, kind, association_id, fingerprint, row, body)
    audit(actor, row, association_id, 'CANCEL' if action == 'CANCEL' else 'UPDATE',
          before, body, before['version'], op, values.get('motivo', ''))
    return body, op


@transaction.atomic
def change_invitation(actor, invitation_id, values, action):
    initial = InstitutionalInvitation.objects.filter(pk=invitation_id).first()
    if initial is None:
        raise NotFound()
    association_id = initial.association_id
    Association.objects.select_for_update().get(pk=association_id)
    current = get_user_model().objects.select_for_update().filter(pk=actor.pk, is_active=True, status='ACTIVE').first()
    if current is None:
        raise NotAuthenticated()
    row = InstitutionalInvitation.objects.select_for_update().get(pk=invitation_id)
    now = timezone.now()
    if row.status == 'ACCEPTED':
        recipient = row.accepted_link_id and row.accepted_link.user_id == current.pk
    elif row.status == 'REJECTED':
        recipient = row.updated_by_id == current.pk
    else:
        recipient = row.status == 'PENDING' and current.phone_verified and current.phone and current.phone == row.phone
    if not recipient:
        raise NotFound()
    kind = 'INSTITUTIONAL_INVITATION_' + action
    fingerprint, previous = replay(actor, values, kind, association_id, invitation_id)
    if previous is not None:
        return previous.response_data, previous
    if row.version != values['base_version']:
        raise VersionConflict()
    if row.status != 'PENDING' or row.expires_at <= now:
        raise StateConflict()
    before = invitation_data(row)
    link = None
    if action == 'ACCEPT':
        # Authority, profile ceiling and assignment are checked at acceptance, not issuance.
        administrator = require_admin(row.invited_by, association_id, now)
        profile = PROFILE_CATALOG.get(row.profile_version, {}).get(row.profile)
        if (profile is None or not isinstance(row.permissions, list)
                or any(not isinstance(value, str) for value in row.permissions)
                or not set(row.permissions) <= {p.value for p in (profile.max_permissions & effective_vinculo_permissions(administrator))}):
            raise PermissionDenied()
        assigned = validate_assignments(association_id, row.profile, list(row.ranches.values_list('id', flat=True)))
        if Vinculo.objects.filter(user=actor, association_id=association_id, status='ACTIVE').exists():
            raise StateConflict()
        link = Vinculo.objects.create(**metadata(actor), user=actor, scope_type='ASSOCIATION',
            association_id=association_id, profile=row.profile, profile_version=row.profile_version,
            permissions=row.permissions, valid_from=now)
        link.delegated_ranches.set(assigned)
        row.accepted_link = link
    row.status = 'ACCEPTED' if action == 'ACCEPT' else 'REJECTED'
    row.version += 1
    row.updated_by = actor
    row.save()
    body = invitation_data(row)
    if link is not None:
        body = {'invitation': body, 'membership': member_data(link)}
    op = confirm(actor, values, kind, association_id, fingerprint, row, body)
    audit(actor, row, association_id, 'UPDATE', before, invitation_data(row), before['version'], op,
          values.get('motivo', ''))
    if link is not None:
        audit(actor, link, association_id, 'GRANT', {}, member_data(link), None, op)
    return body, op
