from datetime import timedelta

from django.conf import settings
from django.db.models import Q
from django.middleware.csrf import CsrfViewMiddleware
from rest_framework.exceptions import AuthenticationFailed, NotFound, PermissionDenied
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.auditing.services import ContextoAuditoria, ambito_cuenta
from apps.core.exceptions import ServiceUnavailable
from apps.core.versioning import update_versioned
from apps.ranches.models import Vinculo

from . import services
from .access_policy import PermissionCode, ProfileCode, effective_vinculo_permissions
from .authentication import OviJWTAuthentication, OviReauthenticationJWTAuthentication
from .models import SesionDispositivo, User
from .origin import origin_key
from .parsers import SafeJSONParser
from .serializers import (
    ConfirmVerificationSerializer,
    DemoAccessSerializer,
    EmailVerificationSerializer,
    LoginSerializer,
    LogoutSerializer,
    MePatchSerializer,
    PhoneVerificationSerializer,
    ReauthenticateSerializer,
    RefreshSerializer,
    RegisterSerializer,
    StrictSerializer,
    challenge_data,
    confirmation_data,
    instant,
    own_user_data,
)


AUTH_COOKIE = "ovi_refresh_token"
AUTH_COOKIE_PATH = "/api/v1/auth/"
BEARER_ERROR = "Se requieren credenciales válidas."
REAUTHENTICATION_TTL = timedelta(minutes=5)


def client_origin(request):
    """Huella del origen (ver ``apps.accounts.origin``)."""
    return services.origin_fingerprint(origin_key(request))


def enforce_csrf(request):
    """Ejecuta CsrfViewMiddleware expresamente para una vista DRF (normalmente exempt)."""
    raw_request = getattr(request, "_request", request)
    middleware = CsrfViewMiddleware(lambda req: None)
    middleware.process_request(raw_request)
    reason = middleware.process_view(raw_request, lambda req: None, (), {})
    if reason:
        raise PermissionDenied("La protección CSRF es obligatoria.")


def _must_check_csrf(request, session=None):
    cookie_present = AUTH_COOKIE in request.COOKIES
    return cookie_present or (session is not None and session.client_type == "WEB")


def _set_refresh_cookie(response, value):
    response.set_cookie(
        AUTH_COOKIE,
        value,
        max_age=30 * 86400,
        httponly=True,
        secure=not settings.DEBUG,
        samesite="Lax",
        domain=None,
        path=AUTH_COOKIE_PATH,
    )


def _clear_refresh_cookie(response):
    response.set_cookie(
        AUTH_COOKIE,
        "",
        max_age=0,
        httponly=True,
        secure=not settings.DEBUG,
        samesite="Lax",
        domain=None,
        path=AUTH_COOKIE_PATH,
    )


def _session_required(request):
    if not isinstance(request.auth, SesionDispositivo):
        raise AuthenticationFailed(BEARER_ERROR)
    return request.auth


def _authentication_failure_response(*, clear_cookie=False):
    response = Response(status=401)
    response["WWW-Authenticate"] = "Bearer"
    if clear_cookie:
        _clear_refresh_cookie(response)
    return response


def _login_response(session, access_token, refresh_token):
    data = {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": max(0, min(900, int((session.absolute_expires_at - services.now()).total_seconds()))),
        "session_id": str(session.pk),
        "user": own_user_data(session.user),
    }
    if session.client_type == "MOBILE":
        data["refresh_token"] = refresh_token
    response = Response(data, status=200)
    if session.client_type == "WEB":
        _set_refresh_cookie(response, refresh_token)
    return response


class AuthAPIView(APIView):
    """JSON seguro y Cache-Control no-store para todas las rutas de autenticación."""

    http_method_names = ["post", "options"]
    parser_classes = [SafeJSONParser]


class JWTAuthAPIView(AuthAPIView):
    authentication_classes = [OviJWTAuthentication]
    permission_classes = [IsAuthenticated]


