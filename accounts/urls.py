import uuid

from django.urls import path, register_converter

from .views import ConfirmVerificationView, EmailVerificationView, PhoneVerificationView, RegisterView


class AnyUUIDConverter:
    """Acepta cualquier representación válida de UUID (mayúsculas incluidas).

    El convertidor ``uuid`` de Django solo admite minúsculas. Lo que no sea UUID
    no coincide con la ruta y termina en 404 ``NOT_FOUND``.
    """

    regex = r'[^/]{32,45}'

    def to_python(self, value):
        return uuid.UUID(value)

    def to_url(self, value):
        return str(value)


register_converter(AnyUUIDConverter, 'any_uuid')

# Se incluyen en el espacio de nombres v1 desde config/urls.py.
urlpatterns = [
    path('auth/register/', RegisterView.as_view(), name='auth-register'),
    path('auth/phone-verifications/', PhoneVerificationView.as_view(), name='auth-phone-verifications'),
    path('auth/email-verifications/', EmailVerificationView.as_view(), name='auth-email-verifications'),
    path(
        'auth/verifications/<any_uuid:challenge_id>/confirm/',
        ConfirmVerificationView.as_view(),
        name='auth-verification-confirm',
    ),
]
