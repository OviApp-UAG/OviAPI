from datetime import timedelta

from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotAuthenticated, NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PROFILE_CATALOG, PermissionCode, evaluate_access
from apps.accounts.sensitive_action_policy import Scope, ScopeKind
from apps.accounts.serializers import instant
from apps.accounts.services import _advisory_lock

from apps.auditing.services import ContextoAuditoria, ambito_rancho
from apps.core.exceptions import IdempotencyConflict, StateConflict, VersionConflict
from apps.core.versioning import update_versioned
from apps.synchronization.models import Operacion
from apps.synchronization.services import fingerprint_payload

from .models import RANCH_LOCATION_FIELDS, Ranch, RanchOwnerInvitation, Vinculo, ranch_match_key


OWNER_VERSION = '1.0'
OWNER_LIMITS = PROFILE_CATALOG[OWNER_VERSION]['OWNER'].max_permissions
OWNER_PERMISSIONS = sorted(permission.value for permission in OWNER_LIMITS)
INVITATION_LIFETIME = timedelta(days=7)
Status = RanchOwnerInvitation.Status
CURRENT_AFFILIATIONS = ('ACTIVE', 'WITHDRAWAL_PENDING')


def allowed(actor, ranch_id, permission):
    return evaluate_access(actor, Scope(ScopeKind.RANCH, ranch_id), permission)


def require_ranch_access(actor, ranch_id, permission, *, owner=False):
    decision = allowed(actor, ranch_id, permission)
    if not decision.allowed:
        if decision.http_status == 404:
            raise NotFound()
        if decision.http_status == 401:
            raise NotAuthenticated()
        raise PermissionDenied()
    if owner:
        now = timezone.now()
        links = Vinculo.objects.filter(
            ranch_id=ranch_id, user=actor, profile='OWNER', scope_type='RANCH',
            status='ACTIVE', valid_from__lte=now,
        ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now))
        if not links.exists():
            raise PermissionDenied()
    return decision


def require_grant(actor, ranch_id, permissions):
    decision = require_ranch_access(actor, ranch_id, PermissionCode.VINCULO_INVITE_CO_OWNER, owner=True)
    if not set(permissions) <= (OWNER_LIMITS & decision.effective_permissions):
        raise PermissionDenied()


def metadata(actor):
    return {'created_by': actor, 'created_by_type': 'USER', 'updated_by': actor}


def operation_replay(actor, kind, values, target=None):
    operation_id = values['operation_id']
    _advisory_lock('business-operation', f'{actor.pk}:{operation_id}')
    fingerprint = fingerprint_payload({
        'kind': kind, 'scope': target,
        'data': {key: val for key, val in values.items() if key != 'operation_id'},
    })
    previous = Operacion.objects.filter(author=actor, operation_id=operation_id).first()
    if previous is None:
        return fingerprint, None
    if previous.kind != kind or previous.normalized_fingerprint != fingerprint or previous.response_data is None:
        raise IdempotencyConflict()
    return fingerprint, previous.response_data


def without_phone(data):
    return {key: value for key, value in data.items() if key != 'telefono'}


def confirm_operation(actor, ranch, kind, values, fingerprint, resource, body):
    if isinstance(resource, RanchOwnerInvitation):
        body = {**body, 'invitation': without_phone(body['invitation'])} if 'invitation' in body else without_phone(body)
    try:
        with transaction.atomic():
            return Operacion.objects.create(
                **metadata(actor), author=actor, ranch=ranch, kind=kind,
                operation_id=values['operation_id'], normalized_fingerprint=fingerprint,
                received_at=timezone.now(), status='CONFIRMED', base_version=values.get('base_version'),
                resource_id=resource.pk, resource_version=resource.version, response_data=body,
            )
    except IntegrityError as exc:
        if getattr(getattr(exc.__cause__, 'diag', None), 'constraint_name', None) != 'uniq_operation_author_operation_id':
            raise
        raise IdempotencyConflict() from exc


def assert_version(resource, values):
    if resource.version != values['base_version']:
        raise VersionConflict()


def base_data(record):
    return {
        'id': str(record.pk), 'version': record.version,
        'created_at': instant(record.created_at), 'updated_at': instant(record.updated_at),
    }


