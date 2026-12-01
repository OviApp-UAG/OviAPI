from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotAuthenticated, NotFound, PermissionDenied

from apps.accounts.access_policy import (
    PermissionCode, ProfileCode, effective_vinculo_permissions, evaluate_access, vinculo_is_active,
)
from apps.accounts.sensitive_action_policy import Scope, ScopeKind
from apps.accounts.serializers import instant
from apps.ranches.models import Vinculo
from apps.ranches.services import PROFILE_PUBLIC, base_data
from apps.ranches.views import RanchAPIView, options

from .models import Association


INSTITUTIONAL_PROFILES = (
    ProfileCode.ASSOCIATION_ADMIN.value,
    ProfileCode.EVALUATOR_TECH.value,
    ProfileCode.ASSOCIATION_VET.value,
)
PUBLIC_PROFILES = {PROFILE_PUBLIC.get(profile.value, profile.value): profile.value for profile in ProfileCode}


def institutional_member_data(link, now):
    permissions = effective_vinculo_permissions(link) if vinculo_is_active(link, now) else ()
    return {
        **base_data(link),
        'user_id': str(link.user.public_id),
        'profile': PROFILE_PUBLIC.get(link.profile, link.profile),
        'permissions': sorted(permission.value for permission in permissions),
        'status': link.status,
        'valid_from': instant(link.valid_from),
        'valid_until': instant(link.valid_until),
        'ranch_ids': sorted(str(value) for value in link.delegated_ranches.values_list('id', flat=True)),
    }


class AssociationMembersView(RanchAPIView):
    filters = {
        'profile': options(PUBLIC_PROFILES),
        'status': options(dict(Vinculo.STATUS_CHOICES)),
    }

    @transaction.atomic
    def get(self, request, association_id):
        if not Association.objects.filter(pk=association_id, status='ACTIVE').exists():
            raise NotFound()

        members = Vinculo.objects.filter(scope_type='ASSOCIATION', association_id=association_id)
        # API-009 grant/revoke locks the same row. Hold only the actor's active
        # link until the filtered page and its public representation are materialized.
        actor_link = members.select_for_update(of=('self',)).filter(user=request.user, status='ACTIVE').first()
        if actor_link is None:
            raise NotFound()
        now = timezone.now()

        decision = evaluate_access(
            request.user, Scope(ScopeKind.ASSOCIATION, association_id), PermissionCode.VINCULO_READ,
            session=getattr(request, 'acting_session', None),
            required_profile=ProfileCode.ASSOCIATION_ADMIN, now=now,
        )
        if not decision.allowed:
            if decision.http_status == 404:
                raise NotFound()
            if decision.http_status == 401:
                raise NotAuthenticated()
            raise PermissionDenied()

        queryset = members.filter(profile__in=INSTITUTIONAL_PROFILES).select_related('user')
        profile = request.query_params.get('profile')
        if profile in PUBLIC_PROFILES:
            queryset = queryset.filter(profile=PUBLIC_PROFILES[profile])
        status = request.query_params.get('status')
        if status in dict(Vinculo.STATUS_CHOICES):
            queryset = queryset.filter(status=status)
        return self.page(queryset, lambda link: institutional_member_data(link, now))
