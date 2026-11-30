"""Entrega de códigos de ENSAYO (API-005). Nunca en desarrollo ni en producción.

``EntregaEnsayo`` implementa la interfaz de ``apps.accounts.delivery``: recibe el código que generó
``apps.accounts.services.request_challenge`` y lo guarda en ``ensayo.models.CodigoEnsayo`` para que el
conductor lo lea y confirme por la ruta real del producto. No genera, fija ni adivina códigos.

Se niega a funcionar (``available()`` falso y ``send`` lanza ``DeliveryUnavailable``, que el
servicio convierte en 503 sin crear desafío) si falta cualquiera de estas condiciones, las
mismas que protegen al resto de la app de ensayo:

- ``settings.OVIAPI_ENSAYO_ACTIVO`` (solo lo define ``config.settings_ensayo``);
- la app ``ensayo`` instalada;
- la base en uso termina en ``_ensayo``.
"""

import logging
import os

from django.apps import apps
from django.conf import settings
from django.db import connection

from apps.accounts.delivery import DeliveryUnavailable, EntregaCodigo

from .salvaguardas import nombre_base_valido

logger = logging.getLogger(__name__)


def entrega_de_ensayo_permitida():
    return (
        getattr(settings, 'OVIAPI_ENSAYO_ACTIVO', False) is True
        and apps.is_installed('ensayo')
        and nombre_base_valido(connection.settings_dict.get('NAME'))
    )


class EntregaEnsayo(EntregaCodigo):
    def available(self):
        return entrega_de_ensayo_permitida()

    def send(self, *, channel, destination, code):
        if not entrega_de_ensayo_permitida():
            logger.error('La entrega de ensayo solo funciona con config.settings_ensayo y una base *_ensayo.')
            raise DeliveryUnavailable()
        from .models import CodigoEnsayo  # Solo existe con la app instalada (settings_ensayo).

        CodigoEnsayo.objects.create(canal=channel, destino=destination, codigo=code, pid=os.getpid())
