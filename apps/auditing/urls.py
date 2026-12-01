from django.urls import path

from .views import AnimalHistoryView, RanchAuditEventsView

urlpatterns = [
    path("ranches/<uuid:ranch_id>/audit-events/", RanchAuditEventsView.as_view(), name="ranch-audit-events"),
]
