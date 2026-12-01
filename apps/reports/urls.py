from django.urls import path

from .views import IndicatorsView

urlpatterns = [path('ranches/<uuid:ranch_id>/indicators/', IndicatorsView.as_view(), name='ranch-indicators')]
