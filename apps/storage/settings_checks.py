"""Comprobaciones de configuración de evidencias que ``config/settings.py`` ejecuta al arrancar.

No importa modelos ni bibliotecas de terceros: se carga antes de que Django esté listo.
"""

from django.core.exceptions import ImproperlyConfigured

MAX_URL_TTL_SECONDS = 300
DEFAULT_BACKEND = 'apps.storage.backends.AlmacenSinConfigurar'
TEST_BACKEND_PREFIX = 'apps.storage.almacen_memoria.'


def check_evidence_backend(path):
    """El almacén en memoria es solo para pruebas: no puede elegirse por configuración."""
    path = (path or '').strip() or DEFAULT_BACKEND
    if path.startswith(TEST_BACKEND_PREFIX):
        raise ImproperlyConfigured(
            'EVIDENCE_STORAGE_BACKEND no puede ser un almacén de pruebas (apps.storage.almacen_memoria). '
            'Usa apps.storage.backends.AlmacenS3 o deja el valor vacío (las rutas de archivos responderán 503).'
        )
    return path


def check_evidence_url_ttl(raw):
    """Vigencia de los enlaces temporales: de 1 a 300 segundos (ADR-006, REGLAS 6.2)."""
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = None
    if value is None or not 1 <= value <= MAX_URL_TTL_SECONDS:
        raise ImproperlyConfigured(
            f'EVIDENCE_URL_TTL_SECONDS debe ser un entero de 1 a {MAX_URL_TTL_SECONDS}: '
            'los enlaces temporales de evidencia vencen en máximo 5 minutos.'
        )
    return value
