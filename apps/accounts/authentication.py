import re
from datetime import timedelta
from uuid import UUID

import jwt
from django.db import transaction
from rest_framework.authentication import BaseAuthentication
from rest_framework.exceptions import AuthenticationFailed, PermissionDenied
from rest_framework_simplejwt.backends import TokenBackendError
from rest_framework_simplejwt.exceptions import TokenError
from rest_framework_simplejwt.settings import api_settings
from rest_framework_simplejwt.state import token_backend
from rest_framework_simplejwt.tokens import AccessToken

from .models import SesionDispositivo, TokenRenovacion, User


AUTHENTICATION_ERROR = "Se requieren credenciales válidas."
WEB_IDLE_TTL = timedelta(minutes=30)


def _uuid_claim(value):
    if not isinstance(value, str):
        return None
    try:
        return UUID(value)
    except (ValueError, TypeError, AttributeError):
        return None


def _allowed_before_contact_verification(request):
    route = request.path_info
    method = request.method
    if method == "GET" and route == "/api/v1/auth/me/":
        return True
    if method == "POST" and route in {
        "/api/v1/auth/phone-verifications/",
        "/api/v1/auth/email-verifications/",
        "/api/v1/auth/refresh/",
        "/api/v1/auth/logout/",
    }:
        return True
    return method == "POST" and re.fullmatch(
        r"/api/v1/auth/verifications/[^/]+/confirm/", route,
    ) is not None


class OviJWTAuthentication(BaseAuthentication):
    """Autenticación JWT con consulta en línea de cuenta y sesión por dispositivo."""

    def authenticate_header(self, request):
        return "Bearer"

    def authenticate(self, request):
        header = request.META.get("HTTP_AUTHORIZATION")
        if not header:
            return None
        parts = header.split()
        if not parts or parts[0].lower() != "bearer":
            return None
        if len(parts) != 2:
            raise AuthenticationFailed(AUTHENTICATION_ERROR)
        raw_token = parts[1]

        try:
            token = AccessToken(raw_token)
            if token.get("token_type") != "access":
                raise TokenError("Wrong token type")
            user_id = _uuid_claim(token.get(api_settings.USER_ID_CLAIM))
            session_id = _uuid_claim(token.get("session_id"))
            jti = token.get(api_settings.JTI_CLAIM)
            if user_id is None or session_id is None or not isinstance(jti, str) or not jti:
                raise TokenError("Missing required claims")
        except (TokenError, TypeError, ValueError, KeyError):
            raise AuthenticationFailed(AUTHENTICATION_ERROR) from None

        user = User.objects.filter(public_id=user_id, status="ACTIVE", is_active=True).first()
        if user is None:
            raise AuthenticationFailed(AUTHENTICATION_ERROR)
        session = SesionDispositivo.objects.select_related("user").filter(
            pk=session_id, user=user, status="ACTIVE",
        ).first()
        if session is None:
            raise AuthenticationFailed(AUTHENTICATION_ERROR)

        from .services import now

        current = now()
        if current >= session.absolute_expires_at:
            with transaction.atomic():
                SesionDispositivo.objects.filter(pk=session.pk, status="ACTIVE").update(status="EXPIRED")
                TokenRenovacion.objects.filter(session=session, revoked_at__isnull=True).update(revoked_at=current)
            raise AuthenticationFailed(AUTHENTICATION_ERROR)

        if (
            not user.phone_verified
            and not user.email_verified
            and not _allowed_before_contact_verification(request)
        ):
            raise PermissionDenied()

        blocked = (
            session.client_type == "WEB"
            and current - session.last_user_activity_at >= WEB_IDLE_TTL
        )
        route = request.path_info
        allowed_while_blocked = (
            request.method == "POST"
            and route in {
                "/api/v1/auth/reauthenticate/",
                "/api/v1/auth/logout/",
            }
        )
        if blocked and not allowed_while_blocked:
            raise AuthenticationFailed(AUTHENTICATION_ERROR)

        if (
            not blocked
            and route not in {
                "/api/v1/auth/refresh/",
                "/api/v1/auth/reauthenticate/",
            }
        ):
            SesionDispositivo.objects.filter(
                pk=session.pk, last_user_activity_at__lt=current,
            ).update(last_user_activity_at=current)
        return user, session