def ranch_data(ranch, *, private=False):
    current = getattr(ranch, 'current_affiliations', None)
    affiliation = (
        ranch.afiliaciones.filter(status__in=CURRENT_AFFILIATIONS).first()
        if current is None else next(iter(current), None)
    )
    result = {
        **base_data(ranch), 'nombre': ranch.name, 'pais': ranch.country,
        'estado': ranch.state, 'municipio': ranch.municipality, 'localidad': ranch.locality,
        'ubicacion_descriptiva': ranch.descriptive_location, 'timezone': ranch.timezone,
        'upp': ranch.upp or None,
        'affiliation': (
            {'id': str(affiliation.pk), 'association_id': str(affiliation.association_id), 'status': affiliation.status}
            if affiliation else None
        ),
    }
    if private:
        result.update(
            official_owner_id=str(ranch.official_owner.public_id), direccion=ranch.address or None,
            latitude=float(ranch.latitude) if ranch.latitude is not None else None,
            longitude=float(ranch.longitude) if ranch.longitude is not None else None,
        )
    return result


def member_data(link):
    return {
        **base_data(link), 'user_id': str(link.user.public_id),
        'profile': link.profile, 'profile_version': link.profile_version,
        'permissions': link.permissions, 'status': link.status,
        'valid_from': instant(link.valid_from), 'valid_until': instant(link.valid_until),
        'access_revision': link.access_revision,
    }


def invitation_status(invitation, at):
    if invitation.status == Status.PENDING and invitation.expires_at <= at:
        return Status.EXPIRED
    return invitation.status


def with_invitation_phone(data, invitation, viewer):
    if viewer.pk in (invitation.invited_by_id, invitation.recipient_id) or (
        invitation.recipient_id is None and viewer.phone_verified and viewer.phone == invitation.phone
    ):
        return {**data, 'telefono': invitation.phone}
    return data


def invitation_data(invitation, at, viewer):
    return with_invitation_phone({
        **base_data(invitation), 'ranch_id': str(invitation.ranch_id),
        'profile': 'OWNER', 'permissions': invitation.permissions,
        'status': invitation_status(invitation, at), 'expires_at': instant(invitation.expires_at),
    }, invitation, viewer)


def audit_snapshot(resource, action, actor, ranch, operation, request_id, after, *, before=None, motivo=''):
    context = ContextoAuditoria(
        ambito=ambito_rancho(ranch), actor=actor, accion=action, motivo=motivo,
        operacion=operation, request_id=request_id,
    )
    context.registrar(
        resource, antes=before, despues=after,
        version_antes=resource.version - 1 if before is not None else None,
        version_despues=resource.version,
    )


def owner_link(actor, ranch, permissions, at, *, official=False):
    return Vinculo.objects.create(
        **metadata(actor), user=actor, ranch=ranch, scope_type='RANCH',
        profile='OWNER', profile_version=OWNER_VERSION, permissions=permissions,
        valid_from=at, principal=official,
    )


def audit_owner_link(link, actor, ranch, operation, request_id):
    audit_snapshot(link, 'CREATE', actor, ranch, operation, request_id, {
        'profile': link.profile, 'status': link.status, 'user_id': actor.public_id,
    })


def possible_duplicate(fields):
    location = ranch_match_key(*(fields[key] for key in RANCH_LOCATION_FIELDS))
    _advisory_lock('ranch-duplicate-location', location)
    candidate = Q(location_match_key=location)
    if fields.get('upp'):
        upp = ranch_match_key(fields['upp'])
        _advisory_lock('ranch-duplicate-upp', upp)
        candidate |= Q(upp_match_key=upp)
    return Ranch.objects.filter(candidate).exists()


@transaction.atomic
def create_ranch(actor, values, request_id):
    kind = 'RANCH_CREATE'
    fingerprint, replay = operation_replay(actor, kind, values)
    if replay is not None:
        require_ranch_access(actor, replay['data']['id'], PermissionCode.RANCH_MANAGE, owner=True)
        return replay
    fields = {key: val for key, val in values.items() if key != 'operation_id'}
    duplicate = possible_duplicate(fields)
    ranch = Ranch.objects.create(**metadata(actor), **fields, official_owner=actor)
    link = owner_link(actor, ranch, OWNER_PERMISSIONS, timezone.now(), official=True)
    warnings = []
    if duplicate:
        warnings.append({
            'code': 'POSSIBLE_RANCH_MATCH',
            'message': 'Puede existir un registro similar. El rancho se creó de forma independiente.',
        })
    body = {'success': True, 'data': ranch_data(ranch, private=True), 'meta': {'warnings': warnings}}
    operation = confirm_operation(actor, ranch, kind, values, fingerprint, ranch, body)
    audit_snapshot(ranch, 'CREATE', actor, ranch, operation, request_id, {'official_owner_id': actor.public_id})
    audit_owner_link(link, actor, ranch, operation, request_id)
    return body


