"""Middleware de ENSAYO: identifica qué proceso e hilo atendió cada respuesta.

Agrega ``X-Ensayo-Pid`` y ``X-Ensayo-Hilo`` a toda respuesta para que el conductor mida el
reparto entre procesos también en las rutas reales del producto (``/api/v1/auth/``), cuyas
respuestas no deben cambiar. Solo lo instala ``config.settings_ensayo``; con otra
configuración se niega a cargarse.
"""

import os
import threading

from django.conf import settings
from django.core.exceptions import ImproperlyConfigured


class ProcesoEnsayoMiddleware:
    def __init__(self, get_response):
        if getattr(settings, 'OVIAPI_ENSAYO_ACTIVO', False) is not True:
            raise ImproperlyConfigured('ensayo.middleware solo se usa con config.settings_ensayo.')
        self.get_response = get_response

    def __call__(self, request):
        response = self.get_response(request)
        response['X-Ensayo-Pid'] = str(os.getpid())
        response['X-Ensayo-Hilo'] = str(threading.get_ident())
        return response
