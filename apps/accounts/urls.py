import uuid

from django.urls import path, register_converter

from .views import (
    ActivityView,
    ConfirmVerificationView,
    DemoAccessView,
    DemoContactVerificationView,
    EmailVerificationView,
    LoginView,
    LogoutAllView,
    LogoutView,
    MeView,
    PhoneVerificationView,
    ReauthenticateView,
    RefreshView,
    RegisterView,
)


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
    path('auth/login/', LoginView.as_view(), name='auth-login'),
    path('auth/demo-access/', DemoAccessView.as_view(), name='auth-demo-access'),
    path('auth/refresh/', RefreshView.as_view(), name='auth-refresh'),
    path('auth/logout/', LogoutView.as_view(), name='auth-logout'),
    path('auth/logout-all/', LogoutAllView.as_view(), name='auth-logout-all'),
    path('auth/me/', MeView.as_view(), name='auth-me'),
    path('auth/reauthenticate/', ReauthenticateView.as_view(), name='auth-reauthenticate'),
    path('auth/activity/', ActivityView.as_view(), name='auth-activity'),
    path('auth/phone-verifications/', PhoneVerificationView.as_view(), name='auth-phone-verifications'),
    path('auth/email-verifications/', EmailVerificationView.as_view(), name='auth-email-verifications'),
    path(
        'auth/demo-email-verification/', DemoContactVerificationView.as_view(channel='EMAIL'),
        name='auth-demo-email-verification',
    ),
    path(
        'auth/demo-phone-verification/', DemoContactVerificationView.as_view(channel='PHONE'),
        name='auth-demo-phone-verification',
    ),
    path(
        'auth/verifications/<any_uuid:challenge_id>/confirm/',
        ConfirmVerificationView.as_view(),
        name='auth-verification-confirm',
    ),
]
