from django.urls import path

from .views import HealthView

app_name = 'core'
urlpatterns = [path('health/', HealthView.as_view(), name='health')]
legacy_urlpatterns = [
    path('health/', HealthView.as_view(versioning_class=None), name='health'),
]
