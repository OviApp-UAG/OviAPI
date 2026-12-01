from django.urls import path

from .views import AssociationMembersView
from .member_views import InstitutionalInvitationsView, InstitutionalAssignmentsView, InstitutionalRevokeView


urlpatterns = [
    path("associations/<uuid:association_id>/member-invitations/", InstitutionalInvitationsView.as_view(), name="institutional-invitations"),
    path("associations/<uuid:association_id>/members/<uuid:member_id>/assignments/", InstitutionalAssignmentsView.as_view(), name="institutional-assignments"),
    path("associations/<uuid:association_id>/members/<uuid:member_id>/revoke/", InstitutionalRevokeView.as_view(), name="institutional-revoke"),
    path('associations/<uuid:association_id>/members/', AssociationMembersView.as_view(), name='association-members'),
]
