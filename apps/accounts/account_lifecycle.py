"""Transactional account closure and ranch-link revocation lifecycle services."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotAuthenticated, NotFound, PermissionDenied, ValidationError

from apps.auditing.services import (
    MotivoInvalido,
    ambito_cuenta,
    ambito_rancho,
    normalizar_motivo,
    recurso_de,
    registrar_auditoria,
)
from apps.core.exceptions import StateConflict, VersionConflict
from apps.ranches.models import Ranch, Vinculo

from .models import User
from .sensitive_action_policy import (
    ActingIdentity,
    ActingSession,
    ActingSessionState,
    PolicyDecision,
    Scope,
    ScopeKind,
    SensitiveAction,
    SensitiveOperation,
    TrustedAuthorizationContext,
    evaluate_sensitive_operation,
)


@transaction.atomic
def disassociate_account(*, user_id, actor, reason, request_id=None):
    """Close a personal account while preserving its permanent identity and history.

    Ranch links and business records remain intact; the neutral account label makes
    existing animal/audit authorship non-identifying. Active sessions and refresh
    credentials are revoked in the same transaction as the personal-data treatment.
    """
    user = User.objects.select_for_update().filter(pk=user_id).first()
    if user is None:
        return None
    current = timezone.now()
    before_version = user.version
    before = {
        "nombre": None, "email": None, "phone": None, "credentials": None,
        "status": user.status, "is_active": user.is_active,
    }
    user.nombre = "Usuario disociado"
    user.first_name = ""
    user.last_name = ""
    user.email = ""
    user.phone = None
    user.phone_verified = False
    user.phone_verified_at = None
    user.email_verified = False
    user.email_verified_at = None
    user.set_unusable_password()
    user.status = "CLOSED"
    user.is_active = False
    user.closed_at = user.closed_at or current
    user.version += 1
    user.save(update_fields=[
        "nombre", "first_name", "last_name", "email", "phone", "phone_verified", "phone_verified_at",
        "email_verified", "email_verified_at", "password", "status", "is_active",
        "closed_at", "version", "updated_at",
    ])

    from .models import SesionDispositivo, TokenRenovacion
    sessions = list(SesionDispositivo.objects.select_for_update().filter(
        user=user, status="ACTIVE",
    ).order_by("id"))
    for session in sessions:
        session.status = "REVOKED"
        session.revoked_at = current
        session.revocation_reason = "PRIVACY_CANCELLATION"
        session.save(update_fields=["status", "revoked_at", "revocation_reason"])
        TokenRenovacion.objects.filter(session=session, revoked_at__isnull=True).update(revoked_at=current)

    registrar_auditoria(
        ambito=ambito_cuenta(user), recurso=recurso_de(user), accion="CLOSE", actor=actor,
        request_id=request_id, motivo=reason, version_antes=before_version,
        version_despues=user.version, hora_efectiva=current,
        antes=before,
        despues={"nombre": None, "email": None, "phone": None, "credentials": None,
                 "status": user.status, "is_active": user.is_active},
        sensibles={"nombre", "email", "phone", "credentials"},
    )
    from .models import DesafioVerificacion
    DesafioVerificacion.objects.filter(user=user, status='PENDING').update(status='SUPERSEDED')
    return user


class RanchRevocationAuthorization(TrustedAuthorizationContext, Protocol):
    """Server-owned adapters for API-006, API-008 and API-009.

    Resolve the verified session's canonical account to a Django PK. The
    management permission must be evaluated for the same live session and
    ranch from the current profile and concession. No request claims qualify.
    """

    def user_pk_for(self, identity: ActingIdentity) -> int | None: ...

    def can_manage_members(self, identity: ActingIdentity, ranch_id: UUID) -> bool: ...


@dataclass(frozen=True)
class _BoundAuthorization:
    session: ActingSession
    source: RanchRevocationAuthorization

    def acting_session(self):
        return self.session

    def grant_for(self, identity, operation):
        return self.source.grant_for(identity, operation)

    def evidence_for(self, identity):
        return self.source.evidence_for(identity)


def _current_ranch_links(ranch_id, at):
    return Vinculo.objects.filter(
        ranch_id=ranch_id, scope_type="RANCH", status="ACTIVE", valid_from__lte=at,
    ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=at))


@transaction.atomic
def revoke_ranch_link(
    *, ranch_id: UUID, link_id: UUID, reason: str,
    authorization: RanchRevocationAuthorization,
    base_version: int | None = None, record_operation=None, request_id=None,
) -> Vinculo:
    """Revoke one ranch link and record its cutoff and audit in one transaction.

    Ownership, support suspension and privacy operations require their own
    workflow. All future writers affecting ranch ownership must coordinate on
    the same ranch row before changing the set of valid owners.

    The HTTP adapter supplies base_version and a server-owned record_operation
    callback so the confirmed receipt is available to this same audit event.
    No callback or audit failure may commit the membership change on its own.
    """
    session = authorization.acting_session()
    if (
        not isinstance(session, ActingSession)
        or session.state is not ActingSessionState.ACTIVE
        or not isinstance(session.identity, ActingIdentity)
        or not isinstance(session.identity.account_id, UUID)
        or not isinstance(session.identity.session_id, UUID)
    ):
        raise NotAuthenticated()
    identity = session.identity
    actor_id = authorization.user_pk_for(identity)
    actor = User.objects.filter(pk=actor_id).first() if type(actor_id) is int else None
    if actor is None or not actor.allows_protected_access:
        raise NotAuthenticated()

    if not _current_ranch_links(ranch_id, timezone.now()).filter(user_id=actor_id).exists():
        raise NotFound()
    ranch = Ranch.objects.select_for_update().filter(pk=ranch_id).first()
    if ranch is None:
        raise NotFound()
    # API-011 takes the ranch first. API-009 takes links in ascending ID order.
    # Lock the relevant links in that same order before locking the actor.
    locked_links = list(
        Vinculo.objects.select_for_update()
        .filter(ranch_id=ranch_id, scope_type="RANCH")
        .filter(Q(user_id=actor_id) | Q(pk=link_id))
        .order_by("id")
    )
    if not User.objects.select_for_update(no_key=True).filter(
        pk=actor_id, status="ACTIVE", is_active=True,
    ).exists() or authorization.acting_session() != session:
        raise NotAuthenticated()
    at = timezone.now()
    actor_link = _current_ranch_links(ranch_id, at).filter(user_id=actor_id).first()
    if actor_link is None:
        raise NotFound()
    if actor_link.profile != "OWNER" or authorization.can_manage_members(identity, ranch_id) is not True:
        raise PermissionDenied()

    target = next((link for link in locked_links if link.pk == link_id), None)
    if target is None:
        raise NotFound()
    if base_version is not None and target.version != base_version:
        raise VersionConflict()
    try:
        reason = normalizar_motivo(reason, requerido=True)
    except MotivoInvalido as exc:
        raise ValidationError({"motivo": str(exc)}) from exc
    if target.status != "ACTIVE" or target.valid_from > at or (
        target.valid_until is not None and target.valid_until <= at
    ):
        raise StateConflict()
    if target.user_id == ranch.official_owner_id:
        if actor_id != ranch.official_owner_id:
            raise PermissionDenied()
        raise StateConflict()
    if target.profile == "OWNER":
        if actor_id != ranch.official_owner_id:
            raise PermissionDenied()
        operation = SensitiveOperation(
            SensitiveAction.CHANGE_OWNER, Scope(ScopeKind.RANCH, ranch.id), target.id,
        )
        if evaluate_sensitive_operation(
            operation, context=_BoundAuthorization(session, authorization),
        ) is not PolicyDecision.INTERNAL_CHECK_PASSED:
            raise PermissionDenied()

    previous_version = target.version
    before = {
        "status": target.status,
        "valid_until": target.valid_until,
        "access_revision": target.access_revision,
    }
    target.status = "REVOKED"
    target.valid_until = at
    target.revocation_reason = reason
    target.access_revision += 1
    target.version += 1
    target.updated_by_id = actor_id
    target.save(update_fields=[
        "status", "valid_until", "revocation_reason", "access_revision", "version",
        "updated_by", "updated_at",
    ])
    operation = record_operation(target) if record_operation is not None else None
    registrar_auditoria(
        ambito=ambito_rancho(ranch),
        recurso=recurso_de(target),
        accion="REVOKE",
        actor=actor,
        operacion=operation,
        request_id=request_id,
        motivo=target.revocation_reason,
        version_antes=previous_version,
        version_despues=target.version,
        hora_efectiva=at,
        antes=before,
        despues={field: getattr(target, field) for field in before},
    )
    return target
