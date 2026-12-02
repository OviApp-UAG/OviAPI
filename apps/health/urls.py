from django.urls import path
from apps.accounts.access_policy import PermissionCode as P
from apps.animals.weaning_alert_views import WeaningAlertAcknowledgementView
from .views import TreatmentsView, AlertsView, FactView, ExternalExitView, HealthProductsView, HealthProductDetailView, AssessmentsView
from .views import TreatmentCorrectionView, MissingResolutionView
from .death_views import DeathAnnulView, DeathCorrectionView, DeathsView
from .batches import TreatmentBatchDetailView, TreatmentBatchesView

urlpatterns = [
    path('ranches/<uuid:ranch_id>/treatment-batches/', TreatmentBatchesView.as_view()),
    path('ranches/<uuid:ranch_id>/treatment-batches/<uuid:batch_id>/', TreatmentBatchDetailView.as_view()),
    path('health-products/', HealthProductsView.as_view()),
    path('health-products/<uuid:product_id>/', HealthProductDetailView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/treatments/', TreatmentsView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/treatments/<uuid:treatment_id>/corrections/', TreatmentCorrectionView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/missing-reports/<uuid:report_id>/resolve/', MissingResolutionView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/deaths/', DeathsView.as_view(kind='DEATH', permission=P.MORTALITY_CAPTURE)),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/deaths/<uuid:death_id>/corrections/', DeathCorrectionView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/deaths/<uuid:death_id>/annul/', DeathAnnulView.as_view()),
    path('ranches/<uuid:ranch_id>/alerts/', AlertsView.as_view()),
    path('ranches/<uuid:ranch_id>/alerts/<str:alert_id>/acknowledge/', WeaningAlertAcknowledgementView.as_view()),
    path('ranches/<uuid:ranch_id>/external-exits/', ExternalExitView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/reproductive-evaluations/', AssessmentsView.as_view()),
]
for route, kind, permission in [
    ('missing-reports', 'MISSING', P.MORTALITY_CAPTURE),
    ('isolations', 'ISOLATION', P.ISOLATION_CAPTURE), ('reintegrations', 'REINTEGRATION', P.ISOLATION_CAPTURE),
]:
    urlpatterns.append(path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/' + route + '/', FactView.as_view(kind=kind, permission=permission)))
