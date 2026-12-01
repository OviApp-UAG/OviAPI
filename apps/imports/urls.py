from django.urls import path

from .views import ImportConfirmView, ImportDetailView, ImportUnitsView, RanchImportsView

urlpatterns = [
    path("ranches/<uuid:ranch_id>/imports/", RanchImportsView.as_view(), name="ranch-imports"),
    path("ranches/<uuid:ranch_id>/imports/<uuid:import_id>/", ImportDetailView.as_view(), name="import-detail"),
    path("ranches/<uuid:ranch_id>/imports/<uuid:import_id>/units/", ImportUnitsView.as_view(), name="import-units"),
    path("ranches/<uuid:ranch_id>/imports/<uuid:import_id>/confirm/", ImportConfirmView.as_view(), name="import-confirm"),
]
