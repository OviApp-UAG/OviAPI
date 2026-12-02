from django.urls import path
from .views import AnimalCollectionView, AnimalDetailView, InventoryView, GenealogyView, ExternalAncestorView, CompletionView
from .weaning import WeaningsView
from .weaning_config import WeaningApplyView, WeaningPreviewsView, WeaningRecordsView, WeaningSettingsView
from .views import AnimalCatalogView
from apps.auditing.views import AnimalHistoryView
from .captures import WeightsView, CorralAssignmentView

urlpatterns = [
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/weights/', WeightsView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/corral-assignments/', CorralAssignmentView.as_view()),
    path('catalogs/', AnimalCatalogView.as_view()),
    # API-038: la consulta GET se agrega en la misma ruta; el POST sigue siendo el de WeaningsView.
    path('ranches/<uuid:ranch_id>/weanings/', WeaningRecordsView.as_view()),
    path('ranches/<uuid:ranch_id>/weaning-settings/', WeaningSettingsView.as_view()),
    path('ranches/<uuid:ranch_id>/weaning-settings/previews/', WeaningPreviewsView.as_view()),
    path('ranches/<uuid:ranch_id>/weaning-settings/apply/', WeaningApplyView.as_view()),
    path('ranches/<uuid:ranch_id>/weanings/', WeaningsView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/', AnimalCollectionView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/', AnimalDetailView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/history/', AnimalHistoryView.as_view(), name='animal-history'),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/genealogy/', GenealogyView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/completions/', CompletionView.as_view()),
    path('ranches/<uuid:ranch_id>/external-ancestors/', ExternalAncestorView.as_view()),
    path('ranches/<uuid:ranch_id>/inventory/', InventoryView.as_view()),
    path('ranches/<uuid:ranch_id>/reports/inventory/', InventoryView.as_view()),
]