def lock_ranch(ranch_id):
    ranch = Ranch.objects.select_for_update().filter(pk=ranch_id).first()
    if ranch is None:
        raise NotFound()
    # El bloqueo de vínculos coordina las mutaciones con el catálogo de permisos.
    list(Vinculo.objects.select_for_update().filter(ranch=ranch).order_by('pk').values_list('pk', flat=True))
    return ranch


@transaction.atomic
def edit_ranch(actor, ranch_id, values, request_id):
    kind = 'RANCH_UPDATE'
    permission = PermissionCode.RANCH_MANAGE
    require_ranch_access(actor, ranch_id, permission, owner=True)
    fingerprint, replay = operation_replay(actor, kind, values, ranch_id)
    ranch = lock_ranch(ranch_id)
    require_ranch_access(actor, ranch_id, permission, owner=True)
    if replay is not None:
        return replay
    assert_version(ranch, values)
    changes = {key: val for key, val in values.items() if key not in ('operation_id', 'base_version', 'motivo')}
    zone_change = 'timezone' in changes and changes['timezone'] != ranch.timezone
    if zone_change and not values.get('motivo'):
        raise ValidationError({'motivo': 'Indica el motivo del cambio de zona.'})
    audit_fields = set(changes) - {'address', 'latitude', 'longitude'}
    previous = {key: getattr(ranch, key) for key in audit_fields}
    updated = update_versioned(Ranch.objects.all(), ranch.pk, base_version=values['base_version'], changes=changes)
    changed = updated.version != ranch.version
    if changed:
        updated.updated_by = actor
        updated.save(update_fields=['updated_by', 'updated_at'])
    body = ranch_data(updated, private=True)
    operation = confirm_operation(actor, ranch, kind, values, fingerprint, updated, body)
    if changed:
        audit_snapshot(
            updated, 'UPDATE', actor, ranch, operation, request_id,
            {key: getattr(updated, key) for key in audit_fields},
            before=previous, motivo=values.get('motivo', ''),
        )
    return body


@transaction.atomic
def invite_owner(actor, ranch_id, values, request_id):
    kind = 'OWNER_INVITE'
    require_grant(actor, ranch_id, values['permissions'])
    fingerprint, replay = operation_replay(actor, kind, values, ranch_id)
    ranch = lock_ranch(ranch_id)
    require_grant(actor, ranch_id, values['permissions'])
    if replay is not None:
        return {**replay, 'telefono': values['phone']}
    now = timezone.now()
    recipient = get_user_model().objects.filter(phone=values['phone'], phone_verified=True).first()
    invitation = RanchOwnerInvitation.objects.create(
        **metadata(actor), invited_by=actor, ranch=ranch, phone=values['phone'], permissions=values['permissions'],
        expires_at=now + INVITATION_LIFETIME, recipient=recipient,
    )
    body = invitation_data(invitation, now, actor)
    operation = confirm_operation(actor, ranch, kind, values, fingerprint, invitation, body)
    audit_snapshot(invitation, 'CREATE', actor, ranch, operation, request_id, {
        'profile': 'OWNER', 'status': invitation.status, 'expires_at': invitation.expires_at,
    })
    return body


def inbox(actor):
    if not actor.phone_verified or not actor.phone:
        return RanchOwnerInvitation.objects.none()
    return RanchOwnerInvitation.objects.filter(phone=actor.phone).filter(
        Q(recipient=actor) | Q(recipient__isnull=True, status=Status.PENDING, expires_at__gt=timezone.now()),
    )


def invitation_audit_data(invitation, now):
    return {
        'status': invitation_status(invitation, now), 'expires_at': invitation.expires_at,
        'issuer_id': invitation.invited_by.public_id,
    }


