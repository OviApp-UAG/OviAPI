"""Internal rules for API-007. No HTTP, account writes or credential issuance.

Bindings use opaque destination references supplied by a trusted contact or
proof adapter. Adapters must use the same reference for the same destination
in a request and must never derive evidence from untrusted request flags.
Challenge state lives only in this instance. Production integration needs
durable, atomic consumption and invalidation alongside the account write.
"""

from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from enum import Enum, auto
from threading import Lock
from typing import Callable, Protocol
from uuid import UUID


CHALLENGE_TTL = timedelta(minutes=10)
MAX_ATTEMPTS = 5
REAUTHENTICATION_TTL = timedelta(minutes=5)


class Purpose(Enum):
    RECOVERY = auto()
    CHANGE_EMAIL = auto()
    CHANGE_PHONE = auto()


class RecoveryMethod(Enum):
    VERIFIED_EMAIL = auto()
    AUTHORIZED_ALTERNATIVE = auto()
    PHONE_SMS = auto()


class ChallengeState(Enum):
    PENDING = auto()
    REJECTED = auto()
    EXPIRED = auto()
    CONSUMED = auto()


class ProofResult(Enum):
    PROOF_VERIFIED = auto()
    REJECTED = auto()
    SERVICE_UNAVAILABLE = auto()
    REVOCATION_UNAVAILABLE = auto()


class AdapterUnavailable(Exception):
    """Expected operational failure from any proof adapter.

    Adapters translate known infrastructure failures to this type. Evaluation
    discards the exception without logging it or charging an attempt.
    Unexpected exceptions propagate as programming errors.
    """


class AlternativeEvidence(Enum):
    INSUFFICIENT = auto()
    INDEPENDENT_EVIDENCE_VERIFIED = auto()


@dataclass(frozen=True)
class ChallengeBinding:
    challenge_id: UUID
    user_id: UUID
    purpose: Purpose
    destination_id: UUID
    recovery_method: RecoveryMethod | None = None


class ProofVerifier(Protocol):
    def verifies(self, binding: ChallengeBinding) -> bool:
        """Check evidence for this attempt and exact binding."""


class VerifiedEmailLookup(Protocol):
    def verified_email_destination(self, user_id: UUID, at_issue: datetime) -> UUID | None:
        """Return the current email reference if already verified at issuance."""


class AlternativeRecoveryPolicy(Protocol):
    def evaluate_evidence(self, binding: ChallengeBinding) -> AlternativeEvidence:
        """Require sufficient independent identity evidence for this binding.

        Only an explicitly authorized policy can attest to this evidence.
        Phone or SMS possession alone must return INSUFFICIENT.
        """


class RevocationCapability(Protocol):
    def can_revoke_account_sessions(self, user_id: UUID) -> bool:
        """Check availability only. Actual revocation belongs to finalization."""


@dataclass(frozen=True)
class ActingSession:
    """Identity of the active session resolved by a server-owned adapter.

    API-006 must supply this from verified authentication and live session
    state, or supply None if the session cannot be verified.
    """

    user_id: UUID
    session_id: UUID


class EvidenceOrigin(Enum):
    REAUTHENTICATION = auto()
    REFRESH = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class Reauthentication:
    """Server-attested evidence for the session that performed the check.

    API-006 must attest provenance, time and the verified independent factor.
    Neither this evidence nor ActingSession may be built from request fields.
    """

    user_id: UUID
    session_id: UUID
    origin: EvidenceOrigin
    authenticated_at: datetime
    independent_factor_verified: bool

    def permits(self, acting_session: ActingSession, now: datetime) -> bool:
        return (
            isinstance(acting_session.session_id, UUID)
            and isinstance(self.session_id, UUID)
            and self.session_id == acting_session.session_id
            and isinstance(acting_session.user_id, UUID)
            and self.user_id == acting_session.user_id
            and self.origin is EvidenceOrigin.REAUTHENTICATION
            and self.independent_factor_verified is True
            and isinstance(self.authenticated_at, datetime)
            and self.authenticated_at.utcoffset() is not None
            and now.utcoffset() is not None
            and timedelta(0)
            <= now.astimezone(timezone.utc) - self.authenticated_at.astimezone(timezone.utc)
            <= REAUTHENTICATION_TTL
        )


@dataclass
class _ChallengeProgress:
    state: ChallengeState = ChallengeState.PENDING
    attempts: int = 0
    lock: Lock = field(default_factory=Lock)


