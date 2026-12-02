from django.contrib import admin
from django.urls import include, path
from apps.core.urls import legacy_urlpatterns
from apps.core.urls import urlpatterns as core_urls
from apps.accounts.urls import urlpatterns as accounts_urls
from apps.ranches.urls import urlpatterns as ranches_urls
from apps.animals.urls import urlpatterns as animals_urls
from apps.reproduction.urls import urlpatterns as reproduction_urls
from apps.health.urls import urlpatterns as health_urls
from apps.nutrition.urls import urlpatterns as nutrition_urls
from apps.associations.urls import urlpatterns as associations_urls
from apps.synchronization.urls import urlpatterns as synchronization_urls
from apps.finances.urls import urlpatterns as finances_urls
from apps.imports.urls import urlpatterns as imports_urls
from apps.reports.urls import urlpatterns as reports_urls
from apps.auditing.urls import urlpatterns as auditing_urls
from apps.storage.urls import urlpatterns as storage_urls
from apps.privacy.urls import urlpatterns as privacy_urls
from apps.commercial.urls import urlpatterns as commercial_urls

v1_urlpatterns = [
    *core_urls,
    *accounts_urls,
    *ranches_urls,
    *animals_urls,
    *reproduction_urls,
    *health_urls,
    *nutrition_urls,
    *associations_urls,
    *synchronization_urls,
    *finances_urls,
    *imports_urls,
    *reports_urls,
    *auditing_urls,
    *storage_urls,
    *privacy_urls,
    *commercial_urls,
]
urlpatterns = [path('admin/', admin.site.urls), path('api/v1/', include((v1_urlpatterns, 'core'), namespace='v1')), path('api/', include((legacy_urlpatterns, 'core')))]
