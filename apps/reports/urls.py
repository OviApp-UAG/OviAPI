from django.urls import path

from .views import ExportCollectionView, ExportDetailView, ExportDownloadView

urlpatterns = [
    path("ranches/<uuid:ranch_id>/exports/", ExportCollectionView.as_view(), name="export-collection"),
    path("ranches/<uuid:ranch_id>/exports/<uuid:export_id>/", ExportDetailView.as_view(), name="export-detail"),
    path("ranches/<uuid:ranch_id>/exports/<uuid:export_id>/download/", ExportDownloadView.as_view(), name="export-download"),
]

from .views import IndicatorsView
urlpatterns.append(path("ranches/<uuid:ranch_id>/indicators/", IndicatorsView.as_view(), name="indicators"))
