"""Internal API-008 decision policy for SRS 2.5 and ADR-004.

The calling service supplies a server-resolved operation. Only server-owned
adapters may supply the acting session, access grant and reinforced evidence.
These types describe policy inputs, not HTTP payloads or a session model.
"""

from dataclasses import dataclass
from enum import Enum, auto
from typing import Protocol
from uuid import UUID


class SensitiveAction(Enum):
    CHANGE_CONTACT = auto()
    CHANGE_OWNER = auto()
    CHANGE_CREDENTIAL = auto()
    AUTHORIZE_TRANSFER = auto()
    AUTHORIZE_SENSITIVE_FINANCIAL = auto()


class ScopeKind(Enum):
    ACCOUNT = auto()
    RANCH = auto()
    ASSOCIATION = auto()


@dataclass(frozen=True)
class Scope:
    kind: ScopeKind
    id: UUID


@dataclass(frozen=True)
class SensitiveOperation:
    """Operation and resource resolved by the owning business service.

    For contact and credential changes, target_id identifies the account being
    modified. Other actions identify the resource resolved by their service.
    """

    action: SensitiveAction
    scope: Scope
    target_id: UUID


@dataclass(frozen=True)
class ActingIdentity:
    account_id: UUID
    session_id: UUID


class ActingSessionState(Enum):
    ACTIVE = auto()
    ACCOUNT_UNAVAILABLE = auto()
    SESSION_UNAVAILABLE = auto()
    REVOKED = auto()


@dataclass(frozen=True)
class ActingSession:
    identity: ActingIdentity
    state: ActingSessionState


@dataclass(frozen=True)
class OperationGrant:
    identity: ActingIdentity
    operation: SensitiveOperation


class Factor(Enum):
    AUTHENTICATOR_TOTP = auto()
    SMS = auto()
    PASSWORD = auto()


class EvidenceOrigin(Enum):
    REAUTHENTICATION = auto()
    REFRESH = auto()
    UNKNOWN = auto()


class Freshness(Enum):
    CURRENT = auto()
    EXPIRED = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class ReinforcedEvidence:
    identity: ActingIdentity
    independent_factor: Factor
    origin: EvidenceOrigin
    freshness: Freshness


class TrustedAuthorizationContext(Protocol):
    """Server-owned readers. Missing or unavailable inputs return None.

    API-006 supplies the acting session and evidence provenance. Its adapter
    must derive freshness from the shared API-007 reauthentication rule, using
    server time, and attest TOTP only after verifying an independent factor.
    Never build these values from client claims. The business service grants
    only the exact operation after checking its current scope and permission.
    """

    def acting_session(self) -> ActingSession | None:
        """Read the authenticated session, including current account status."""

    def grant_for(self, identity: ActingIdentity, operation: SensitiveOperation) -> OperationGrant | None:
        """Read effective permissions for this exact operation and actor."""

    def evidence_for(self, identity: ActingIdentity) -> ReinforcedEvidence | None:
        """Read verified evidence and its shared freshness decision."""


class PolicyDecision(Enum):
    """Internal assessment only. Compare decisions explicitly."""

    DENIED = auto()
    INTERNAL_CHECK_PASSED = auto()

    def __bool__(self) -> bool:
        raise TypeError("Compare PolicyDecision explicitly")


def evaluate_sensitive_operation(
    operation: SensitiveOperation, *, context: TrustedAuthorizationContext | None = None,
) -> PolicyDecision:
    """Evaluate the supplied context without authorizing or executing a write.

    A positive result cannot replace checks of the live session, MFA, scope
    and effective permissions within the transaction that performs the change.
    """
    if context is None or not isinstance(operation.action, SensitiveAction):
        return PolicyDecision.DENIED

    session = context.acting_session()
    if session is None or session.state is not ActingSessionState.ACTIVE:
        return PolicyDecision.DENIED

    identity = session.identity
    if not isinstance(identity.account_id, UUID) or not isinstance(identity.session_id, UUID):
        return PolicyDecision.DENIED
    if operation.action in (SensitiveAction.CHANGE_CONTACT, SensitiveAction.CHANGE_CREDENTIAL):
        if (
            operation.scope != Scope(ScopeKind.ACCOUNT, identity.account_id)
            or operation.target_id != identity.account_id
        ):
            return PolicyDecision.DENIED

    grant = context.grant_for(identity, operation)
    if grant is None or grant.identity != identity or grant.operation != operation:
        return PolicyDecision.DENIED

    evidence = context.evidence_for(identity)
    if (
        evidence is None
        or evidence.identity != identity
        or evidence.independent_factor is not Factor.AUTHENTICATOR_TOTP
        or evidence.origin is not EvidenceOrigin.REAUTHENTICATION
        or evidence.freshness is not Freshness.CURRENT
    ):
        return PolicyDecision.DENIED
    return PolicyDecision.INTERNAL_CHECK_PASSED
