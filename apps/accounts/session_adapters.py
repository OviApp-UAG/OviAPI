"""Server-owned adapters from API-006 sessions to API-007/API-008 policy inputs.

The prototype has password reauthentication but deliberately no OTP/TOTP. Therefore
these adapters can attest session identity and freshness, but never manufacture an
independent-factor/MFA assertion for a sensitive action.
"""

from datetime import timedelta

from django.contrib.auth import get_user_model

from . import services
from .contact_security import (
    ActingSession as ContactActingSession,
    EvidenceOrigin as ContactEvidenceOrigin,
    Reauthentication as ContactReauthentication,
)
from .models import SesionDispositivo
from .sensitive_action_policy import (
    ActingIdentity,
    ActingSession as PolicyActingSession,
    ActingSessionState,
    EvidenceOrigin as PolicyEvidenceOrigin,
    Factor,
    Freshness,
    OperationGrant,
    ReinforcedEvidence,
    TrustedAuthorizationContext,
)

REAUTHENTICATION_TTL = timedelta(minutes=5)
WEB_IDLE_TTL = timedelta(minutes=30)


def _live_session(request, *, user=None, session=None):
    user = user if user is not None else getattr(request, "user", None)
    session = session if session is not None else getattr(request, "auth", None)
    if not isinstance(user, get_user_model()) or not user.is_authenticated:
        return None
    if not isinstance(session, SesionDispositivo):
        return None
    current = services.now()
    live = SesionDispositivo.objects.select_related("user").filter(
        pk=session.pk,
        user_id=user.pk,
        status="ACTIVE",
        absolute_expires_at__gt=current,
        user__status="ACTIVE",
        user__is_active=True,
    ).first()
    if live is not None and live.client_type == "WEB" and current - live.last_user_activity_at >= WEB_IDLE_TTL:
        return None
    return live


def acting_session_for_contact_security(request):
    """Return API-007's identity only when request auth resolves to a live DB session."""
    session = _live_session(request)
    if session is None:
        return None
    return ContactActingSession(user_id=session.user.public_id, session_id=session.pk)


def reauthentication_for_contact_security(request):
    """Password reauthentication is recent evidence, but not an independent MFA factor."""
    acting = acting_session_for_contact_security(request)
    session = _live_session(request)
    if acting is None or session is None or session.reauthenticated_at is None:
        return None
    return ContactReauthentication(
        user_id=acting.user_id,
        session_id=acting.session_id,
        origin=ContactEvidenceOrigin.REAUTHENTICATION,
        authenticated_at=session.reauthenticated_at,
        independent_factor_verified=False,
    )


def reauthentication_freshness(request):
    """Shared API-007/API-008 recency rule, evaluated only with the service clock."""
    session = _live_session(request)
    if session is None or session.reauthenticated_at is None:
        return Freshness.UNKNOWN
    age = services.now() - session.reauthenticated_at
    if timedelta(0) <= age <= REAUTHENTICATION_TTL:
        return Freshness.CURRENT
    return Freshness.EXPIRED


def evidence_for_sensitive_policy(request):
    """Expose password-recheck provenance/freshness without asserting MFA.

    ``Factor.PASSWORD`` is intentionally not accepted by API-008's policy, which
    still requires a verified TOTP as an independent factor.
    """
    session = _live_session(request)
    if session is None:
        return None
    freshness = reauthentication_freshness(request)
    if freshness is Freshness.UNKNOWN:
        return None
    return ReinforcedEvidence(
        identity=ActingIdentity(account_id=session.user.public_id, session_id=session.pk),
        independent_factor=Factor.PASSWORD,
        origin=(PolicyEvidenceOrigin.REAUTHENTICATION if session.reauthenticated_at else PolicyEvidenceOrigin.UNKNOWN),
        freshness=freshness,
    )


def acting_session_for_sensitive_policy(request, *, user=None, session=None):
    user = user if user is not None else getattr(request, "user", None)
    session = session if session is not None else getattr(request, "auth", None)
    if not isinstance(user, get_user_model()) or not user.is_authenticated or not isinstance(session, SesionDispositivo):
        return None
    identity = ActingIdentity(account_id=user.public_id, session_id=session.pk)
    current = services.now()
    current_user = get_user_model().objects.filter(pk=user.pk).first()
    if current_user is None or current_user.status != "ACTIVE" or not current_user.is_active:
        state = ActingSessionState.ACCOUNT_UNAVAILABLE
    else:
        live_session = SesionDispositivo.objects.filter(
            pk=session.pk, user=current_user, status="ACTIVE", absolute_expires_at__gt=current,
        ).first()
        live = live_session is not None and not (
            live_session.client_type == "WEB"
            and current - live_session.last_user_activity_at >= WEB_IDLE_TTL
        )
        state = ActingSessionState.ACTIVE if live else ActingSessionState.SESSION_UNAVAILABLE
    return PolicyActingSession(identity=identity, state=state)


class SessionAuthorizationContext(TrustedAuthorizationContext):
    """API-008 bridge; no permission grant or TOTP evidence is fabricated in API-006."""

    def __init__(self, request, *, grant_reader=None):
        self.request = request
        self.grant_reader = grant_reader

    def acting_session(self):
        return acting_session_for_sensitive_policy(self.request)

    def grant_for(self, identity, operation):
        # Bind the grant to the same live identity/session used by this context.
        # A caller-supplied reader remains useful for trusted integrations/tests,
        # but the default path reads effective permissions from API-009.
        session = self.acting_session()
        if (
            session is None
            or session.state is not ActingSessionState.ACTIVE
            or session.identity != identity
        ):
            return None

        if self.grant_reader is None:
            from .access_policy import build_operation_grant
            from .credentials import DatabaseAccreditationReader

            grant = build_operation_grant(
                identity,
                operation,
                session=session,
                accreditation_reader=DatabaseAccreditationReader(),
                now=services.now(),
            )
        else:
            grant = self.grant_reader(identity, operation)

        if (
            not isinstance(grant, OperationGrant)
            or grant.identity != identity
            or grant.operation != operation
        ):
            return None
        return grant

    def evidence_for(self, identity):
        evidence = evidence_for_sensitive_policy(self.request)
        if evidence is None or evidence.identity != identity:
            return None
        return evidence
