"""Autenticación de ENSAYO. No es un inicio de sesión ni una forma de sesión del producto.

Identifica la cuenta por el encabezado ``X-Ensayo-Cuenta`` con el usuario de una de las
cuentas sintéticas de ``ensayo.datos.CUENTAS``. No verifica secreto alguno: solo existe para
que el ensayo de concurrencia envíe peticiones de cuentas A/B distintas por HTTP.

Garantías de aislamiento:
- solo la usan las vistas de ``ensayo.views``, montadas únicamente por ``config.settings_ensayo``;
- además exige ``settings.OVIAPI_ENSAYO_ACTIVO`` (solo lo define ``settings_ensayo``);
- solo acepta los usuarios sintéticos listados, nunca una cuenta arbitraria.
La autenticación del producto (ADR-004) se implementa en apps.accounts.authentication; no debe derivarse de esta clase.
"""

import uuid

from django.conf import settings
from django.contrib.auth import get_user_model
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

from .datos import CUENTAS, CUENTAS_PARTOS, CUENTAS_VERIFICACION, CUENTAS_AFILIACION
from apps.associations.routes import RUTAS_AFILIACION

ENCABEZADO = 'X-Ensayo-Cuenta'

# Rutas reales de API-005 que exigen cuenta autenticada (espacio de nombres v1). Son las
# únicas rutas del producto donde AutenticacionEnsayoVerificacion actúa.
RUTAS_VERIFICACION = frozenset({
    'auth-phone-verifications', 'auth-email-verifications', 'auth-verification-confirm',
})

# Rutas reales de API-021 (parto) y de la reserva que el parto en línea consume. Son las únicas
# rutas del producto donde AutenticacionEnsayoPartos actúa.
RUTAS_PARTOS = frozenset({'births', 'birth-reservations'})


class AutenticacionEnsayo(BaseAuthentication):
    clave_meta = 'HTTP_X_ENSAYO_CUENTA'
    cuentas_permitidas = CUENTAS

    def authenticate(self, request):
        if not getattr(settings, 'OVIAPI_ENSAYO_ACTIVO', False):
            raise AuthenticationFailed()
        usuario = request.META.get(self.clave_meta)
        if not usuario:
            return None
        if usuario not in self.cuentas_permitidas:
            raise AuthenticationFailed()
        cuenta = get_user_model().objects.filter(username=usuario, is_active=True).first()
        if cuenta is None:
            raise AuthenticationFailed()
        return cuenta, None

    def authenticate_header(self, request):
        # Hace que DRF responda 401 (y no 403) cuando falta la cuenta de ensayo.
        return 'Ensayo'


class AutenticacionEnsayoVerificacion(AutenticacionEnsayo):
    """Autenticación de ENSAYO para las rutas reales de verificación de API-005.

    ``config.settings_ensayo`` agrega esta clase al final de ``DEFAULT_AUTHENTICATION_CLASSES``
    para que el conductor ejercite
    las rutas reales ``auth/phone-verifications/``, ``auth/email-verifications/`` y
    ``auth/verifications/{id}/confirm/`` sin copiarlas. Además de las garantías de la clase
    base:

    - en cualquier otra ruta no hace nada (devuelve ``None``) ni rechaza;
    - solo acepta las cuentas sintéticas de verificación (``qa-ensayo-vf-NN``), nunca las de
      ranchos ni una cuenta registrada por la ruta pública.
    """

    cuentas_permitidas = CUENTAS_VERIFICACION

    def authenticate(self, request):
        coincidencia = getattr(getattr(request, '_request', request), 'resolver_match', None)
        if coincidencia is None or coincidencia.namespace != 'v1' or coincidencia.url_name not in RUTAS_VERIFICACION:
            return None
        return super().authenticate(request)

    def authenticate_header(self, request):
        # No cambia el 401/403 de las rutas del producto: decide la primera clase configurada.
        return None


class DispositivoEnsayo:
    """Lo único que las rutas de partos leen de la sesión: la identidad del dispositivo."""

    def __init__(self, device_id):
        self.device_id = device_id


class AutenticacionEnsayoPartos(AutenticacionEnsayo):
    """Autenticación de ENSAYO para las rutas reales de partos y reservas (API-021).

    Igual que ``AutenticacionEnsayoVerificacion``: ``config.settings_ensayo`` la agrega al final
    de ``DEFAULT_AUTHENTICATION_CLASSES``; solo actúa en ``RUTAS_PARTOS`` del espacio de nombres
    v1 y solo con las cuentas de ``ensayo.datos.CUENTAS_PARTOS``. En cualquier otra ruta devuelve
    ``None`` y no cambia el 401/403 del producto. No emite sesión: entrega el dispositivo
    sintético fijo de la cuenta, que es lo que la reserva y el parto comparan.
    """

    cuentas_permitidas = CUENTAS_PARTOS

    def authenticate(self, request):
        coincidencia = getattr(getattr(request, '_request', request), 'resolver_match', None)
        if coincidencia is None or coincidencia.namespace != 'v1' or coincidencia.url_name not in RUTAS_PARTOS:
            return None
        resultado = super().authenticate(request)
        if resultado is None:
            return None
        cuenta, _ = resultado
        return cuenta, DispositivoEnsayo(uuid.UUID(CUENTAS_PARTOS[cuenta.username]['dispositivo']))

    def authenticate_header(self, request):
        return None


class AutenticacionEnsayoAfiliacion(AutenticacionEnsayo):
    """Autenticación de ENSAYO para las rutas reales de afiliación de API-013.

    Igual que ``AutenticacionEnsayoVerificacion``: ``config.settings_ensayo`` la agrega al final
    de ``DEFAULT_AUTHENTICATION_CLASSES``; solo actúa en las rutas de ``apps.associations.routes.RUTAS_AFILIACION``
    del espacio de nombres v1 y solo con las cuentas de ``ensayo.datos.CUENTAS_AFILIACION``. En
    cualquier otra ruta devuelve ``None`` y no cambia el 401/403 del producto.
    """

    cuentas_permitidas = CUENTAS_AFILIACION

    def authenticate(self, request):
        coincidencia = getattr(getattr(request, '_request', request), 'resolver_match', None)
        if coincidencia is None or coincidencia.namespace != 'v1' or coincidencia.url_name not in RUTAS_AFILIACION:
            return None
        return super().authenticate(request)

    def authenticate_header(self, request):
        return None