class OviReauthenticationJWTAuthentication(OviJWTAuthentication):
    """Reautentica con access válido/vencido o refresh WEB de la misma sesión."""

    def authenticate(self, request):
        if request.method != "POST" or request.path_info != "/api/v1/auth/reauthenticate/":
            raise AuthenticationFailed(AUTHENTICATION_ERROR)

        bearer_claims = self._bearer_claims(request)
        try:
            authenticated = super().authenticate(request)
        except AuthenticationFailed:
            authenticated = None

        raw_refresh = request.COOKIES.get("ovi_refresh_token")
        resolved_cookie = None
        if raw_refresh:
            from .services import resolve_reauthentication_refresh

            resolved_cookie = resolve_reauthentication_refresh(raw_refresh)

        if bearer_claims is not None and resolved_cookie is not None:
            user_id, session_id = bearer_claims
            cookie_user, cookie_session = resolved_cookie
            if cookie_session.pk != session_id or cookie_user.public_id != user_id:
                raise AuthenticationFailed(AUTHENTICATION_ERROR)

        if authenticated is not None:
            return authenticated
        if bearer_claims is not None:
            return self._authenticate_claims(*bearer_claims)
        if resolved_cookie is not None:
            user, session = resolved_cookie
            if not user.phone_verified and not user.email_verified:
                raise PermissionDenied()
            return user, session
        return self._authenticate_ignoring_expiration(request)

    @classmethod
    def _bearer_claims(cls, request):
        header = request.META.get("HTTP_AUTHORIZATION")
        parts = header.split() if header else []
        if len(parts) != 2 or parts[0].lower() != "bearer":
            return None
        try:
            payload = cls._decode_access_payload(parts[1])
        except (jwt.PyJWTError, TokenBackendError, TokenError, TypeError, ValueError, KeyError):
            return None
        if payload is None:
            return None
        return (
            _uuid_claim(payload.get(api_settings.USER_ID_CLAIM)),
            _uuid_claim(payload.get("session_id")),
        )

    @staticmethod
    def _decode_access_payload(raw_token):
        payload = jwt.decode(
            raw_token,
            token_backend.get_verifying_key(raw_token),
            algorithms=[token_backend.algorithm],
            audience=token_backend.audience,
            issuer=token_backend.issuer,
            leeway=token_backend.get_leeway(),
            options={
                "verify_aud": token_backend.audience is not None,
                "verify_exp": False,
                "require": ["exp"],
            },
        )
        exp = payload.get("exp")
        user_id = _uuid_claim(payload.get(api_settings.USER_ID_CLAIM))
        session_id = _uuid_claim(payload.get("session_id"))
        jti = payload.get(api_settings.JTI_CLAIM)
        if (
            isinstance(exp, bool)
            or not isinstance(exp, (int, float))
            or payload.get("token_type") != "access"
            or user_id is None
            or session_id is None
            or not isinstance(jti, str)
            or not jti
        ):
            raise TokenError("Missing or invalid required claims")
        return payload

    @staticmethod
    def _authenticate_ignoring_expiration(request):
        header = request.META.get("HTTP_AUTHORIZATION")
        parts = header.split() if header else []
        if len(parts) != 2 or parts[0].lower() != "bearer":
            raise AuthenticationFailed(AUTHENTICATION_ERROR)
        try:
            payload = OviReauthenticationJWTAuthentication._decode_access_payload(parts[1])
        except (jwt.PyJWTError, TokenBackendError, TokenError, TypeError, ValueError, KeyError):
            raise AuthenticationFailed(AUTHENTICATION_ERROR) from None
        user_id = _uuid_claim(payload.get(api_settings.USER_ID_CLAIM))
        session_id = _uuid_claim(payload.get("session_id"))
        return OviReauthenticationJWTAuthentication._authenticate_claims(user_id, session_id)

    @staticmethod
    def _authenticate_claims(user_id, session_id):
        user = User.objects.filter(public_id=user_id, status="ACTIVE", is_active=True).first()
        session = SesionDispositivo.objects.select_related("user").filter(
            pk=session_id, user=user, status="ACTIVE",
        ).first() if user is not None else None
        if user is None or session is None:
            raise AuthenticationFailed(AUTHENTICATION_ERROR)

        from .services import now

        if now() >= session.absolute_expires_at:
            raise AuthenticationFailed(AUTHENTICATION_ERROR)
        if not user.phone_verified and not user.email_verified:
            raise PermissionDenied()
        return user, session
