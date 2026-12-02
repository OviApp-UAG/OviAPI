from django.urls import path

from .views import ExportCollectionView, ExportDetailView, ExportDownloadView, ExportPartView

urlpatterns = [
    path("ranches/<uuid:ranch_id>/exports/", ExportCollectionView.as_view(), name="export-collection"),
    path("ranches/<uuid:ranch_id>/exports/<uuid:export_id>/", ExportDetailView.as_view(), name="export-detail"),
    path("ranches/<uuid:ranch_id>/exports/<uuid:export_id>/download/", ExportDownloadView.as_view(), name="export-download"),
    path("ranches/<uuid:ranch_id>/exports/<uuid:export_id>/download/<str:token>/", ExportPartView.as_view(), name="export-part"),
    path("associations/<uuid:association_id>/ranches/<uuid:ranch_id>/exports/<uuid:export_id>/", ExportDetailView.as_view(), name="institutional-export-detail"),
    path("associations/<uuid:association_id>/ranches/<uuid:ranch_id>/exports/<uuid:export_id>/download/", ExportDownloadView.as_view(), name="institutional-export-download"),
    path("associations/<uuid:association_id>/ranches/<uuid:ranch_id>/exports/<uuid:export_id>/download/<str:token>/", ExportPartView.as_view(), name="institutional-export-part"),
]

from .views import IndicatorsView
urlpatterns.append(path("ranches/<uuid:ranch_id>/indicators/", IndicatorsView.as_view(), name="indicators"))
urlpatterns.append(path("associations/<uuid:association_id>/ranches/<uuid:ranch_id>/indicators/", IndicatorsView.as_view(), name="institutional-indicators"))
