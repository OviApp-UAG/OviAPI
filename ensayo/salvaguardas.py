"""Salvaguardas que impiden usar el ensayo fuera de una base desechable."""

from django.core.exceptions import ImproperlyConfigured

BANDERA = 'OVIAPI_ENSAYO'
SUFIJO_BASE = '_ensayo'


def nombre_base_valido(nombre):
    return isinstance(nombre, str) and len(nombre) > len(SUFIJO_BASE) and nombre.endswith(SUFIJO_BASE)


def verificar_bandera(environ):
    if environ.get(BANDERA) != '1':
        raise ImproperlyConfigured(
            f'config.settings_ensayo solo se carga con {BANDERA}=1. '
            'Es una configuración de ensayo; no la uses en desarrollo ni en producción.'
        )


def verificar_nombre_base(nombre_base):
    if not nombre_base_valido(nombre_base):
        raise ImproperlyConfigured(
            f'config.settings_ensayo exige una base cuyo nombre termine en "{SUFIJO_BASE}"; '
            'el ensayo nunca debe apuntar a una base con datos reales.'
        )


def verificar_entorno_ensayo(environ, nombre_base):
    """Lanza ImproperlyConfigured si falta la bandera o la base no es de ensayo."""
    verificar_bandera(environ)
    verificar_nombre_base(nombre_base)
