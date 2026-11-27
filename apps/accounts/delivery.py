"""Entrega de códigos de verificación, intercambiable por configuración.

``VERIFICATION_DELIVERY_BACKEND`` elige la clase. Ninguna implementación acepta
un código fijo, maestro ni parámetro de omisión: el código lo genera siempre el
servicio y la entrega solo lo transporta.
"""

import logging

from django.conf import settings
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)


class DeliveryUnavailable(Exception):
    """La entrega no puede realizarse; el servicio responde 503 sin crear desafío."""


class EntregaCodigo:
    def available(self):
        raise NotImplementedError

    def send(self, *, channel, destination, code):
        raise NotImplementedError


class EntregaNoDisponible(EntregaCodigo):
    """Predeterminada: sin proveedor de SMS ni correo, no hay verificación real."""

    def available(self):
        return False

    def send(self, *, channel, destination, code):
        raise DeliveryUnavailable()


def mask_destination(channel, destination):
    """Muestra solo lo necesario para que el desarrollador reconozca el destino."""
    if channel == 'PHONE':
        return f'{destination[:3]}{"*" * max(len(destination) - 5, 0)}{destination[-2:]}'
    local, _, domain = destination.rpartition('@')
    return f'{local[:1]}***@{domain}'


class EntregaConsola(EntregaCodigo):
    """Solo desarrollo: escribe el código en el registro del proceso.

    Se niega a funcionar con ``DEBUG=False`` para que una configuración
    equivocada no convierta la consola del servidor en un canal de códigos.
    """

    def available(self):
        return bool(settings.DEBUG)

    def send(self, *, channel, destination, code):
        if not settings.DEBUG:
            logger.error('La entrega de consola está deshabilitada fuera de DEBUG.')
            raise DeliveryUnavailable()
        logger.warning(
            'DESARROLLO: código de verificación %s para %s: %s',
            channel, mask_destination(channel, destination), code,
        )


def get_delivery_backend():
    backend = settings.VERIFICATION_DELIVERY_BACKEND
    if backend.startswith('accounts.delivery.'):
        backend = f'apps.{backend}'
    return import_string(backend)()