@transaction.atomic
def change_invitation(actor, invitation_id, action, values, request_id, *, ranch_id=None):
    permission = PermissionCode.VINCULO_INVITE_CO_OWNER
    if ranch_id is None:
        candidates = inbox(actor)
    else:
        require_ranch_access(actor, ranch_id, permission, owner=True)
        candidates = RanchOwnerInvitation.objects.filter(ranch_id=ranch_id)
    invitation = candidates.filter(pk=invitation_id).first()
    if invitation is None:
        raise NotFound()
    kind = f'OWNER_INVITE_{action}'
    fingerprint, replay = operation_replay(actor, kind, values, invitation_id)
    ranch = lock_ranch(invitation.ranch_id)
    if ranch_id is None:
        actor = get_user_model().objects.select_for_update().get(pk=actor.pk)
        if not actor.is_active or actor.status != 'ACTIVE':
            raise NotAuthenticated()
        candidates = inbox(actor)
    else:
        require_ranch_access(actor, ranch_id, permission, owner=True)
    invitation = candidates.select_for_update().filter(pk=invitation_id).first()
    if invitation is None:
        raise NotFound()
    if action == 'CANCEL' and invitation.invited_by_id != actor.pk:
        raise PermissionDenied()
    if replay is not None:
        if 'invitation' in replay:
            return {**replay, 'invitation': with_invitation_phone(replay['invitation'], invitation, actor)}
        return with_invitation_phone(replay, invitation, actor)

    assert_version(invitation, values)
    now = timezone.now()
    allowed_states = {Status.PENDING, Status.EXPIRED} if action == 'RESEND' else {Status.PENDING}
    if invitation_status(invitation, now) not in allowed_states:
        raise StateConflict()
    before = invitation_audit_data(invitation, now)
    link = None
    if action == 'ACCEPT':
        require_grant(invitation.invited_by, ranch.pk, invitation.permissions)
        if Vinculo.objects.filter(ranch=ranch, user=actor, status='ACTIVE').exists():
            raise StateConflict()
        link = owner_link(actor, ranch, invitation.permissions, now)
        invitation.status = Status.ACCEPTED
        invitation.recipient = actor
        invitation.accepted_at = now
    elif action == 'REJECT':
        invitation.status = Status.REJECTED
        invitation.recipient = actor
    elif action == 'CANCEL':
        invitation.status = Status.CANCELLED
        invitation.cancelled_at = now
    else:
        require_grant(actor, ranch.pk, invitation.permissions)
        invitation.status = Status.PENDING
        invitation.expires_at = now + INVITATION_LIFETIME
        invitation.invited_by = actor

    invitation.version += 1
    invitation.updated_by = actor
    invitation.save()
    body = invitation_data(invitation, now, actor)
    if link is not None:
        body = {'invitation': body, 'membership': member_data(link)}
    operation = confirm_operation(actor, ranch, kind, values, fingerprint, invitation, body)
    audit_snapshot(
        invitation, 'CANCEL' if action == 'CANCEL' else 'UPDATE', actor, ranch, operation, request_id,
        invitation_audit_data(invitation, now), before=before, motivo=values.get('motivo', ''),
    )
    if link is not None:
        audit_owner_link(link, actor, ranch, operation, request_id)
    return body


@transaction.atomic
def revoke_owner(actor, ranch_id, member_id, values, request_id):
    kind = 'OWNER_REVOKE'
    permission = PermissionCode.VINCULO_REVOKE_CO_OWNER
    require_ranch_access(actor, ranch_id, permission, owner=True)
    fingerprint, replay = operation_replay(actor, kind, values, [ranch_id, member_id])
    ranch = lock_ranch(ranch_id)
    require_ranch_access(actor, ranch_id, permission, owner=True)
    link = Vinculo.objects.filter(pk=member_id, ranch=ranch, profile='OWNER').first()
    if link is None:
        raise NotFound()
    if actor.pk != ranch.official_owner_id or link.user_id == ranch.official_owner_id:
        raise PermissionDenied()
    if replay is not None:
        return replay

    assert_version(link, values)
    now = timezone.now()
    if link.status != 'ACTIVE' or link.valid_from > now or (link.valid_until and link.valid_until <= now):
        raise StateConflict()
    before = {'status': link.status, 'valid_until': link.valid_until, 'access_revision': link.access_revision}
    link.status = 'REVOKED'
    link.valid_until = now
    link.revocation_reason = values['motivo']
    link.access_revision += 1
    link.version += 1
    link.updated_by = actor
    link.save(update_fields=[
        'status', 'valid_until', 'revocation_reason', 'access_revision', 'version', 'updated_by', 'updated_at',
    ])
    body = member_data(link)
    operation = confirm_operation(actor, ranch, kind, values, fingerprint, link, body)
    audit_snapshot(link, 'REVOKE', actor, ranch, operation, request_id, {
        'status': link.status, 'valid_until': link.valid_until, 'access_revision': link.access_revision,
    }, before=before, motivo=values['motivo'])
    return body
