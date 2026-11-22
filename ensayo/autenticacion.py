"""Autenticación de ENSAYO. No es un inicio de sesión ni una forma de sesión del producto.

Identifica la cuenta por el encabezado ``X-Ensayo-Cuenta`` con el usuario de una de las
cuentas sintéticas de ``ensayo.datos.CUENTAS``. No verifica secreto alguno: solo existe para
que el ensayo de concurrencia envíe peticiones de cuentas A/B distintas por HTTP.

Garantías de aislamiento:
- solo la usan las vistas de ``ensayo.views``, montadas únicamente por ``config.settings_ensayo``;
- además exige ``settings.OVIAPI_ENSAYO_ACTIVO`` (solo lo define ``settings_ensayo``);
- solo acepta los usuarios sintéticos listados, nunca una cuenta arbitraria.
La autenticación del producto (ADR-004) no existe aún y no debe derivarse de esta clase.
"""

from django.conf import settings
from django.contrib.auth import get_user_model
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed

from .datos import CUENTAS

ENCABEZADO = 'X-Ensayo-Cuenta'


class AutenticacionEnsayo(BaseAuthentication):
    clave_meta = 'HTTP_X_ENSAYO_CUENTA'

    def authenticate(self, request):
        if not getattr(settings, 'OVIAPI_ENSAYO_ACTIVO', False):
            raise AuthenticationFailed()
        usuario = request.META.get(self.clave_meta)
        if not usuario:
            return None
        if usuario not in CUENTAS:
            raise AuthenticationFailed()
        cuenta = get_user_model().objects.filter(username=usuario, is_active=True).first()
        if cuenta is None:
            raise AuthenticationFailed()
        return cuenta, None

    def authenticate_header(self, request):
        # Hace que DRF responda 401 (y no 403) cuando falta la cuenta de ensayo.
        return 'Ensayo'
