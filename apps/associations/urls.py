"""Rutas de API-013: afiliación, compartición y baja institucional (DOC-002 §1.6.4)."""

from django.urls import path

from apps.core import converters  # noqa: F401 - registra el convertidor ``uuid4``

from . import views

urlpatterns = [
    path('associations/', views.DirectorioAsociacionesView.as_view(), name='association-directory'),
    path('ranches/<uuid4:ranch_id>/affiliations/', views.AfiliacionesRanchoView.as_view(),
         name='ranch-affiliations'),
    path('ranches/<uuid4:ranch_id>/affiliations/<uuid4:affiliation_id>/withdraw/',
         views.BajaAfiliacionView.as_view(), name='ranch-affiliation-withdraw'),
    path('associations/<uuid4:association_id>/ranches/', views.RanchosAsociacionView.as_view(),
         name='association-ranches'),
    path('associations/<uuid4:association_id>/affiliation-requests/',
         views.SolicitudesAsociacionView.as_view(), name='association-affiliation-requests'),
    path('associations/<uuid4:association_id>/affiliation-requests/<uuid4:request_id>/resolve/',
         views.ResolverSolicitudView.as_view(), name='association-affiliation-request-resolve'),
    path('associations/<uuid4:association_id>/affiliation-requests/<uuid4:request_id>/confirm-withdrawal/',
         views.ConfirmarBajaView.as_view(), name='association-affiliation-request-confirm-withdrawal'),
    path('associations/<uuid4:association_id>/archives/<uuid4:affiliation_id>/',
         views.ArchivoAfiliacionView.as_view(), name='association-archive'),
]


from django.urls import path

from .views import AssociationMembersView
from apps.ranches.serializers import ReasonOperation
from .member_views import (InstitutionalInvitationActionView, InstitutionalInvitationsView,
                           InstitutionalAssignmentsView, InstitutionalRevokeView)


urlpatterns += [
    path("associations/<uuid:association_id>/member-invitations/", InstitutionalInvitationsView.as_view(), name="institutional-invitations"),
    path("associations/<uuid:association_id>/member-invitations/<uuid:invitation_id>/cancel/",
         InstitutionalInvitationActionView.as_view(action='CANCEL', serializer=ReasonOperation),
         name="institutional-invitation-cancel"),
    path("associations/<uuid:association_id>/member-invitations/<uuid:invitation_id>/resend/",
         InstitutionalInvitationActionView.as_view(action='RESEND'), name="institutional-invitation-resend"),
    path("associations/<uuid:association_id>/members/<uuid:member_id>/assignments/", InstitutionalAssignmentsView.as_view(), name="institutional-assignments"),
    path("associations/<uuid:association_id>/members/<uuid:member_id>/revoke/", InstitutionalRevokeView.as_view(), name="institutional-revoke"),
    path('associations/<uuid:association_id>/members/', AssociationMembersView.as_view(), name='association-members'),
]
