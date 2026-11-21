"""Configuración EXCLUSIVA del ensayo de concurrencia (API-004). Nunca en producción.

Extiende ``config.settings`` con la app ``ensayo`` y sus rutas bajo ``/api/ensayo/``
(ese prefijo hace que ``core.exceptions.APIErrorMiddleware`` asigne ``X-Request-ID`` y
normalice errores igual que en las rutas del producto). Se niega a cargarse sin
``OVIAPI_ENSAYO=1`` o si la base no termina en ``_ensayo``. La usa
``tools/ensayo_concurrencia.py`` contra una base propia que crea y borra él mismo.
"""

import os

from ensayo.salvaguardas import verificar_bandera, verificar_nombre_base

# La bandera se comprueba antes de cargar la configuración normal.
verificar_bandera(os.environ)

from config.settings import *  # noqa: E402,F401,F403
from config.settings import DATABASES as _DATABASES_NORMALES  # noqa: E402
from config.settings import INSTALLED_APPS as _APPS_NORMALES  # noqa: E402

DATABASES = {
    alias: {**conf, 'OPTIONS': {**conf.get('OPTIONS', {})}}
    for alias, conf in _DATABASES_NORMALES.items()
}
verificar_nombre_base(DATABASES['default'].get('NAME'))

# Permite contar en pg_stat_activity solo las conexiones de la aplicación de ensayo.
DATABASES['default']['OPTIONS'].setdefault('application_name', 'oviapi-ensayo')

INSTALLED_APPS = [*_APPS_NORMALES, 'ensayo']
ROOT_URLCONF = 'ensayo.urls_raiz'

# El servidor de ensayo solo escucha en la interfaz local.
ALLOWED_HOSTS = ['127.0.0.1', 'localhost']
DEBUG = False

# Habilita la autenticación de ensayo (defensa adicional a no instalar la app).
OVIAPI_ENSAYO_ACTIVO = True