@dataclass(frozen=True)
class Challenge:
    binding: ChallengeBinding
    issued_at: datetime
    _progress: _ChallengeProgress = field(
        default_factory=_ChallengeProgress, init=False, repr=False, compare=False,
    )

    @property
    def state(self) -> ChallengeState:
        return self._progress.state

    @property
    def attempts(self) -> int:
        return self._progress.attempts

    def _evaluate(
        self, presented: ChallengeBinding, now: datetime,
        verify: Callable[[ChallengeBinding], bool | None], revocation: RevocationCapability | None,
    ) -> ProofResult:
        with self._progress.lock:
            if self.state is not ChallengeState.PENDING or presented != self.binding:
                return ProofResult.REJECTED
            if now >= self.issued_at + CHALLENGE_TTL:
                self._progress.state = ChallengeState.EXPIRED
                return ProofResult.REJECTED
            if now < self.issued_at:
                return ProofResult.REJECTED
            try:
                if revocation is None or not revocation.can_revoke_account_sessions(self.binding.user_id):
                    return ProofResult.REVOCATION_UNAVAILABLE
                evidence_verified = verify(self.binding)
            except AdapterUnavailable:
                return ProofResult.SERVICE_UNAVAILABLE
            if evidence_verified is None:
                # An ineligible destination did not reach the proof verifier.
                return ProofResult.REJECTED
            if not evidence_verified:
                self._progress.attempts += 1
                if self.attempts == MAX_ATTEMPTS:
                    self._progress.state = ChallengeState.REJECTED
                return ProofResult.REJECTED
            self._progress.state = ChallengeState.CONSUMED
            return ProofResult.PROOF_VERIFIED


@dataclass(frozen=True)
class RecoveryRequest:
    user_id: UUID
    method: RecoveryMethod
    challenge: Challenge

    def evaluate(
        self, presented: ChallengeBinding, now: datetime, *,
        email_lookup: VerifiedEmailLookup | None = None,
        verifier: ProofVerifier | None = None,
        alternative_policy: AlternativeRecoveryPolicy | None = None,
        revocation: RevocationCapability | None = None,
    ) -> ProofResult:
        """Evaluate evidence only. Failed adapters leave attempts unchanged."""
        binding = self.challenge.binding
        if (
            binding.user_id != self.user_id
            or binding.purpose is not Purpose.RECOVERY
            or binding.recovery_method is not self.method
        ):
            return ProofResult.REJECTED
        if self.method is RecoveryMethod.VERIFIED_EMAIL:
            if email_lookup is None or verifier is None:
                return ProofResult.REJECTED

            def verify(candidate: ChallengeBinding) -> bool | None:
                verified_destination = email_lookup.verified_email_destination(
                    self.user_id, self.challenge.issued_at,
                )
                if verified_destination is None or verified_destination != candidate.destination_id:
                    return None
                return verifier.verifies(candidate)
        elif self.method is RecoveryMethod.AUTHORIZED_ALTERNATIVE and alternative_policy is not None:

            def verify(candidate: ChallengeBinding) -> bool:
                return (
                    alternative_policy.evaluate_evidence(candidate)
                    is AlternativeEvidence.INDEPENDENT_EVIDENCE_VERIFIED
                )
        else:
            return ProofResult.REJECTED
        return self.challenge._evaluate(presented, now, verify, revocation)


@dataclass(frozen=True)
class ContactChangeRequest:
    user_id: UUID
    kind: Purpose
    new_destination_id: UUID
    challenge: Challenge

    def evaluate(
        self, presented: ChallengeBinding, now: datetime, *,
        acting_session: ActingSession | None = None,
        reauthentication: Reauthentication | None = None,
        verifier: ProofVerifier | None = None,
        revocation: RevocationCapability | None = None,
    ) -> ProofResult:
        """Evaluate evidence only. Failed adapters leave attempts unchanged."""
        binding = self.challenge.binding
        if (
            self.kind not in (Purpose.CHANGE_EMAIL, Purpose.CHANGE_PHONE)
            or binding.user_id != self.user_id
            or binding.purpose is not self.kind
            or binding.recovery_method is not None
            or binding.destination_id != self.new_destination_id
            or not isinstance(acting_session, ActingSession)
            or acting_session.user_id != self.user_id
            or not isinstance(reauthentication, Reauthentication)
            or not reauthentication.permits(acting_session, now)
            or verifier is None
        ):
            return ProofResult.REJECTED
        return self.challenge._evaluate(presented, now, verifier.verifies, revocation)
