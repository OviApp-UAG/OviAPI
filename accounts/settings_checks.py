"""Comprobaciones de configuración que ``config/settings.py`` ejecuta al arrancar.

No importa modelos: se carga antes de que Django esté listo.
"""

from django.core.exceptions import ImproperlyConfigured

DEVELOPMENT_NOTICE_PREFIX = 'dev-'


def check_privacy_notice_version(version, debug):
    """Impide desplegar con la versión provisional de ``.env.example``."""
    if not debug and version.startswith(DEVELOPMENT_NOTICE_PREFIX):
        raise ImproperlyConfigured(
            'PRIVACY_NOTICE_VERSION usa el prefijo de desarrollo "dev-" con DJANGO_DEBUG=false. '
            'Configura la versión publicada del aviso de privacidad o déjala vacía '
            '(el registro responderá 503).'
        )
    return version


def non_negative_int(name, raw, minimum=0):
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = None
    if value is None or value < minimum:
        raise ImproperlyConfigured(f'{name} debe ser un entero mayor o igual a {minimum}.')
    return value
