"""
URL configuration for config project.

The `urlpatterns` list routes URLs to views. For more information please see:
    https://docs.djangoproject.com/en/5.2/topics/http/urls/
Examples:
Function views
    1. Add an import:  from my_app import views
    2. Add a URL to urlpatterns:  path('', views.home, name='home')
Class-based views
    1. Add an import:  from other_app.views import Home
    2. Add a URL to urlpatterns:  path('', Home.as_view(), name='home')
Including another URLconf
    1. Import the include() function: from django.urls import include, path
    2. Add a URL to urlpatterns:  path('blog/', include('blog.urls'))
"""
from django.contrib import admin
from django.urls import include, path

from apps.accounts.urls import urlpatterns as accounts_v1_urlpatterns
from apps.core.urls import legacy_urlpatterns
from apps.core.urls import urlpatterns as core_v1_urlpatterns

from apps.ranches.urls import urlpatterns as ranches_v1_urlpatterns
from apps.animals.urls import urlpatterns as animals_v1_urlpatterns
from apps.reproduction.urls import urlpatterns as reproduction_v1_urlpatterns
from apps.health.urls import urlpatterns as health_v1_urlpatterns
from apps.nutrition.urls import urlpatterns as nutrition_v1_urlpatterns
from apps.synchronization.urls import urlpatterns as synchronization_v1_urlpatterns
from apps.finances.urls import urlpatterns as finances_v1_urlpatterns

# Un solo espacio de nombres por versión: NamespaceVersioning lo usa como request.version.
v1_urlpatterns = [*core_v1_urlpatterns, *accounts_v1_urlpatterns, *ranches_v1_urlpatterns,
                 *finances_v1_urlpatterns,
                 *animals_v1_urlpatterns, *reproduction_v1_urlpatterns, *health_v1_urlpatterns, *nutrition_v1_urlpatterns,
                 *synchronization_v1_urlpatterns]

urlpatterns = [
    path('admin/', admin.site.urls),
    path('api/v1/', include((v1_urlpatterns, 'core'), namespace='v1')),
    path('api/', include((legacy_urlpatterns, 'core'))),
]