class RegisterView(AuthAPIView):
    """Registro público. Sin autenticación ni CSRF de sesión; no crea sesión."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        if not services.current_privacy_notice_version():
            raise ServiceUnavailable()
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = services.register_account(
            nombre=data["nombre"],
            telefono=data["telefono"],
            email=data["email"],
            password=data["password"],
            privacy_notice_version=data["privacy_notice_version"],
            origin_hash=client_origin(request),
        )
        return Response(own_user_data(user), status=201)


class ContactVerificationView(AuthAPIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [SafeJSONParser]
    serializer_class = None
    channel = None
    field = None

    def post(self, request):
        if AUTH_COOKIE in request.COOKIES:
            enforce_csrf(request)
        serializer = self.serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        challenge = services.request_challenge(
            user=request.user,
            channel=self.channel,
            value=serializer.validated_data[self.field],
            origin_hash=client_origin(request),
        )
        return Response(challenge_data(challenge), status=202)


class PhoneVerificationView(ContactVerificationView):
    serializer_class = PhoneVerificationSerializer
    channel = "PHONE"
    field = "telefono"


class EmailVerificationView(ContactVerificationView):
    serializer_class = EmailVerificationSerializer
    channel = "EMAIL"
    field = "email"


class ConfirmVerificationView(AuthAPIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [SafeJSONParser]

    def post(self, request, challenge_id):
        if AUTH_COOKIE in request.COOKIES:
            enforce_csrf(request)
        serializer = ConfirmVerificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        challenge = services.confirm_challenge(
            user=request.user, challenge_id=challenge_id, code=serializer.validated_data["code"],
        )
        return Response(confirmation_data(challenge), status=200)


class LoginView(AuthAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        cookie_present = AUTH_COOKIE in request.COOKIES
        if cookie_present:
            enforce_csrf(request)
        incoming = request.data
        if isinstance(incoming, dict) and incoming.get("client_type") == "WEB":
            enforce_csrf(request)
        serializer = LoginSerializer(data=incoming)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        if data["client_type"] == "WEB":
            enforce_csrf(request)

        result = services.login_account(
            identifier=data["identifier"],
            password=data["password"],
            client_type=data["client_type"],
            device_id=data["device_id"],
            device_name=data["device_name"],
            origin_fingerprint_value=client_origin(request),
        )
        if result is None:
            return _authentication_failure_response()
        return _login_response(*result)


class DemoAccessView(AuthAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        from .demo_access import redeem_demo_access

        enforce_csrf(request)
        serializer = DemoAccessSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        result = redeem_demo_access(**serializer.validated_data, origin=client_origin(request))
        if result is None:
            return _authentication_failure_response()
        return _login_response(*result)


class RefreshView(AuthAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        cookie_present = AUTH_COOKIE in request.COOKIES
        if cookie_present:
            enforce_csrf(request)
        serializer = RefreshSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        body_token = serializer.validated_data.get("refresh_token")
        if cookie_present and body_token is not None:
            return _authentication_failure_response()

        raw_token = request.COOKIES.get(AUTH_COOKIE) if cookie_present else body_token
        if not raw_token:
            return _authentication_failure_response()

        client_type = services.refresh_client_type(raw_token)
        if client_type is None or client_type != ("WEB" if cookie_present else "MOBILE"):
            return _authentication_failure_response()

        result = services.rotate_refresh_token(
            raw_token=raw_token,
            origin_fingerprint_value=client_origin(request),
        )
        if result == "REUSE_DETECTED":
            return _authentication_failure_response(clear_cookie=cookie_present or client_type == "WEB")
        if result == "WEB_IDLE":
            return _authentication_failure_response()
        if result is None:
            return _authentication_failure_response(clear_cookie=cookie_present)

        session, access_token, refresh_token = result
        response = _login_response(session, access_token, refresh_token)
        return response


class LogoutView(AuthAPIView):
    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        cookie_present = AUTH_COOKIE in request.COOKIES
        if cookie_present:
            enforce_csrf(request)

        serializer = LogoutSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        body_token = serializer.validated_data.get("refresh_token")
        if cookie_present and body_token is not None:
            return _authentication_failure_response()

        cookie_token = request.COOKIES.get(AUTH_COOKIE) if cookie_present else None
        cookie_session_id = services.refresh_session_id(cookie_token) if cookie_token else None
        if cookie_token and services.refresh_client_type(cookie_token) != "WEB":
            return _authentication_failure_response()
        if body_token and services.refresh_client_type(body_token) != "MOBILE":
            return _authentication_failure_response()

        # Un Bearer vencido o inválido no debe impedir cerrar mediante una
        # renovación WEB en cookie o MOBILE en el cuerpo JSON.
        try:
            authenticated = OviJWTAuthentication().authenticate(request)
        except AuthenticationFailed:
            authenticated = None
        session = authenticated[1] if authenticated is not None else None
        if session is not None:
            if _must_check_csrf(request, session):
                enforce_csrf(request)
            if session.client_type == "WEB":
                if not cookie_present or cookie_session_id != session.pk:
                    return _authentication_failure_response()
            elif cookie_present or (
                body_token is not None and services.refresh_session_id(body_token) != session.pk
            ):
                return _authentication_failure_response()
            services.revoke_device_session(
                session=session,
                origin_fingerprint_value=client_origin(request),
            )
        else:
            raw_token = cookie_token if cookie_present else body_token
            if not raw_token:
                return _authentication_failure_response()
            session = services.resolve_refresh_session(
                raw_token=raw_token,
                origin_fingerprint_value=client_origin(request),
            )
            if session is None:
                return _authentication_failure_response()

        response = Response(status=204)
        if cookie_present and cookie_session_id == session.pk:
            _clear_refresh_cookie(response)
        return response


class LogoutAllView(JWTAuthAPIView):
    def post(self, request):
        session = _session_required(request)
        cookie_present = AUTH_COOKIE in request.COOKIES
        if _must_check_csrf(request, session):
            enforce_csrf(request)
        cookie_session_id = (
            services.refresh_session_id(request.COOKIES[AUTH_COOKIE]) if cookie_present else None
        )
        cookie_belongs_to_user = (
            cookie_session_id is not None
            and SesionDispositivo.objects.filter(
                pk=cookie_session_id, user=request.user,
            ).exists()
        )
        services.revoke_user_sessions(
            user=request.user,
            acting_session=session,
            origin_fingerprint_value=client_origin(request),
        )
        response = Response(status=204)
        if cookie_belongs_to_user:
            _clear_refresh_cookie(response)
        return response


class MeView(APIView):
    authentication_classes = [OviJWTAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = [SafeJSONParser]
    http_method_names = ["get", "patch", "options"]

    @staticmethod
    def _memberships(user, current):
        result = []
        links = Vinculo.objects.filter(
            user=user,
            status="ACTIVE",
            valid_from__lte=current,
        ).filter(
            Q(valid_until__isnull=True) | Q(valid_until__gt=current),
        ).select_related("ranch", "association").order_by("id")
        for link in links:
            scope = link.ranch if link.scope_type == "RANCH" else link.association
            if scope is None:
                continue
            permissions = list(link.permissions or ())
            if link.scope_type == "RANCH":
                # DOC-002 publica nombres comerciales para las facultades de movimiento
                # que gobiernan las ofertas. Los alias solo se presentan al cliente.
                effective = effective_vinculo_permissions(link)
                if PermissionCode.MOVEMENT_DRAFT in effective:
                    permissions.append("commercial.prepare")
                if link.profile == ProfileCode.OWNER.value and PermissionCode.MOVEMENT_CONFIRM in effective:
                    permissions.append("commercial.publish")
            result.append({
                "id": str(link.pk),
                "scope_type": link.scope_type,
                "scope_id": str(scope.pk),
                "scope_name": scope.name,
                "profile": link.profile,
                "permissions": permissions,
                "principal": link.principal,
            })
        return result

    def _response_data(self, user, session):
        current = services.now()
        return {
            **own_user_data(user, memberships=self._memberships(user, current)),
            'contact_verification_required': settings.CONTACT_VERIFICATION_REQUIRED,
            'demo_email_verification_available': (
                session.client_type == 'WEB' and services.demo_contact_verification_available(user, 'EMAIL')
            ),
            'demo_phone_verification_available': (
                session.client_type == 'WEB' and services.demo_contact_verification_available(user, 'PHONE')
            ),
        }

    def get(self, request):
        session = _session_required(request)
        response = Response({**self._response_data(request.user, session), 'device_id': str(session.device_id)}, status=200)
        response['Cache-Control'] = 'no-store'
        return response

    def patch(self, request):
        session = _session_required(request)
        if _must_check_csrf(request, session):
            enforce_csrf(request)
        serializer = MePatchSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        nombre = data.pop("nombre")
        base_version = data["base_version"]
        user = update_versioned(
            User.objects.all(), request.user.pk,
            base_version=base_version,
            changes={"nombre": nombre},
            auditoria=ContextoAuditoria(
                ambito=ambito_cuenta(request.user), actor=request.user, accion="UPDATE",
            ),
        )
        return Response(self._response_data(user, session), status=200)


class DemoContactVerificationView(JWTAuthAPIView):
    channel = None

    def post(self, request):
        session = _session_required(request)
        if session.client_type != 'WEB':
            raise NotFound()
        enforce_csrf(request)
        serializer = StrictSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        services.verify_demo_contact(user=request.user, channel=self.channel)
        return Response(status=204)


class ActivityView(JWTAuthAPIView):
    def post(self, request):
        session = _session_required(request)
        enforce_csrf(request)
        serializer = StrictSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        resolved = services.resolve_reauthentication_refresh(request.COOKIES.get(AUTH_COOKIE))
        if resolved is None or resolved[1].pk != session.pk:
            raise AuthenticationFailed(BEARER_ERROR)
        services.record_web_activity(session=session, refresh_token_id=resolved[2].pk)
        return Response(status=204)


class ReauthenticateView(JWTAuthAPIView):
    authentication_classes = [OviReauthenticationJWTAuthentication]

    def post(self, request):
        session = _session_required(request)
        if _must_check_csrf(request, session):
            enforce_csrf(request)
        serializer = ReauthenticateSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        current = services.reauthenticate_session(
            session=session,
            password=serializer.validated_data["password"],
            origin_fingerprint_value=client_origin(request),
            refresh_token_id=getattr(request, "reauthentication_refresh_token_id", None),
        )
        if current is None:
            raise AuthenticationFailed(BEARER_ERROR)
        return Response({
            "authenticated_at": instant(current),
            "valid_until": instant(current + REAUTHENTICATION_TTL),
        }, status=200)
