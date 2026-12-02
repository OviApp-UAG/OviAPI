from django.urls import path
from .views import AnimalCollectionView, AnimalDetailView, InventoryView, GenealogyView, ExternalAncestorView, CompletionView
from .views import AnimalCatalogView
from apps.auditing.views import AnimalHistoryView
from .captures import CorralAssignmentView
from .corrals import CorralsView, CorralDetailsView
from .identification_views import AnimalIdentifiersView, FolioCorrectionView
from .identifier_requests import IdentifierRequestsView, IdentifierResolveView
from .weaning_config import WeaningApplyView, WeaningPreviewsView, WeaningRecordsView, WeaningSettingsView
from .weight_milestones import WeightCorrectionView, WeightRecordsView

from .transfer_views import (
    MovementCorrectionsView, MovementResolutionView, TransferCollectionView, TransferDetailView, TransferActionView,
)

urlpatterns = [
    path('ranches/<uuid:ranch_id>/movement-corrections/', MovementCorrectionsView.as_view()),
    path('ranches/<uuid:ranch_id>/movement-corrections/<uuid:correction_id>/resolve/', MovementResolutionView.as_view()),
    path('ranches/<uuid:ranch_id>/transfers/', TransferCollectionView.as_view()),
    path('ranches/<uuid:ranch_id>/transfers/<uuid:proposal_id>/', TransferDetailView.as_view()),
    path('ranches/<uuid:ranch_id>/transfers/<uuid:proposal_id>/<str:action>/', TransferActionView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/weights/', WeightRecordsView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/weights/<uuid:measurement_id>/corrections/', WeightCorrectionView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/corral-assignments/', CorralAssignmentView.as_view()),
    path('ranches/<uuid:ranch_id>/corrals/', CorralsView.as_view()),
    path('ranches/<uuid:ranch_id>/corrals/<uuid:corral_id>/', CorralDetailsView.as_view()),
    path('catalogs/', AnimalCatalogView.as_view()),
    path('ranches/<uuid:ranch_id>/weanings/', WeaningRecordsView.as_view()),
    path('ranches/<uuid:ranch_id>/weaning-settings/', WeaningSettingsView.as_view()),
    path('ranches/<uuid:ranch_id>/weaning-settings/previews/', WeaningPreviewsView.as_view()),
    path('ranches/<uuid:ranch_id>/weaning-settings/apply/', WeaningApplyView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/', AnimalCollectionView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/', AnimalDetailView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/folio-corrections/', FolioCorrectionView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/identifiers/', AnimalIdentifiersView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/identifier-requests/', IdentifierRequestsView.as_view()),
    path('ranches/<uuid:ranch_id>/identifier-requests/<uuid:identifier_request_id>/resolve/', IdentifierResolveView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/history/', AnimalHistoryView.as_view(), name='animal-history'),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/genealogy/', GenealogyView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/completions/', CompletionView.as_view()),
    path('ranches/<uuid:ranch_id>/external-ancestors/', ExternalAncestorView.as_view()),
    path('ranches/<uuid:ranch_id>/inventory/', InventoryView.as_view()),
    path('ranches/<uuid:ranch_id>/reports/inventory/', InventoryView.as_view()),
]
