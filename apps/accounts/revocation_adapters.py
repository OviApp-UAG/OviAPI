"""Database-backed authorization for API-010 ranch membership revocations."""
from uuid import UUID

from apps.ranches.models import Vinculo
from .access_policy import PermissionCode, build_operation_grant, evaluate_access
from .credentials import DatabaseAccreditationReader
from .sensitive_action_policy import ActingIdentity, ActingSessionState, Scope, ScopeKind, SensitiveAction
from .session_adapters import SessionAuthorizationContext, _live_session


REVOCATION_PERMISSIONS = {
    'OWNER': PermissionCode.VINCULO_REVOKE_CO_OWNER,
    'WORKER': PermissionCode.VINCULO_MANAGE_WORKERS,
    'PRIVATE_VET': PermissionCode.VINCULO_MANAGE_VETS,
    'ASSOCIATION_VET': PermissionCode.VINCULO_MANAGE_VETS,
}


class RanchRevocationContext(SessionAuthorizationContext):
    def __init__(self, request, *, link_id):
        super().__init__(request)
        self.link_id = link_id

    def _bound_session(self, identity):
        live = _live_session(self.request)
        if live is None or identity != ActingIdentity(live.user.public_id, live.pk):
            return None
        return live

    def user_pk_for(self, identity):
        live = self._bound_session(identity)
        return live.user_id if live is not None else None

    def can_manage_members(self, identity, ranch_id):
        live = self._bound_session(identity)
        if live is None or not isinstance(ranch_id, UUID):
            return False
        # Read the locked target's current profile, never a profile from JSON.
        profile = Vinculo.objects.filter(
            pk=self.link_id, ranch_id=ranch_id, scope_type='RANCH',
        ).values_list('profile', flat=True).first()
        permission = REVOCATION_PERMISSIONS.get(profile)
        session = self.acting_session()
        if permission is None or session is None or session.state is not ActingSessionState.ACTIVE:
            return False
        return evaluate_access(
            live.user, Scope(ScopeKind.RANCH, ranch_id), permission,
            session=session, accreditation_reader=DatabaseAccreditationReader(),
        ).allowed

    def grant_for(self, identity, operation):
        live = self._bound_session(identity)
        target = Vinculo.objects.filter(pk=self.link_id, scope_type='RANCH').first()
        if (
            live is None or target is None or target.profile != 'OWNER'
            or operation.action is not SensitiveAction.CHANGE_OWNER
            or operation.scope != Scope(ScopeKind.RANCH, target.ranch_id)
            or operation.target_id != target.pk
            or not self.can_manage_members(identity, target.ranch_id)
        ):
            return None
        session = self.acting_session()
        if session is None or session.state is not ActingSessionState.ACTIVE:
            return None
        return build_operation_grant(
            identity, operation, session=session,
            accreditation_reader=DatabaseAccreditationReader(),
        )
