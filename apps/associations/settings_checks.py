"""Comprobaciones de configuración de API-013 que ``config/settings.py`` ejecuta al arrancar.

No importa modelos: se carga antes de que Django esté listo.
"""

from datetime import date

from django.core.exceptions import ImproperlyConfigured

DEVELOPMENT_PREFIX = 'dev-'
MAX_VERSION = 32  # Afiliacion.terms_version (VersionCatalogo)


def check_affiliation_terms_version(version, debug):
    """Versión vigente de las condiciones de afiliación (DOC-002 §1.6.2.C, ``terms_version``).

    Vacía = no se aceptan solicitudes de alta (503), igual que el aviso de privacidad de API-005:
    el texto real de las condiciones aún no existe y no se acepta una versión implícita.
    """
    if len(version) > MAX_VERSION:
        raise ImproperlyConfigured(f'AFFILIATION_TERMS_VERSION admite máximo {MAX_VERSION} caracteres.')
    if not debug and version.startswith(DEVELOPMENT_PREFIX):
        raise ImproperlyConfigured(
            'AFFILIATION_TERMS_VERSION usa el prefijo de desarrollo "dev-" con DJANGO_DEBUG=false. '
            'Configura la versión publicada de las condiciones o déjala vacía (las solicitudes responderán 503).'
        )
    return version


def parse_non_working_days(raw):
    """Días inhábiles adicionales a sábados y domingos, como fechas ISO separadas por comas.

    El calendario oficial de días inhábiles está por definir; por omisión la lista es vacía.
    """
    dias = set()
    for texto in (raw or '').split(','):
        texto = texto.strip()
        if not texto:
            continue
        try:
            dias.add(date.fromisoformat(texto))
        except ValueError:
            raise ImproperlyConfigured(
                'AFFILIATION_NON_WORKING_DAYS debe ser una lista de fechas AAAA-MM-DD separadas por comas.'
            ) from None
        if len(texto) != 10:
            raise ImproperlyConfigured('AFFILIATION_NON_WORKING_DAYS solo admite fechas AAAA-MM-DD.')
    return tuple(sorted(dias))
