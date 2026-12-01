from django.urls import path
from .views import AnimalCollectionView, AnimalDetailView, InventoryView, GenealogyView, ExternalAncestorView, CompletionView
from .weaning import WeaningsView
from .views import AnimalCatalogView
from .identification_views import AnimalIdentifiersView, FolioCorrectionView

urlpatterns = [
    path('catalogs/', AnimalCatalogView.as_view()),
    path('ranches/<uuid:ranch_id>/weanings/', WeaningsView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/', AnimalCollectionView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/', AnimalDetailView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/genealogy/', GenealogyView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/completions/', CompletionView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/folio-corrections/', FolioCorrectionView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/identifiers/', AnimalIdentifiersView.as_view()),
    path('ranches/<uuid:ranch_id>/external-ancestors/', ExternalAncestorView.as_view()),
    path('ranches/<uuid:ranch_id>/inventory/', InventoryView.as_view()),
    path('ranches/<uuid:ranch_id>/reports/inventory/', InventoryView.as_view()),
]
