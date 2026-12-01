from django.urls import path

from .views import AnimalHistoryView, RanchAuditEventsView

urlpatterns = [
    path("associations/<uuid:association_id>/ranches/<uuid:ranch_id>/audit-events/", RanchAuditEventsView.as_view(),
         name="institutional-ranch-audit-events"),
    path("ranches/<uuid:ranch_id>/audit-events/", RanchAuditEventsView.as_view(), name="ranch-audit-events"),
]
