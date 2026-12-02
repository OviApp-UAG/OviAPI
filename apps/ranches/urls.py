from django.urls import path

from .serializers import OptionalReasonOperation, ReasonOperation
from .views import (
    CoOwnerRevokeView, InvitationActionView, MemberPermissionsView, OwnInvitationsView, RanchCollectionView, RanchDetailView,
    RanchInvitationsView, RanchMembersView,
)
from .views import PermissionProfilesView

urlpatterns = [
    path('permission-profiles/', PermissionProfilesView.as_view()),
    path('ranches/', RanchCollectionView.as_view(), name='ranch-list'),
    path('ranches/<uuid:ranch_id>/', RanchDetailView.as_view(), name='ranch-detail'),
    path('ranches/<uuid:ranch_id>/members/', RanchMembersView.as_view(), name='ranch-members'),
    path(
        'ranches/<uuid:ranch_id>/members/<uuid:member_id>/permissions/',
        MemberPermissionsView.as_view(), name='ranch-member-permissions',
    ),
    path('ranches/<uuid:ranch_id>/members/<uuid:member_id>/revoke/', CoOwnerRevokeView.as_view(), name='ranch-member-revoke'),
    path('ranches/<uuid:ranch_id>/invitations/', RanchInvitationsView.as_view(), name='ranch-invitations'),
    path(
        'ranches/<uuid:ranch_id>/invitations/<uuid:invitation_id>/cancel/',
        InvitationActionView.as_view(action='CANCEL', serializer=ReasonOperation), name='ranch-invitation-cancel',
    ),
    path(
        'ranches/<uuid:ranch_id>/invitations/<uuid:invitation_id>/resend/',
        InvitationActionView.as_view(action='RESEND'), name='ranch-invitation-resend',
    ),
    path('invitations/', OwnInvitationsView.as_view(), name='invitation-list'),
    path(
        'invitations/<uuid:invitation_id>/accept/',
        InvitationActionView.as_view(action='ACCEPT'), name='invitation-accept',
    ),
    path(
        'invitations/<uuid:invitation_id>/reject/',
        InvitationActionView.as_view(action='REJECT', serializer=OptionalReasonOperation), name='invitation-reject',
    ),
]
