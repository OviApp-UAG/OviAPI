from django.urls import path
from .views import IngredientsView, NutritionProfilesView, FormulasView, FormulaEvaluationsView, IngredientVersionsView, FormulaVersionsView, FormulaDetailView

urlpatterns = [
    path('ranches/<uuid:ranch_id>/ingredients/', IngredientsView.as_view()),
    path('ranches/<uuid:ranch_id>/ingredients/<uuid:ingredient_id>/versions/', IngredientVersionsView.as_view()),
    path('ranches/<uuid:ranch_id>/nutrition-profiles/', NutritionProfilesView.as_view()),
    path('ranches/<uuid:ranch_id>/formulas/', FormulasView.as_view()),
    path('ranches/<uuid:ranch_id>/formulas/<uuid:formula_id>/', FormulaDetailView.as_view()),
    path('ranches/<uuid:ranch_id>/formulas/<uuid:formula_id>/versions/', FormulaVersionsView.as_view()),
    path('ranches/<uuid:ranch_id>/formula-evaluations/', FormulaEvaluationsView.as_view()),
]
