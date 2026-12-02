from django.urls import path
from .views import (DietAssignmentsView, FormulaDetailView, FormulaEvaluationsView, FormulaReviewView, FormulaRevocationView,
                    FormulasView, FormulaValidationView, FormulaVersionsView, IngredientVersionsView, IngredientsView,
                    NutritionProfileReviewView, NutritionProfileRevocationView, NutritionProfilesView,
                    NutritionProfileValidationView, NutritionProfileVersionsView)

urlpatterns = [
    path('ranches/<uuid:ranch_id>/ingredients/', IngredientsView.as_view()),
    path('ranches/<uuid:ranch_id>/ingredients/<uuid:ingredient_id>/versions/', IngredientVersionsView.as_view()),
    path('ranches/<uuid:ranch_id>/nutrition-profiles/', NutritionProfilesView.as_view()),
    path('ranches/<uuid:ranch_id>/nutrition-profiles/<uuid:identity>/versions/', NutritionProfileVersionsView.as_view()),
    path('ranches/<uuid:ranch_id>/nutrition-profiles/<uuid:identity>/validate/', NutritionProfileValidationView.as_view()),
    path('ranches/<uuid:ranch_id>/nutrition-profiles/<uuid:identity>/revoke/', NutritionProfileRevocationView.as_view()),
    path('ranches/<uuid:ranch_id>/nutrition-profiles/<uuid:identity>/versions/<int:revision>/review/', NutritionProfileReviewView.as_view()),
    path('ranches/<uuid:ranch_id>/formulas/', FormulasView.as_view()),
    path('ranches/<uuid:ranch_id>/formulas/<uuid:formula_id>/', FormulaDetailView.as_view()),
    path('ranches/<uuid:ranch_id>/formulas/<uuid:formula_id>/versions/', FormulaVersionsView.as_view()),
    path('ranches/<uuid:ranch_id>/formulas/<uuid:identity>/validate/', FormulaValidationView.as_view()),
    path('ranches/<uuid:ranch_id>/formulas/<uuid:identity>/revoke/', FormulaRevocationView.as_view()),
    path('ranches/<uuid:ranch_id>/formulas/<uuid:identity>/versions/<int:revision>/review/', FormulaReviewView.as_view()),
    path('ranches/<uuid:ranch_id>/formula-evaluations/', FormulaEvaluationsView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/diet-assignments/', DietAssignmentsView.as_view()),
]
