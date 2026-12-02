"""Configuración EXCLUSIVA del ensayo de concurrencia (API-004). Nunca en producción.

Extiende ``config.settings`` con la app ``ensayo`` y sus rutas bajo ``/api/ensayo/``
(ese prefijo hace que ``apps.core.exceptions.APIErrorMiddleware`` asigne ``X-Request-ID`` y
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
from config.settings import MIDDLEWARE as _MIDDLEWARE_NORMAL  # noqa: E402
from config.settings import REST_FRAMEWORK as _REST_FRAMEWORK_NORMAL  # noqa: E402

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

# El ensayo conserva una cuenta sintética adicional para las rutas reales de API-005.
# API-006 sigue disponible como autenticación normal; esta clase solo actúa en esas tres rutas
# y solo con cuentas qa-ensayo-vf-NN (ver ensayo/autenticacion.py).
REST_FRAMEWORK = {
    **_REST_FRAMEWORK_NORMAL,
    'DEFAULT_AUTHENTICATION_CLASSES': [
        *_REST_FRAMEWORK_NORMAL['DEFAULT_AUTHENTICATION_CLASSES'],
        'ensayo.autenticacion.AutenticacionEnsayoVerificacion',
        # API-021: rutas reales de partos y reservas con la cuenta de ensayo de partos.
        'ensayo.autenticacion.AutenticacionEnsayoPartos',
        # API-013: rutas reales de afiliación con las cuentas de ensayo de asociación.
        'ensayo.autenticacion.AutenticacionEnsayoAfiliacion',
    ],
}

# Marca cada respuesta con el proceso y el hilo que la atendió, para medir el reparto
# también en las rutas del producto. Va primero para cubrir también los errores.
MIDDLEWARE = ['ensayo.middleware.ProcesoEnsayoMiddleware', *_MIDDLEWARE_NORMAL]

# La entrega de códigos, la versión del aviso, los límites y TRUSTED_PROXY_COUNT llegan por el
# entorno que fija tools/ensayo_concurrencia.py (sin leer .env); el conductor comprueba los
# valores efectivos en /api/ensayo/configuracion/ antes de empezar.
