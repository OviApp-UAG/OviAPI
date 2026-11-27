from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.core.exceptions import ServiceUnavailable

from . import services
from .origin import origin_key
from .parsers import SafeJSONParser
from .serializers import (
    ConfirmVerificationSerializer,
    EmailVerificationSerializer,
    PhoneVerificationSerializer,
    RegisterSerializer,
    challenge_data,
    confirmation_data,
    own_user_data,
)


def client_origin(request):
    """Huella del origen (ver ``apps.accounts.origin``)."""
    return services.origin_fingerprint(origin_key(request))


class AuthAPIView(APIView):
    """Base de las rutas auth/: solo POST y JSON interpretado de forma segura.

    ``Cache-Control: no-store`` lo agrega ``apps.accounts.middleware.AuthNoStoreMiddleware``
    a toda respuesta bajo /api/v1/auth/, incluidos errores fuera de la vista.
    """

    http_method_names = ['post', 'options']
    parser_classes = [SafeJSONParser]


class RegisterView(AuthAPIView):
    """Registro público. Sin autenticación ni CSRF de sesión; no crea sesión."""

    authentication_classes = []
    permission_classes = [AllowAny]

    def post(self, request):
        if not services.current_privacy_notice_version():
            # Sin aviso vigente publicado no se crean cuentas.
            raise ServiceUnavailable()
        serializer = RegisterSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data = serializer.validated_data
        user = services.register_account(
            nombre=data['nombre'],
            telefono=data['telefono'],
            email=data['email'],
            password=data['password'],
            privacy_notice_version=data['privacy_notice_version'],
            origin_hash=client_origin(request),
        )
        return Response(own_user_data(user), status=201)


class ContactVerificationView(AuthAPIView):
    permission_classes = [IsAuthenticated]
    serializer_class = None
    channel = None
    field = None

    def post(self, request):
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
    channel = 'PHONE'
    field = 'telefono'


class EmailVerificationView(ContactVerificationView):
    serializer_class = EmailVerificationSerializer
    channel = 'EMAIL'
    field = 'email'


class ConfirmVerificationView(AuthAPIView):
    permission_classes = [IsAuthenticated]

    def post(self, request, challenge_id):
        serializer = ConfirmVerificationSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        challenge = services.confirm_challenge(
            user=request.user, challenge_id=challenge_id, code=serializer.validated_data['code'],
        )
        return Response(confirmation_data(challenge), status=200)
