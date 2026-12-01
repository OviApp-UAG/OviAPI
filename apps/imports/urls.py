from django.urls import path

from .birth_evidence import ImportBirthEvidenceView
from .views import ImportConfirmView, ImportDetailView, ImportUnitsView, RanchImportsView
from .templates import ImportTemplateView

urlpatterns = [
    path("ranches/<uuid:ranch_id>/imports/template/", ImportTemplateView.as_view(), name="import-template"),
    path("ranches/<uuid:ranch_id>/imports/", RanchImportsView.as_view(), name="ranch-imports"),
    path("ranches/<uuid:ranch_id>/imports/<uuid:import_id>/", ImportDetailView.as_view(), name="import-detail"),
    path("ranches/<uuid:ranch_id>/imports/<uuid:import_id>/units/", ImportUnitsView.as_view(), name="import-units"),
    path("ranches/<uuid:ranch_id>/imports/<uuid:import_id>/units/<uuid:unit_id>/evidence/",
         ImportBirthEvidenceView.as_view(), name="import-birth-evidence"),
    path("ranches/<uuid:ranch_id>/imports/<uuid:import_id>/confirm/", ImportConfirmView.as_view(), name="import-confirm"),
]
