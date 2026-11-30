from django.urls import path

from .views import AssociationMembersView


urlpatterns = [
    path('associations/<uuid:association_id>/members/', AssociationMembersView.as_view(), name='association-members'),
]
