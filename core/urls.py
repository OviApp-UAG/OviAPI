from django.urls import path
from rest_framework.renderers import JSONRenderer

from .views import HealthView

app_name = 'core'
urlpatterns = [path('health/', HealthView.as_view(), name='health')]
legacy_urlpatterns = [
    path('health/', HealthView.as_view(versioning_class=None, renderer_classes=[JSONRenderer]), name='health'),
]
