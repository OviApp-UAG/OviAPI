"""Internal account lifecycle operations. The HTTP adapters are pending."""

from dataclasses import dataclass
from typing import Protocol
from uuid import UUID

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotAuthenticated, NotFound, PermissionDenied, ValidationError

from core.exceptions import StateConflict
from core.models import Auditoria, Ranch, Vinculo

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
) -> Vinculo:
    """Revoke one ranch link and record its cutoff and audit in one transaction.

    Ownership, support suspension and privacy operations require their own
    workflow. All future writers affecting ranch ownership must coordinate on
    the same ranch row before changing the set of valid owners.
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
    if not User.objects.select_for_update().filter(
        pk=actor_id, status="ACTIVE", is_active=True,
    ).exists() or authorization.acting_session() != session:
        raise NotAuthenticated()
    at = timezone.now()
    actor_link = _current_ranch_links(ranch_id, at).filter(user_id=actor_id).first()
    if actor_link is None:
        raise NotFound()
    if actor_link.profile != "OWNER" or authorization.can_manage_members(identity, ranch_id) is not True:
        raise PermissionDenied()

    target = Vinculo.objects.select_for_update().filter(
        pk=link_id, ranch_id=ranch_id, scope_type="RANCH",
    ).first()
    if target is None:
        raise NotFound()
    if not isinstance(reason, str) or not 10 <= len(reason.strip()) <= 1000:
        raise ValidationError({"motivo": "Ingresa un motivo de 10 a 1000 caracteres."})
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
    target.status = "REVOKED"
    target.valid_until = at
    target.revocation_reason = reason.strip()
    target.access_revision += 1
    target.version += 1
    target.updated_by_id = actor_id
    target.save(update_fields=[
        "status", "valid_until", "revocation_reason", "access_revision", "version",
        "updated_by", "updated_at",
    ])
    Auditoria.objects.create(
        scope=str(ranch.id), resource_type="Vinculo", resource_id=target.id,
        action="REVOKE", actor_type="USER", actor_id=actor_id, recorded_at=at,
        before_version=previous_version, after_version=target.version,
        reason=target.revocation_reason,
    )
    return target
