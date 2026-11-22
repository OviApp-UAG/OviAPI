"""URLconf raíz del ensayo: las rutas normales de config.urls más /api/ensayo/. Solo settings_ensayo."""

from django.urls import include, path

from config.urls import urlpatterns as rutas_normales

urlpatterns = [
    path('api/ensayo/', include('ensayo.urls', namespace='ensayo')),
    *rutas_normales,
]
