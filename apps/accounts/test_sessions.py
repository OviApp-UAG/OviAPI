import time
from contextlib import contextmanager
from concurrent.futures import ThreadPoolExecutor
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta
from io import BytesIO
from threading import Barrier, Event
from unittest.mock import patch
from uuid import UUID, uuid4

import jwt
from django.conf import settings
from django.db import connection, connections, transaction
from django.middleware.csrf import _mask_cipher_secret, _get_new_csrf_string
from django.test import RequestFactory, SimpleTestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.exceptions import ParseError, PermissionDenied
from rest_framework.test import APIClient

from apps.core.models import Association, Ranch, Vinculo
from apps.core.tests import APIAssertions
from . import services
from .authentication import OviJWTAuthentication
from .contact_security import EvidenceOrigin as ContactEvidenceOrigin
from .models import RegistroSeguridadSesion, SesionDispositivo, TokenRenovacion, User
from .parsers import SafeJSONParser
from .sensitive_action_policy import ActingSessionState, Factor, Freshness
from .serializers import instant, LoginSerializer, RefreshSerializer, LogoutSerializer
from .session_adapters import (
    SessionAuthorizationContext,
    acting_session_for_contact_security,
    acting_session_for_sensitive_policy,
    reauthentication_for_contact_security,
    reauthentication_freshness,
)


@contextmanager
def session_clock(tick):
    class FixedDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return tick.astimezone(tz) if tz else tick.replace(tzinfo=None)

    with (
        patch('apps.accounts.services.now', return_value=tick),
        patch('rest_framework_simplejwt.tokens.aware_utcnow', return_value=tick),
        patch('jwt.api_jwt.datetime', FixedDateTime),
    ):
        yield


class SessionTestDelivery:
    outbox = []

    def available(self):
        return True

    def send(self, *, channel, destination, code):
        self.outbox.append({"channel": channel, "destination": destination, "code": code})


class SessionInputContractTests(APIAssertions, SimpleTestCase):
    def test_login_accepts_only_canonical_uuid4_device_ids(self):
        identifier = uuid4()
        base = {'identifier': 'persona@example.com', 'password': 'contraseña de ensayo', 'client_type': 'MOBILE'}
        for value in (str(identifier), str(identifier).upper()):
            serializer = LoginSerializer(data={**base, 'device_id': value})
            self.assertTrue(serializer.is_valid(), serializer.errors)
            self.assertEqual(str(serializer.validated_data['device_id']), str(identifier))
        for value in (0, 1, True, None, '', str(UUID(int=0)), identifier.hex,
                      '6ba7b810-9dad-11d1-80b4-00c04fd430c8', '00000000-0000-4000-7000-000000000001'):
            with self.subTest(value=value):
                serializer = LoginSerializer(data={**base, 'device_id': value})
                self.assertFalse(serializer.is_valid())
                self.assertIn('device_id', serializer.errors)
                response = APIClient().post('/api/v1/auth/login/', {**base, 'device_id': value}, format='json')
                self.assert_api_error(response, 400, 'VALIDATION_ERROR')

    def test_refresh_and_logout_enforce_4096_character_token_limit(self):
        for serializer_type, route in ((RefreshSerializer, 'refresh'), (LogoutSerializer, 'logout')):
            serializer = serializer_type(data={'refresh_token': 'x' * 4096})
            self.assertTrue(serializer.is_valid(), serializer.errors)
            for value in ('x' * 4097, 'x' * 8192, '', 1, True):
                with self.subTest(route=route, length=len(value) if isinstance(value, str) else None):
                    serializer = serializer_type(data={'refresh_token': value})
                    self.assertFalse(serializer.is_valid())
                    self.assertIn('refresh_token', serializer.errors)
                    response = APIClient().post(f'/api/v1/auth/{route}/', {'refresh_token': value}, format='json')
                    self.assert_api_error(response, 400, 'VALIDATION_ERROR')


class SessionAPITests(APIAssertions, TransactionTestCase):
    databases = {"default"}
    reset_sequences = True
    password = "un ejemplo seguro de contraseña"

    def setUp(self):
        if connection.vendor != "postgresql":
            self.skipTest("API-006 se valida contra PostgreSQL.")
        self.current = timezone.now().replace(microsecond=0)
        self.user = User.objects.create_user(
            email="persona@example.com",
            phone="+523312345678",
            password=self.password,
            nombre="Persona Ejemplo",
            phone_verified=True,
            email_verified=True,
            date_joined=self.current,
        )
        self.client = APIClient()

    def login(
        self, *, client_type="MOBILE", identifier="persona@example.com", password=None, client=None, **headers,
    ):
        client = client or self.client
        response = client.post("/api/v1/auth/login/", {
            "identifier": identifier,
            "password": password or self.password,
            "client_type": client_type,
            "device_id": str(uuid4()),
            "device_name": "Prueba",
        }, format="json", **headers)
        return response

    @staticmethod
    def data(response):
        return response.json().get("data", {})

    @staticmethod
    def refresh_record(raw_token):
        jti = jwt.decode(raw_token, options={"verify_signature": False})["jti"]
        return TokenRenovacion.objects.get(jti=jti)

    @staticmethod
    def auth(client, access):
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    @staticmethod
    def csrf(client):
        secret = _get_new_csrf_string()
        client.cookies[settings.CSRF_COOKIE_NAME] = secret
        return {"HTTP_X_CSRFTOKEN": _mask_cipher_secret(secret)}

    @staticmethod
    def expired_access(token):
        claims = jwt.decode(token, options={"verify_signature": False})
        claims["exp"] = int(time.time()) - 1
        return jwt.encode(claims, settings.SECRET_KEY, algorithm="HS256")

    def test_verified_phone_and_email_login_and_unverified_rejection(self):
        for identifier in ("+52 (33) 1234-5678", "PERSONA@example.com"):
            with self.subTest(identifier=identifier):
                response = self.login(identifier=identifier)
                self.assertEqual(response.status_code, 200, response.content)
                self.assertEqual(self.data(response)["token_type"], "Bearer")
                self.assertEqual(self.data(response)["expires_in"], 900)
                self.assertIn("refresh_token", self.data(response))

        self.user.email_verified = False
        self.user.phone_verified = False
        self.user.save(update_fields=["email_verified", "phone_verified"])
        for identifier in ("persona@example.com", "+523312345678"):
            with self.subTest(unverified_identifier=identifier):
                allowed = self.login(identifier=identifier)
                self.assertEqual(allowed.status_code, 200, allowed.content)

        self.user.phone_verified = True
        self.user.save(update_fields=["phone_verified"])
        rejected_unverified_channel = self.login(identifier="persona@example.com")
        self.assert_api_error(rejected_unverified_channel, 401, "AUTHENTICATION_REQUIRED")
        self.assertEqual(rejected_unverified_channel["WWW-Authenticate"], "Bearer")
        self.assertEqual(
            RegistroSeguridadSesion.objects.filter(event="LOGIN_FAILURE").count(), 1,
        )

    def test_login_rechecks_password_after_locking_user_to_close_toctou_window(self):
        with patch("apps.accounts.services.check_password", side_effect=[True, False]) as check:
            rejected = self.login()

        self.assert_api_error(rejected, 401, "AUTHENTICATION_REQUIRED")
        self.assertEqual(check.call_count, 2)
        self.assertFalse(SesionDispositivo.objects.filter(user=self.user).exists())
        failure = RegistroSeguridadSesion.objects.get(event="LOGIN_FAILURE")
        self.assertEqual(failure.user_id, self.user.pk)
        self.assertIsNone(failure.session_id)

    def test_email_identifier_starting_with_plus_is_not_treated_as_phone(self):
        User.objects.create_user(
            email="+ventas@example.com",
            phone="+523399998877",
            password=self.password,
            email_verified=True,
        )
        response = self.login(identifier="+ventas@example.com")
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(
            SesionDispositivo.objects.get(pk=self.data(response)["session_id"]).user.email,
            "+ventas@example.com",
        )

    def test_unverified_duplicate_contacts_check_every_active_candidate(self):
        password_a = "frase segura exclusiva para cuenta A"
        password_b = "frase segura exclusiva para cuenta B"
        User.objects.create_user(
            email="sin-verificar-a@example.com", phone="+523398765432", password=password_a,
        )
        second = User.objects.create_user(
            email="sin-verificar-b@example.com", phone="+523398765432", password=password_b,
        )

        response = self.login(
            identifier="+523398765432", password=password_b,
        )
        self.assertEqual(response.status_code, 200, response.content)
        session = SesionDispositivo.objects.get(pk=self.data(response)["session_id"])
        self.assertEqual(session.user_id, second.pk)
        self.assertEqual(
            RegistroSeguridadSesion.objects.filter(event="LOGIN_FAILURE").count(), 0,
        )

    @override_settings(
        PRIVACY_NOTICE_VERSION="aviso-sesiones-qa",
        VERIFICATION_DELIVERY_BACKEND="apps.accounts.test_sessions.SessionTestDelivery",
    )
    def test_register_login_and_verify_first_contact(self):
        SessionTestDelivery.outbox.clear()
        registered_password = "frase de prueba larga y segura"
        registration = self.client.post("/api/v1/auth/register/", {
            "nombre": "Persona Nueva",
            "telefono": "+523312345679",
            "email": "persona.nueva@example.com",
            "password": registered_password,
            "privacy_notice_version": "aviso-sesiones-qa",
            "privacy_accepted": True,
        }, format="json")
        self.assertEqual(registration.status_code, 201, registration.content)
        user = User.objects.get(public_id=self.data(registration)["id"])
        self.assertFalse(user.phone_verified)
        self.assertFalse(user.email_verified)

        by_phone = self.login(
            identifier=user.phone, password=registered_password,
        )
        by_email = self.login(
            identifier=user.email, password=registered_password,
        )
        self.assertEqual(by_phone.status_code, 200, by_phone.content)
        self.assertEqual(by_email.status_code, 200, by_email.content)

        self.auth(self.client, self.data(by_phone)["access_token"])
        own = self.client.get("/api/v1/auth/me/")
        self.assertEqual(own.status_code, 200, own.content)
        outside_request = RequestFactory().get("/api/v1/business/private/")
        outside_request.META["HTTP_AUTHORIZATION"] = f"Bearer {self.data(by_phone)['access_token']}"
        with self.assertRaises(PermissionDenied):
            OviJWTAuthentication().authenticate(outside_request)
        blocked = self.client.post(
            "/api/v1/auth/reauthenticate/", {"password": registered_password}, format="json",
        )
        self.assert_api_error(blocked, 403, "PERMISSION_DENIED")

        challenge_response = self.client.post(
            "/api/v1/auth/phone-verifications/", {"telefono": user.phone}, format="json",
        )
        self.assertEqual(challenge_response.status_code, 202, challenge_response.content)
        challenge_id = self.data(challenge_response)["challenge_id"]
        code = SessionTestDelivery.outbox[-1]["code"]
        confirmed = self.client.post(
            f"/api/v1/auth/verifications/{challenge_id}/confirm/", {"code": code}, format="json",
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.content)
        user.refresh_from_db()
        self.assertTrue(user.phone_verified)
        self.assertFalse(user.email_verified)
        outside_request = RequestFactory().get("/api/v1/business/private/")
        outside_request.META["HTTP_AUTHORIZATION"] = f"Bearer {self.data(by_phone)['access_token']}"
        authenticated = OviJWTAuthentication().authenticate(outside_request)
        self.assertEqual(authenticated[0].pk, user.pk)

        now_allowed = self.client.post(
            "/api/v1/auth/reauthenticate/", {"password": registered_password}, format="json",
        )
        self.assertEqual(now_allowed.status_code, 200, now_allowed.content)

    @override_settings(VERIFICATION_DELIVERY_BACKEND="apps.accounts.test_sessions.SessionTestDelivery")
    def test_verification_writes_require_csrf_when_refresh_cookie_accompanies_bearer(self):
        SessionTestDelivery.outbox.clear()
        self.user.phone_verified = False
        self.user.email_verified = False
        self.user.save(update_fields=["phone_verified", "email_verified"])
        mobile_login = self.login()
        self.auth(self.client, self.data(mobile_login)["access_token"])

        web_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(web_client)
        web_login = self.login(client_type="WEB", client=web_client, **csrf_headers)
        self.assertEqual(web_login.status_code, 200, web_login.content)
        csrf_client = APIClient(enforce_csrf_checks=True)
        self.auth(csrf_client, self.data(mobile_login)["access_token"])
        csrf_client.cookies["ovi_refresh_token"] = web_client.cookies["ovi_refresh_token"].value

        blocked_challenge = csrf_client.post(
            "/api/v1/auth/phone-verifications/", {"telefono": self.user.phone}, format="json",
        )
        self.assert_api_error(blocked_challenge, 403, "PERMISSION_DENIED")
        del csrf_client.cookies["ovi_refresh_token"]

        challenge_response = csrf_client.post(
            "/api/v1/auth/phone-verifications/", {"telefono": self.user.phone}, format="json",
        )
        self.assertEqual(challenge_response.status_code, 202, challenge_response.content)
        challenge_id = self.data(challenge_response)["challenge_id"]
        code = SessionTestDelivery.outbox[-1]["code"]

        csrf_client.cookies["ovi_refresh_token"] = web_client.cookies["ovi_refresh_token"].value
        blocked_confirmation = csrf_client.post(
            f"/api/v1/auth/verifications/{challenge_id}/confirm/", {"code": code}, format="json",
        )
        self.assert_api_error(blocked_confirmation, 403, "PERMISSION_DENIED")
        del csrf_client.cookies["ovi_refresh_token"]

        confirmed = csrf_client.post(
            f"/api/v1/auth/verifications/{challenge_id}/confirm/", {"code": code}, format="json",
        )
        self.assertEqual(confirmed.status_code, 200, confirmed.content)

    def test_login_mobile_issues_access_and_refresh_with_fixed_expiries(self):
        with patch("apps.accounts.services.now", return_value=self.current):
            response = self.login()
        self.assertEqual(response.status_code, 200, response.content)
        data = self.data(response)
        self.assertEqual(data["token_type"], "Bearer")
        self.assertEqual(data["expires_in"], 900)
        self.assertIn("refresh_token", data)
        session = SesionDispositivo.objects.get(pk=data["session_id"])
        self.assertEqual(session.absolute_expires_at, self.current + timedelta(days=30))
        self.assertEqual(session.reauthenticated_at, self.current)
        decoded = jwt.decode(data["access_token"], options={"verify_signature": False})
        self.assertEqual(decoded["exp"] - decoded["iat"], 900)
        self.assertEqual(decoded["user_id"], str(self.user.public_id))
        self.assertEqual(decoded["session_id"], str(session.pk))
        self.assertEqual(TokenRenovacion.objects.get(session=session).jti,
                         jwt.decode(data["refresh_token"], options={"verify_signature": False})["jti"])

    def test_login_stores_uppercase_uuid4_device_id_canonically(self):
        device = uuid4()
        response = self.client.post('/api/v1/auth/login/', {
            'identifier': self.user.email, 'password': self.password, 'client_type': 'MOBILE',
            'device_id': str(device).upper(),
        }, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        session = SesionDispositivo.objects.get(pk=self.data(response)['session_id'])
        self.assertEqual(str(session.device_id), str(device))

    def test_access_token_expiration_returns_401_bearer(self):
        response = self.login()
        access = self.data(response)["access_token"]
        claims = jwt.decode(access, options={"verify_signature": False})
        claims["exp"] = int(time.time()) - 1
        expired = jwt.encode(claims, settings.SECRET_KEY, algorithm="HS256")
        self.auth(self.client, expired)
        response = self.client.get("/api/v1/auth/me/")
        self.assert_api_error(response, 401, "AUTHENTICATION_REQUIRED")
        self.assertEqual(response["WWW-Authenticate"], "Bearer")

    def test_authentication_activity_update_is_monotonic(self):
        login_response = self.login()
        session = SesionDispositivo.objects.get(pk=self.data(login_response)["session_id"])
        later_activity = self.current + timedelta(minutes=2)
        SesionDispositivo.objects.filter(pk=session.pk).update(last_user_activity_at=later_activity)

        request = RequestFactory().get("/api/v1/business/private/")
        request.META["HTTP_AUTHORIZATION"] = f"Bearer {self.data(login_response)['access_token']}"
        with patch("apps.accounts.services.now", return_value=self.current + timedelta(minutes=1)):
            OviJWTAuthentication().authenticate(request)
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, later_activity)

    def test_reauthenticate_csrf_failure_does_not_extend_activity(self):
        web_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(web_client)
        with patch("apps.accounts.services.now", return_value=self.current):
            login_response = self.login(client_type="WEB", client=web_client, **csrf_headers)
        self.assertEqual(login_response.status_code, 200, login_response.content)
        session = SesionDispositivo.objects.get(pk=self.data(login_response)["session_id"])
        self.auth(web_client, self.data(login_response)["access_token"])
        later = self.current + timedelta(minutes=1)

        with patch("apps.accounts.services.now", return_value=later):
            rejected = web_client.post(
                "/api/v1/auth/reauthenticate/", {"password": self.password}, format="json",
            )
        self.assert_api_error(rejected, 403, "PERMISSION_DENIED")
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, self.current)
        self.assertEqual(session.reauthenticated_at, self.current)

    def test_reauthentication_logs_and_limits_failed_password_attempts(self):
        login_response = self.login()
        session = SesionDispositivo.objects.get(pk=self.data(login_response)["session_id"])
        previous_reauthenticated_at = session.reauthenticated_at
        self.auth(self.client, self.data(login_response)["access_token"])

        with (
            patch("apps.accounts.services.now", return_value=self.current),
            patch("apps.accounts.services.REAUTH_FAILURE_SESSION_LIMIT", 2),
            patch("apps.accounts.services.REAUTH_FAILURE_ACCOUNT_LIMIT", 10),
        ):
            for _ in range(2):
                failed = self.client.post(
                    "/api/v1/auth/reauthenticate/", {"password": "incorrecta"}, format="json",
                )
                self.assert_api_error(failed, 401, "AUTHENTICATION_REQUIRED")
            limited = self.client.post(
                "/api/v1/auth/reauthenticate/", {"password": "incorrecta"}, format="json",
            )

        self.assert_api_error(limited, 429, "RATE_LIMITED")
        failures = RegistroSeguridadSesion.objects.filter(
            event="LOGIN_FAILURE", user=self.user, session=session,
        )
        self.assertEqual(failures.count(), 2)
        session.refresh_from_db()
        self.assertEqual(session.reauthenticated_at, previous_reauthenticated_at)

    def test_reauthentication_failure_limit_is_shared_across_account_sessions(self):
        first_login = self.login()
        first_session = self.data(first_login)["session_id"]
        second_login = self.login()
        second_session = self.data(second_login)["session_id"]

        with (
            patch("apps.accounts.services.now", return_value=self.current),
            patch("apps.accounts.services.REAUTH_FAILURE_SESSION_LIMIT", 5),
            patch("apps.accounts.services.REAUTH_FAILURE_ACCOUNT_LIMIT", 2),
        ):
            self.auth(self.client, self.data(first_login)["access_token"])
            first_failure = self.client.post(
                "/api/v1/auth/reauthenticate/", {"password": "incorrecta"}, format="json",
            )
            self.assert_api_error(first_failure, 401, "AUTHENTICATION_REQUIRED")

            self.auth(self.client, self.data(second_login)["access_token"])
            second_failure = self.client.post(
                "/api/v1/auth/reauthenticate/", {"password": "incorrecta"}, format="json",
            )
            self.assert_api_error(second_failure, 401, "AUTHENTICATION_REQUIRED")

            limited = self.client.post(
                "/api/v1/auth/reauthenticate/", {"password": self.password}, format="json",
            )

        self.assert_api_error(limited, 429, "RATE_LIMITED")
        self.assertCountEqual(
            RegistroSeguridadSesion.objects.filter(
                event="LOGIN_FAILURE", user=self.user,
            ).values_list("session_id", flat=True),
            [UUID(first_session), UUID(second_session)],
        )

    def test_login_refresh_and_logout_ignore_an_expired_bearer_header(self):
        initial = self.login()
        expired = self.expired_access(self.data(initial)["access_token"])
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {expired}")

        logged_in = self.login(identifier="persona@example.com")
        self.assertEqual(logged_in.status_code, 200, logged_in.content)
        refresh_token = self.data(logged_in)["refresh_token"]
        rotated = self.client.post(
            "/api/v1/auth/refresh/", {"refresh_token": refresh_token}, format="json",
        )
        self.assertEqual(rotated.status_code, 200, rotated.content)
        next_refresh = self.data(rotated)["refresh_token"]
        self.assertNotEqual(next_refresh, refresh_token)

        logged_out = self.client.post(
            "/api/v1/auth/logout/", {"refresh_token": next_refresh}, format="json",
        )
        self.assertEqual(logged_out.status_code, 204, logged_out.content)
        session = SesionDispositivo.objects.get(pk=self.data(logged_in)["session_id"])
        self.assertEqual(session.status, "REVOKED")

        web_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(web_client)
        web_login = self.login(
            client_type="WEB", client=web_client, **csrf_headers,
        )
        self.assertEqual(web_login.status_code, 200, web_login.content)
        web_data = self.data(web_login)
        web_client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {self.expired_access(web_data['access_token'])}",
        )
        cookie_logout = web_client.post(
            "/api/v1/auth/logout/", {}, format="json", **csrf_headers,
        )
        self.assertEqual(cookie_logout.status_code, 204, cookie_logout.content)
        self.assertEqual(
            SesionDispositivo.objects.get(pk=web_data["session_id"]).status, "REVOKED",
        )
        cleared_cookie = cookie_logout.cookies["ovi_refresh_token"]
        self.assertEqual(cleared_cookie.value, "")
        self.assertEqual(cleared_cookie["max-age"], 0)
        self.assertLess(parsedate_to_datetime(cleared_cookie["expires"]), timezone.now())
        self.assertEqual(cleared_cookie["path"], "/api/v1/auth/")

    def test_login_failure_throttle_uses_a_moving_origin_window(self):
        origin = "192.0.2.88"
        with patch("apps.accounts.services.LOGIN_FAILURE_LIMIT", 2):
            with patch("apps.accounts.services.now", return_value=self.current):
                for _ in range(2):
                    failed = self.login(password="incorrecta", REMOTE_ADDR=origin)
                    self.assert_api_error(failed, 401, "AUTHENTICATION_REQUIRED")

                with patch("apps.accounts.services.check_password") as check_password:
                    throttled = self.login(password="incorrecta", REMOTE_ADDR=origin)
                self.assert_api_error(throttled, 429, "RATE_LIMITED")
                check_password.assert_not_called()
                self.assertEqual(
                    RegistroSeguridadSesion.objects.filter(event="LOGIN_FAILURE").count(), 2,
                )

            after_window = self.current + timedelta(hours=1, seconds=1)
            with patch("apps.accounts.services.now", return_value=after_window):
                allowed = self.login(REMOTE_ADDR=origin)
            self.assertEqual(allowed.status_code, 200, allowed.content)

    def test_refresh_rotates_without_extending_absolute_expiry_and_reuse_revokes(self):
        with patch("apps.accounts.services.now", return_value=self.current):
            login_response = self.login()
        original = self.data(login_response)["refresh_token"]
        session_id = self.data(login_response)["session_id"]
        absolute = SesionDispositivo.objects.get(pk=session_id).absolute_expires_at
        later = self.current + timedelta(days=1)
        with patch("apps.accounts.services.now", return_value=later):
            rotated = self.client.post("/api/v1/auth/refresh/", {"refresh_token": original}, format="json")
        self.assertEqual(rotated.status_code, 200, rotated.content)
        next_token = self.data(rotated)["refresh_token"]
        session = SesionDispositivo.objects.get(pk=session_id)
        self.assertEqual(session.absolute_expires_at, absolute)
        self.assertEqual(session.last_user_activity_at, self.current)
        self.assertEqual(TokenRenovacion.objects.get(jti=jwt.decode(
            original, options={"verify_signature": False},
        )["jti"]).consumed_at, later)
        new_record = TokenRenovacion.objects.get(jti=jwt.decode(
            next_token, options={"verify_signature": False},
        )["jti"])
        self.assertEqual(new_record.expires_at, absolute)

        with patch("apps.accounts.services.now", return_value=later + timedelta(seconds=1)):
            reused = self.client.post("/api/v1/auth/refresh/", {"refresh_token": original}, format="json")
        self.assert_api_error(reused, 401, "AUTHENTICATION_REQUIRED")
        self.assertEqual(reused["WWW-Authenticate"], "Bearer")
        session.refresh_from_db()
        self.assertEqual(session.status, "REVOKED")
        self.assertEqual(session.revocation_reason, "REFRESH_REUSE_DETECTED")
        self.assertTrue(TokenRenovacion.objects.filter(session=session, revoked_at__isnull=False).exists())

    def test_absolute_session_expiry_rejects_authenticated_request_and_refresh_at_boundary(self):
        login_response = self.login()
        data = self.data(login_response)
        session = SesionDispositivo.objects.get(pk=data["session_id"])
        expiry = session.absolute_expires_at

        self.auth(self.client, data["access_token"])
        with patch("apps.accounts.services.now", return_value=expiry):
            authenticated = self.client.get("/api/v1/auth/me/")
        self.assert_api_error(authenticated, 401, "AUTHENTICATION_REQUIRED")

        self.client.credentials()
        with patch("apps.accounts.services.now", return_value=expiry):
            refreshed = self.client.post(
                "/api/v1/auth/refresh/", {"refresh_token": data["refresh_token"]}, format="json",
            )
        self.assert_api_error(refreshed, 401, "AUTHENTICATION_REQUIRED")
        session.refresh_from_db()
        self.assertEqual(session.status, "EXPIRED")

    def test_refresh_concurrency_consumes_once_then_reuse_revokes_whole_session(self):
        login_response = self.login()
        token = self.data(login_response)["refresh_token"]
        session_id = self.data(login_response)["session_id"]
        start = Barrier(2, timeout=15)

        def refresh_once():
            try:
                start.wait()
                return APIClient().post(
                    "/api/v1/auth/refresh/", {"refresh_token": token}, format="json",
                )
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            responses = [future.result(timeout=30) for future in [executor.submit(refresh_once) for _ in range(2)]]
        self.assertCountEqual([response.status_code for response in responses], [200, 401])
        self.assertEqual(SesionDispositivo.objects.get(pk=session_id).status, "REVOKED")

    def test_web_cookie_attributes_and_cookie_forces_csrf_even_if_body_says_mobile(self):
        missing_csrf_client = APIClient(enforce_csrf_checks=True)
        missing = self.login(client_type="WEB", client=missing_csrf_client)
        self.assert_api_error(missing, 403, "PERMISSION_DENIED")

        csrf_client = APIClient(enforce_csrf_checks=True)
        headers = self.csrf(csrf_client)
        response = self.login(client_type="WEB", client=csrf_client, **headers)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertNotIn("refresh_token", self.data(response))
        cookie = response.cookies["ovi_refresh_token"]
        self.assertTrue(cookie["httponly"])
        self.assertEqual(cookie["samesite"], "Lax")
        self.assertEqual(cookie["path"], "/api/v1/auth/")
        self.assertEqual(cookie["secure"], not settings.DEBUG)
        self.assertEqual(cookie["domain"], "")

        no_csrf_client = APIClient(enforce_csrf_checks=True)
        no_csrf_client.cookies["ovi_refresh_token"] = cookie.value
        rejected = no_csrf_client.post(
            "/api/v1/auth/refresh/", {"client_type": "MOBILE"}, format="json",
        )
        self.assert_api_error(rejected, 403, "PERMISSION_DENIED")

        previous_refresh = cookie.value
        csrf_client.cookies["ovi_refresh_token"] = previous_refresh
        rotated = csrf_client.post(
            "/api/v1/auth/refresh/", {}, format="json", **headers,
        )
        self.assertEqual(rotated.status_code, 200, rotated.content)
        next_refresh = csrf_client.cookies["ovi_refresh_token"].value
        self.assertTrue(next_refresh)
        self.assertNotEqual(next_refresh, previous_refresh)

    def test_refresh_accepts_web_cookie_and_mobile_body_channels(self):
        web_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(web_client)
        web_login = self.login(client_type="WEB", client=web_client, **csrf_headers)
        self.assertEqual(web_login.status_code, 200, web_login.content)
        web_token = web_client.cookies["ovi_refresh_token"].value
        web_record = self.refresh_record(web_token)

        web_refresh = web_client.post(
            "/api/v1/auth/refresh/", {}, format="json", **csrf_headers,
        )
        self.assertEqual(web_refresh.status_code, 200, web_refresh.content)
        web_record.refresh_from_db()
        self.assertIsNotNone(web_record.consumed_at)

        mobile_login = self.login()
        self.assertEqual(mobile_login.status_code, 200, mobile_login.content)
        mobile_token = self.data(mobile_login)["refresh_token"]
        mobile_record = self.refresh_record(mobile_token)
        mobile_refresh = self.client.post(
            "/api/v1/auth/refresh/", {"refresh_token": mobile_token}, format="json",
        )
        self.assertEqual(mobile_refresh.status_code, 200, mobile_refresh.content)
        mobile_record.refresh_from_db()
        self.assertIsNotNone(mobile_record.consumed_at)

    def test_refresh_rejects_simultaneous_cookie_and_body_without_consuming_either(self):
        web_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(web_client)
        web_login = self.login(client_type="WEB", client=web_client, **csrf_headers)
        self.assertEqual(web_login.status_code, 200, web_login.content)
        web_token = web_client.cookies["ovi_refresh_token"].value
        mobile_login = self.login()
        self.assertEqual(mobile_login.status_code, 200, mobile_login.content)
        mobile_token = self.data(mobile_login)["refresh_token"]
        web_record = self.refresh_record(web_token)
        mobile_record = self.refresh_record(mobile_token)

        rejected = web_client.post(
            "/api/v1/auth/refresh/", {"refresh_token": mobile_token}, format="json", **csrf_headers,
        )
        self.assert_api_error(rejected, 401, "AUTHENTICATION_REQUIRED")
        web_record.refresh_from_db()
        mobile_record.refresh_from_db()
        self.assertIsNone(web_record.consumed_at)
        self.assertIsNone(mobile_record.consumed_at)
        self.assertEqual(web_record.session.status, "ACTIVE")
        self.assertEqual(mobile_record.session.status, "ACTIVE")

    def test_refresh_rejects_web_token_in_body_without_consuming_it(self):
        web_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(web_client)
        web_login = self.login(client_type="WEB", client=web_client, **csrf_headers)
        self.assertEqual(web_login.status_code, 200, web_login.content)
        web_token = web_client.cookies["ovi_refresh_token"].value
        record = self.refresh_record(web_token)
        del web_client.cookies["ovi_refresh_token"]

        rejected = web_client.post(
            "/api/v1/auth/refresh/", {"refresh_token": web_token}, format="json",
        )
        self.assert_api_error(rejected, 401, "AUTHENTICATION_REQUIRED")
        record.refresh_from_db()
        self.assertIsNone(record.consumed_at)
        self.assertEqual(record.session.status, "ACTIVE")

    def test_refresh_rejects_mobile_token_in_cookie_without_consuming_it(self):
        mobile_login = self.login()
        self.assertEqual(mobile_login.status_code, 200, mobile_login.content)
        mobile_token = self.data(mobile_login)["refresh_token"]
        record = self.refresh_record(mobile_token)
        cookie_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(cookie_client)
        cookie_client.cookies["ovi_refresh_token"] = mobile_token

        rejected = cookie_client.post(
            "/api/v1/auth/refresh/", {}, format="json", **csrf_headers,
        )
        self.assert_api_error(rejected, 401, "AUTHENTICATION_REQUIRED")
        record.refresh_from_db()
        self.assertIsNone(record.consumed_at)
        self.assertEqual(record.session.status, "ACTIVE")
        self.assertEqual(cookie_client.cookies["ovi_refresh_token"].value, mobile_token)

    def test_django_session_cookie_cannot_bypass_product_session_revocation(self):
        ranch = Ranch.objects.create(name='Rancho QA', country='MX', state='Jalisco',
            municipality='QA', locality='QA', descriptive_location='QA', official_owner=self.user)
        Vinculo.objects.create(user=self.user, ranch=ranch, scope_type='RANCH', profile='OWNER',
            permissions=['ranch.read'], status='ACTIVE', valid_from=self.current - timedelta(days=1))
        legacy = APIClient()
        legacy.force_login(self.user)
        self.assert_api_error(legacy.get('/api/v1/ranches/'), 401, 'AUTHENTICATION_REQUIRED')
        login = self.login()
        self.auth(self.client, self.data(login)['access_token'])
        self.assertEqual(self.client.get('/api/v1/ranches/').status_code, 200)
        logout = self.client.post('/api/v1/auth/logout-all/', {}, format='json')
        self.assertEqual(logout.status_code, 204, logout.content)
        self.assertFalse(SesionDispositivo.objects.filter(user=self.user, status='ACTIVE').exists())
        self.assert_api_error(legacy.get('/api/v1/ranches/'), 401, 'AUTHENTICATION_REQUIRED')
        self.assert_api_error(self.client.get('/api/v1/ranches/'), 401, 'AUTHENTICATION_REQUIRED')

    def web_activity_client(self):
        client = APIClient(enforce_csrf_checks=True)
        csrf = self.csrf(client)
        with session_clock(self.current):
            login = self.login(client_type='WEB', client=client, **csrf)
        self.assertEqual(login.status_code, 200, login.content)
        data = self.data(login)
        self.auth(client, data['access_token'])
        return client, csrf, SesionDispositivo.objects.get(pk=data['session_id'])

    def test_background_polling_and_refresh_do_not_prevent_web_idle_lock(self):
        client, csrf, session = self.web_activity_client()
        for minutes in (10, 20):
            with session_clock(self.current + timedelta(minutes=minutes)):
                # A background poll must not turn an automatic refresh into user activity.
                poll = client.get('/api/v1/auth/me/')
                self.assertEqual(poll.status_code, 200, poll.content)
                refreshed = client.post('/api/v1/auth/refresh/', {}, format='json', **csrf)
                self.assertEqual(refreshed.status_code, 200, refreshed.content)
                self.auth(client, self.data(refreshed)['access_token'])
                self.assertEqual(client.get('/api/v1/auth/me/').status_code, 200)
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, self.current)
        with session_clock(self.current + timedelta(minutes=31)):
            self.assert_api_error(client.get('/api/v1/auth/me/'), 401, 'AUTHENTICATION_REQUIRED')
            locked = client.post('/api/v1/auth/activity/', {}, format='json', **csrf)
            self.assert_api_error(locked, 401, 'AUTHENTICATION_REQUIRED')
            refreshed = client.post('/api/v1/auth/refresh/', {}, format='json', **csrf)
            self.assert_api_error(refreshed, 401, 'AUTHENTICATION_REQUIRED')
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, self.current)

    def test_explicit_web_activity_keeps_session_alive_without_reauthenticating(self):
        client, csrf, session = self.web_activity_client()
        for minutes in (10, 20, 31):
            with session_clock(self.current + timedelta(minutes=minutes)):
                refreshed = client.post('/api/v1/auth/refresh/', {}, format='json', **csrf)
                self.assertEqual(refreshed.status_code, 200, refreshed.content)
                self.auth(client, self.data(refreshed)['access_token'])
                activity = client.post('/api/v1/auth/activity/', {}, format='json', **csrf)
                self.assertEqual(activity.status_code, 204, activity.content)
                self.assertEqual(activity['Cache-Control'], 'no-store')
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, self.current + timedelta(minutes=31))
        self.assertEqual(session.reauthenticated_at, self.current)
        self.assertEqual(session.absolute_expires_at, self.current + timedelta(days=30))

    def test_activity_requires_csrf_and_current_refresh_of_the_same_session(self):
        client, csrf, session = self.web_activity_client()
        with session_clock(self.current + timedelta(minutes=1)):
            self.assert_api_error(client.post('/api/v1/auth/activity/', {}, format='json'), 403, 'PERMISSION_DENIED')
            raw = client.cookies['ovi_refresh_token'].value
            del client.cookies['ovi_refresh_token']
            missing = client.post('/api/v1/auth/activity/', {}, format='json', **csrf)
            self.assert_api_error(missing, 401, 'AUTHENTICATION_REQUIRED')
            other, _, _ = self.web_activity_client()
            client.cookies['ovi_refresh_token'] = other.cookies['ovi_refresh_token'].value
            foreign = client.post('/api/v1/auth/activity/', {}, format='json', **csrf)
            self.assert_api_error(foreign, 401, 'AUTHENTICATION_REQUIRED')
            client.cookies['ovi_refresh_token'] = raw
            extra = client.post('/api/v1/auth/activity/', {'timestamp': instant(self.current)}, format='json', **csrf)
            self.assert_api_error(extra, 400, 'VALIDATION_ERROR')
            TokenRenovacion.objects.filter(pk=self.refresh_record(raw).pk).update(consumed_at=self.current)
            consumed = client.post('/api/v1/auth/activity/', {}, format='json', **csrf)
            self.assert_api_error(consumed, 401, 'AUTHENTICATION_REQUIRED')
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, self.current)

    def test_activity_rechecks_refresh_after_cookie_resolution(self):
        client, csrf, session = self.web_activity_client()
        original = services.resolve_reauthentication_refresh

        def consume_after_resolution(raw):
            resolved = original(raw)
            self.assertIsNotNone(resolved)
            TokenRenovacion.objects.filter(pk=resolved[2].pk).update(consumed_at=self.current)
            return resolved

        with session_clock(self.current + timedelta(minutes=1)), patch(
            'apps.accounts.services.resolve_reauthentication_refresh', side_effect=consume_after_resolution,
        ):
            response = client.post('/api/v1/auth/activity/', {}, format='json', **csrf)
        self.assert_api_error(response, 401, 'AUTHENTICATION_REQUIRED')
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, self.current)

    def test_activity_racing_refresh_never_deadlocks_or_revokes_the_session(self):
        client, csrf, session = self.web_activity_client()
        authorization = client._credentials['HTTP_AUTHORIZATION']
        cookies = {key: value.value for key, value in client.cookies.items()}
        barrier = Barrier(2)

        def send(action):
            concurrent_client = APIClient(enforce_csrf_checks=True)
            for key, value in cookies.items():
                concurrent_client.cookies[key] = value
            concurrent_client.credentials(HTTP_AUTHORIZATION=authorization)
            try:
                barrier.wait(timeout=10)
                response = concurrent_client.post(f'/api/v1/auth/{action}/', {}, format='json', **csrf)
                return action, response.status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            results = dict(executor.map(send, ('activity', 'refresh')))
        self.assertEqual(results['refresh'], 200)
        self.assertIn(results['activity'], (204, 401))
        session.refresh_from_db()
        self.assertEqual(session.status, 'ACTIVE')
        self.assertEqual(TokenRenovacion.objects.filter(session=session, consumed_at__isnull=True, revoked_at__isnull=True).count(), 1)

    def test_web_idle_blocks_business_and_refresh_without_resetting_activity_then_reauth_unlocks(self):
        # A WEB session and cookie path are created with valid CSRF, for direct inactivity checks.
        web_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(web_client)
        with patch("apps.accounts.services.now", return_value=self.current):
            web_login = self.login(client_type="WEB", client=web_client, **csrf_headers)
        self.assertEqual(web_login.status_code, 200, web_login.content)
        data = self.data(web_login)
        session = SesionDispositivo.objects.get(pk=data["session_id"])
        self.auth(web_client, data["access_token"])
        locked_time = self.current + timedelta(minutes=31)

        with patch("apps.accounts.services.now", return_value=locked_time):
            blocked = web_client.get("/api/v1/auth/me/")
        self.assert_api_error(blocked, 401, "AUTHENTICATION_REQUIRED")
        before = session.last_user_activity_at
        web_client.credentials()
        with patch("apps.accounts.services.now", return_value=locked_time):
            refresh = web_client.post(
                "/api/v1/auth/refresh/", {}, format="json", **csrf_headers,
            )
        self.assert_api_error(refresh, 401, "AUTHENTICATION_REQUIRED")
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, before)

        self.auth(web_client, data["access_token"])
        with patch("apps.accounts.services.now", return_value=locked_time):
            wrong_password = web_client.post(
                "/api/v1/auth/reauthenticate/", {"password": "incorrecta"}, format="json", **csrf_headers,
            )
        self.assert_api_error(wrong_password, 401, "AUTHENTICATION_REQUIRED")
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, before)
        self.assertEqual(session.status, "ACTIVE")

        with (
            patch("apps.accounts.services.now", return_value=locked_time),
            patch("rest_framework_simplejwt.tokens.aware_utcnow", return_value=locked_time),
        ):
            reauth = web_client.post(
                "/api/v1/auth/reauthenticate/", {"password": self.password}, format="json", **csrf_headers,
            )
        self.assertEqual(reauth.status_code, 200, reauth.content)
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, locked_time)
        self.assertEqual(session.reauthenticated_at, locked_time)
        self.assertEqual(session.absolute_expires_at, self.current + timedelta(days=30))
        self.assertEqual(self.data(reauth)["valid_until"], instant(locked_time + timedelta(minutes=5)))

        previous_refresh = web_client.cookies["ovi_refresh_token"].value
        with (
            patch("apps.accounts.services.now", return_value=locked_time),
            patch("rest_framework_simplejwt.tokens.aware_utcnow", return_value=locked_time),
        ):
            refreshed = web_client.post(
                "/api/v1/auth/refresh/", {}, format="json", **csrf_headers,
            )
        self.assertEqual(refreshed.status_code, 200, refreshed.content)
        next_refresh = web_client.cookies["ovi_refresh_token"].value
        self.assertTrue(next_refresh)
        self.assertNotEqual(next_refresh, previous_refresh)

    def test_reauthenticate_can_fall_back_to_valid_web_refresh_cookie_with_csrf(self):
        web_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(web_client)
        with patch("apps.accounts.services.now", return_value=self.current):
            login_response = self.login(client_type="WEB", client=web_client, **csrf_headers)
        self.assertEqual(login_response.status_code, 200, login_response.content)
        session = SesionDispositivo.objects.get(pk=self.data(login_response)["session_id"])
        locked_time = self.current + timedelta(minutes=31)

        with patch("apps.accounts.services.now", return_value=locked_time):
            missing_csrf = web_client.post(
                "/api/v1/auth/reauthenticate/", {"password": self.password}, format="json",
            )
        self.assert_api_error(missing_csrf, 403, "PERMISSION_DENIED")

        with patch("apps.accounts.services.now", return_value=locked_time):
            reauth = web_client.post(
                "/api/v1/auth/reauthenticate/", {"password": self.password}, format="json", **csrf_headers,
            )
        self.assertEqual(reauth.status_code, 200, reauth.content)
        session.refresh_from_db()
        self.assertEqual(session.reauthenticated_at, locked_time)
        self.assertEqual(session.last_user_activity_at, locked_time)

    def test_reauthenticate_rejects_refresh_consumed_after_authentication(self):
        web_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(web_client)
        with patch("apps.accounts.services.now", return_value=self.current):
            login_response = self.login(client_type="WEB", client=web_client, **csrf_headers)
        self.assertEqual(login_response.status_code, 200, login_response.content)
        session = SesionDispositivo.objects.get(pk=self.data(login_response)["session_id"])
        refresh_token = web_client.cookies["ovi_refresh_token"].value
        previous_reauthenticated_at = session.reauthenticated_at

        auth_completed = Event()
        allow_reauthentication = Event()
        real_reauthenticate = services.reauthenticate_session

        def delay_before_reauthentication_lock(**kwargs):
            connections.close_all()
            try:
                auth_completed.set()
                if not allow_reauthentication.wait(timeout=10):
                    raise TimeoutError("No se permitió continuar la reautenticación.")
                return real_reauthenticate(**kwargs)
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as executor:
            with patch(
                "apps.accounts.views.services.reauthenticate_session",
                side_effect=delay_before_reauthentication_lock,
            ):
                reauthentication = executor.submit(
                    web_client.post,
                    "/api/v1/auth/reauthenticate/",
                    {"password": self.password},
                    format="json",
                    **csrf_headers,
                )
                try:
                    self.assertTrue(auth_completed.wait(timeout=10))
                    rotated = services.rotate_refresh_token(
                        raw_token=refresh_token,
                        origin_fingerprint_value="c" * 64,
                    )
                    self.assertIsNotNone(rotated)
                finally:
                    allow_reauthentication.set()
                response = reauthentication.result(timeout=15)

        self.assert_api_error(response, 401, "AUTHENTICATION_REQUIRED")
        session.refresh_from_db()
        self.assertEqual(session.reauthenticated_at, previous_reauthenticated_at)

    def test_reauthenticate_rejects_expired_bearer_when_cookie_is_another_session(self):
        client_a = APIClient(enforce_csrf_checks=True)
        csrf_a = self.csrf(client_a)
        with patch("apps.accounts.services.now", return_value=self.current):
            login_a = self.login(client_type="WEB", client=client_a, **csrf_a)
        self.assertEqual(login_a.status_code, 200, login_a.content)
        data_a = self.data(login_a)

        client_b = APIClient(enforce_csrf_checks=True)
        csrf_b = self.csrf(client_b)
        with patch("apps.accounts.services.now", return_value=self.current):
            login_b = self.login(client_type="WEB", client=client_b, **csrf_b)
        self.assertEqual(login_b.status_code, 200, login_b.content)
        data_b = self.data(login_b)
        client_b.credentials(
            HTTP_AUTHORIZATION=f"Bearer {self.expired_access(data_a['access_token'])}",
        )
        locked_time = self.current + timedelta(minutes=31)

        with (
            patch("apps.accounts.services.now", return_value=locked_time),
            patch("rest_framework_simplejwt.tokens.aware_utcnow", return_value=locked_time),
        ):
            rejected = client_b.post(
                "/api/v1/auth/reauthenticate/", {"password": self.password}, format="json", **csrf_b,
            )
        self.assert_api_error(rejected, 401, "AUTHENTICATION_REQUIRED")
        for data in (data_a, data_b):
            session = SesionDispositivo.objects.get(pk=data["session_id"])
            self.assertEqual(session.status, "ACTIVE")
            self.assertEqual(session.reauthenticated_at, self.current)

    def test_expired_bearer_reauth_requires_own_refresh_cookie_with_csrf(self):
        web_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(web_client)
        with patch("apps.accounts.services.now", return_value=self.current):
            login_response = self.login(client_type="WEB", client=web_client, **csrf_headers)
        self.assertEqual(login_response.status_code, 200, login_response.content)
        data = self.data(login_response)
        session = SesionDispositivo.objects.get(pk=data["session_id"])
        own_refresh = web_client.cookies["ovi_refresh_token"].value
        del web_client.cookies["ovi_refresh_token"]
        web_client.credentials(
            HTTP_AUTHORIZATION=f"Bearer {self.expired_access(data['access_token'])}",
        )
        locked_time = self.current + timedelta(minutes=31)

        with (
            patch("apps.accounts.services.now", return_value=locked_time),
            patch("rest_framework_simplejwt.tokens.aware_utcnow", return_value=locked_time),
        ):
            rejected = web_client.post(
                "/api/v1/auth/reauthenticate/", {"password": self.password}, format="json", **csrf_headers,
            )
        self.assert_api_error(rejected, 401, "AUTHENTICATION_REQUIRED")
        session.refresh_from_db()
        self.assertEqual(session.reauthenticated_at, self.current)
        self.assertEqual(session.last_user_activity_at, self.current)

        web_client.cookies["ovi_refresh_token"] = own_refresh
        with (
            patch("apps.accounts.services.now", return_value=locked_time),
            patch("rest_framework_simplejwt.tokens.aware_utcnow", return_value=locked_time),
        ):
            missing_csrf = web_client.post(
                "/api/v1/auth/reauthenticate/", {"password": self.password}, format="json",
            )
        self.assert_api_error(missing_csrf, 403, "PERMISSION_DENIED")

        with (
            patch("apps.accounts.services.now", return_value=locked_time),
            patch("rest_framework_simplejwt.tokens.aware_utcnow", return_value=locked_time),
        ):
            reauth = web_client.post(
                "/api/v1/auth/reauthenticate/", {"password": self.password}, format="json", **csrf_headers,
            )
        self.assertEqual(reauth.status_code, 200, reauth.content)
        session.refresh_from_db()
        self.assertEqual(session.reauthenticated_at, locked_time)
        self.assertEqual(session.last_user_activity_at, locked_time)

    def test_logout_revokes_access_immediately_and_refresh_logout_is_supported(self):
        login_response = self.login()
        data = self.data(login_response)
        self.auth(self.client, data["access_token"])
        logged_out = self.client.post("/api/v1/auth/logout/", {}, format="json")
        self.assertEqual(logged_out.status_code, 204, logged_out.content)
        self.assertEqual(logged_out["Cache-Control"], "no-store")
        session = SesionDispositivo.objects.get(pk=data["session_id"])
        self.assertEqual(session.status, "REVOKED")
        denied = self.client.get("/api/v1/auth/me/")
        self.assert_api_error(denied, 401, "AUTHENTICATION_REQUIRED")

        self.client.credentials()
        second = self.login()
        refresh = self.data(second)["refresh_token"]
        closed = self.client.post("/api/v1/auth/logout/", {"refresh_token": refresh}, format="json")
        self.assertEqual(closed.status_code, 204, closed.content)
        self.assertEqual(
            SesionDispositivo.objects.get(pk=self.data(second)["session_id"]).status,
            "REVOKED",
        )

    def test_logout_rejects_refresh_credentials_on_the_wrong_or_multiple_channels(self):
        web_client = APIClient(enforce_csrf_checks=True)
        web_csrf = self.csrf(web_client)
        web_login = self.login(client_type="WEB", client=web_client, **web_csrf)
        self.assertEqual(web_login.status_code, 200, web_login.content)
        web_token = web_client.cookies["ovi_refresh_token"].value

        mobile_login = self.login()
        self.assertEqual(mobile_login.status_code, 200, mobile_login.content)
        mobile_token = self.data(mobile_login)["refresh_token"]
        web_record = self.refresh_record(web_token)
        mobile_record = self.refresh_record(mobile_token)

        both_channels = web_client.post(
            "/api/v1/auth/logout/", {"refresh_token": mobile_token}, format="json", **web_csrf,
        )
        self.assert_api_error(both_channels, 401, "AUTHENTICATION_REQUIRED")

        body_client = APIClient()
        wrong_body_channel = body_client.post(
            "/api/v1/auth/logout/", {"refresh_token": web_token}, format="json",
        )
        self.assert_api_error(wrong_body_channel, 401, "AUTHENTICATION_REQUIRED")

        cookie_client = APIClient(enforce_csrf_checks=True)
        cookie_csrf = self.csrf(cookie_client)
        cookie_client.cookies["ovi_refresh_token"] = mobile_token
        wrong_cookie_channel = cookie_client.post(
            "/api/v1/auth/logout/", {}, format="json", **cookie_csrf,
        )
        self.assert_api_error(wrong_cookie_channel, 401, "AUTHENTICATION_REQUIRED")

        web_record.refresh_from_db()
        mobile_record.refresh_from_db()
        self.assertIsNone(web_record.consumed_at)
        self.assertIsNone(mobile_record.consumed_at)
        self.assertEqual(web_record.session.status, "ACTIVE")
        self.assertEqual(mobile_record.session.status, "ACTIVE")

    def test_bearer_logout_preserves_refresh_cookie_from_another_session(self):
        client_a = APIClient(enforce_csrf_checks=True)
        csrf_a = self.csrf(client_a)
        login_a = self.login(client_type="WEB", client=client_a, **csrf_a)
        self.assertEqual(login_a.status_code, 200, login_a.content)
        data_a = self.data(login_a)

        client_b = APIClient(enforce_csrf_checks=True)
        csrf_b = self.csrf(client_b)
        login_b = self.login(client_type="WEB", client=client_b, **csrf_b)
        self.assertEqual(login_b.status_code, 200, login_b.content)
        data_b = self.data(login_b)
        cookie_b = client_b.cookies["ovi_refresh_token"].value

        client_b.credentials(HTTP_AUTHORIZATION=f"Bearer {data_a['access_token']}")
        closed_a = client_b.post("/api/v1/auth/logout/", {}, format="json", **csrf_b)
        self.assert_api_error(closed_a, 401, "AUTHENTICATION_REQUIRED")
        self.assertEqual(SesionDispositivo.objects.get(pk=data_a["session_id"]).status, "ACTIVE")
        self.assertEqual(SesionDispositivo.objects.get(pk=data_b["session_id"]).status, "ACTIVE")
        self.assertEqual(client_b.cookies["ovi_refresh_token"].value, cookie_b)
        self.assertNotIn("ovi_refresh_token", closed_a.cookies)

    def test_logout_all_requires_recent_reauthentication(self):
        with patch("apps.accounts.services.now", return_value=self.current):
            login_response = self.login()
        data = self.data(login_response)
        self.auth(self.client, data["access_token"])
        recent = self.client.post("/api/v1/auth/logout-all/", {}, format="json")
        self.assertEqual(recent.status_code, 204, recent.content)
        self.assertEqual(SesionDispositivo.objects.filter(user=self.user, status="ACTIVE").count(), 0)
        self.client.credentials()

        with patch("apps.accounts.services.now", return_value=self.current):
            again = self.login()
        again_data = self.data(again)
        session = SesionDispositivo.objects.get(pk=again_data["session_id"])
        self.auth(self.client, again_data["access_token"])
        too_old = session.reauthenticated_at + timedelta(minutes=5, microseconds=1)
        with patch("apps.accounts.services.now", return_value=too_old):
            denied = self.client.post("/api/v1/auth/logout-all/", {}, format="json")
        self.assert_api_error(denied, 403, "PERMISSION_DENIED")
        session.refresh_from_db()
        self.assertEqual(session.status, "ACTIVE")

    def test_logout_all_preserves_cookie_from_another_account(self):
        other_user = User.objects.create_user(
            email="otra-persona@example.com",
            phone="+523312345670",
            password=self.password,
            phone_verified=True,
            email_verified=True,
        )
        client_a = APIClient(enforce_csrf_checks=True)
        csrf_a = self.csrf(client_a)
        login_a = self.login(client_type="WEB", client=client_a, **csrf_a)
        self.assertEqual(login_a.status_code, 200, login_a.content)
        data_a = self.data(login_a)

        client_b = APIClient(enforce_csrf_checks=True)
        csrf_b = self.csrf(client_b)
        login_b = client_b.post("/api/v1/auth/login/", {
            "identifier": other_user.email,
            "password": self.password,
            "client_type": "WEB",
            "device_id": str(uuid4()),
            "device_name": "Otra cuenta",
        }, format="json", **csrf_b)
        self.assertEqual(login_b.status_code, 200, login_b.content)
        data_b = self.data(login_b)
        cookie_b = login_b.cookies["ovi_refresh_token"].value

        client_a.cookies["ovi_refresh_token"] = cookie_b
        client_a.credentials(HTTP_AUTHORIZATION=f"Bearer {data_a['access_token']}")
        logout_all = client_a.post("/api/v1/auth/logout-all/", {}, format="json", **csrf_a)
        self.assertEqual(logout_all.status_code, 204, logout_all.content)
        self.assertEqual(SesionDispositivo.objects.get(pk=data_a["session_id"]).status, "REVOKED")
        self.assertEqual(SesionDispositivo.objects.get(pk=data_b["session_id"]).status, "ACTIVE")
        self.assertEqual(client_a.cookies["ovi_refresh_token"].value, cookie_b)
        self.assertNotIn("ovi_refresh_token", logout_all.cookies)

    def test_logout_all_rechecks_expired_reauthentication_after_waiting_for_row_lock(self):
        login_a = self.login()
        session_a = SesionDispositivo.objects.get(pk=self.data(login_a)["session_id"])
        self.client.credentials()
        login_b = self.login()
        session_b = SesionDispositivo.objects.get(pk=self.data(login_b)["session_id"])
        SesionDispositivo.objects.filter(pk=session_a.pk).update(reauthenticated_at=self.current)
        session_a.refresh_from_db()

        row_locked = Event()
        release_row = Event()
        clock_called = Event()
        advisory_acquired = Event()

        def hold_acting_session():
            connections.close_all()
            try:
                with transaction.atomic():
                    SesionDispositivo.objects.select_for_update().get(pk=session_a.pk)
                    row_locked.set()
                    if not release_row.wait(timeout=10):
                        raise TimeoutError("No se liberó el bloqueo de la sesión actuante.")
                    SesionDispositivo.objects.filter(pk=session_a.pk).update(
                        reauthenticated_at=self.current - timedelta(minutes=2),
                    )
            finally:
                connections.close_all()

        real_advisory_lock = services._advisory_lock

        def observe_advisory_lock(namespace, value):
            real_advisory_lock(namespace, value)
            advisory_acquired.set()

        def service_clock():
            clock_called.set()
            return self.current + timedelta(minutes=4)

        def revoke_all():
            connections.close_all()
            try:
                with (
                    patch("apps.accounts.services.now", side_effect=service_clock),
                    patch("apps.accounts.services._advisory_lock", side_effect=observe_advisory_lock),
                ):
                    try:
                        services.revoke_user_sessions(
                            user=self.user,
                            acting_session=session_a,
                            origin_fingerprint_value="a" * 64,
                        )
                    except PermissionDenied as error:
                        return error
                    return None
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            holder = executor.submit(hold_acting_session)
            self.assertTrue(row_locked.wait(timeout=10))
            revoker = executor.submit(revoke_all)
            self.assertTrue(advisory_acquired.wait(timeout=10))
            self.assertFalse(clock_called.wait(timeout=0.2))
            release_row.set()
            holder.result(timeout=15)
            result = revoker.result(timeout=15)

        self.assertIsInstance(result, PermissionDenied)
        session_a.refresh_from_db()
        session_b.refresh_from_db()
        self.assertEqual(session_a.status, "ACTIVE")
        self.assertEqual(session_b.status, "ACTIVE")

    def test_logout_all_rejects_account_deactivated_while_waiting_for_user_lock(self):
        login_a = self.login()
        session_a = SesionDispositivo.objects.get(pk=self.data(login_a)["session_id"])
        self.client.credentials()
        login_b = self.login()
        session_b = SesionDispositivo.objects.get(pk=self.data(login_b)["session_id"])
        SesionDispositivo.objects.filter(pk=session_a.pk).update(reauthenticated_at=self.current)
        session_a.refresh_from_db()

        user_locked = Event()
        release_user = Event()
        advisory_acquired = Event()
        backend_pids = {}

        def suspend_account():
            connections.close_all()
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SELECT pg_backend_pid()")
                        backend_pids["suspender"] = cursor.fetchone()[0]
                    User.objects.select_for_update().get(pk=self.user.pk)
                    user_locked.set()
                    if not release_user.wait(timeout=10):
                        raise TimeoutError("No se liberó el bloqueo de la cuenta.")
                    User.objects.filter(pk=self.user.pk).update(is_active=False)
            finally:
                connections.close_all()

        real_advisory_lock = services._advisory_lock

        def observe_advisory_lock(namespace, value):
            real_advisory_lock(namespace, value)
            with connection.cursor() as cursor:
                cursor.execute("SELECT pg_backend_pid()")
                backend_pids["revoker"] = cursor.fetchone()[0]
            advisory_acquired.set()

        def revoke_all():
            connections.close_all()
            try:
                with (
                    patch("apps.accounts.services.now", return_value=self.current),
                    patch("apps.accounts.services._advisory_lock", side_effect=observe_advisory_lock),
                ):
                    try:
                        services.revoke_user_sessions(
                            user=self.user,
                            acting_session=session_a,
                            origin_fingerprint_value="b" * 64,
                        )
                    except PermissionDenied as error:
                        return error
                    return None
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            suspender = executor.submit(suspend_account)
            self.assertTrue(user_locked.wait(timeout=10))
            revoker = executor.submit(revoke_all)
            try:
                self.assertTrue(advisory_acquired.wait(timeout=10))
                deadline = time.monotonic() + 10
                waiting_for_user_lock = False
                while time.monotonic() < deadline:
                    with connection.cursor() as cursor:
                        cursor.execute(
                            "SELECT wait_event_type, pg_blocking_pids(pid) "
                            "FROM pg_stat_activity WHERE pid = %s",
                            [backend_pids["revoker"]],
                        )
                        activity = cursor.fetchone()
                    if (
                        activity is not None
                        and activity[0] == "Lock"
                        and backend_pids["suspender"] in activity[1]
                    ):
                        waiting_for_user_lock = True
                        break
                    time.sleep(0.01)
                self.assertTrue(
                    waiting_for_user_lock,
                    "La conexión revocadora no esperó el bloqueo de la fila de usuario en PostgreSQL.",
                )
            finally:
                release_user.set()
            suspender.result(timeout=15)
            result = revoker.result(timeout=15)

        self.assertIsInstance(result, PermissionDenied)
        session_a.refresh_from_db()
        session_b.refresh_from_db()
        self.assertEqual(session_a.status, "ACTIVE")
        self.assertEqual(session_b.status, "ACTIVE")

    def test_me_get_patch_version_conflict_and_active_memberships(self):
        ranch = Ranch.objects.create(
            name="Rancho Uno", country="México", state="Jalisco", municipality="Guadalajara",
            locality="Centro", descriptive_location="Ubicación", official_owner=self.user,
        )
        Association.objects.create(name="Asociación Uno")
        link = Vinculo.objects.create(
            user=self.user, scope_type="RANCH", ranch=ranch, profile="OWNER", permissions=["animals.view"],
            status="ACTIVE", valid_from=self.current - timedelta(days=1), valid_until=None,
        )
        response = self.login()
        self.auth(self.client, self.data(response)["access_token"])
        own = self.client.get("/api/v1/auth/me/")
        self.assertEqual(own.status_code, 200, own.content)
        self.assertEqual(self.data(own)['device_id'],
                         str(SesionDispositivo.objects.get(pk=self.data(response)['session_id']).device_id))
        self.assertEqual(self.data(own)["memberships"][0]["id"], str(link.pk))
        self.assertEqual(self.data(own)["memberships"][0]["scope_name"], "Rancho Uno")

        changed = self.client.patch(
            "/api/v1/auth/me/", {"nombre": "Nombre Cambiado", "base_version": 1}, format="json",
        )
        self.assertEqual(changed.status_code, 200, changed.content)
        self.assertEqual(self.data(changed)["nombre"], "Nombre Cambiado")
        conflict = self.client.patch(
            "/api/v1/auth/me/", {"nombre": "Otro", "base_version": 1}, format="json",
        )
        self.assert_api_error(conflict, 409, "VERSION_CONFLICT")

    def test_patch_me_rejects_duplicate_json_properties(self):
        response = self.login()
        self.auth(self.client, self.data(response)["access_token"])
        body = b'{"nombre":"Nombre Uno","nombre":"Nombre Dos","base_version":1}'
        rejected = self.client.generic(
            "PATCH", "/api/v1/auth/me/", body, content_type="application/json",
        )
        self.assert_api_error(rejected, 400, "INVALID_REQUEST")

        nested = BytesIO(b'{"outer":{"duplicate":1,"duplicate":2}}')
        with self.assertRaises(ParseError):
            SafeJSONParser().parse(nested, parser_context={"encoding": "utf-8"})

    def test_safe_json_parser_defers_overflow_number_to_serializer_validation(self):
        data = SafeJSONParser().parse(
            BytesIO(b'{"number":1e400}'), parser_context={"encoding": "utf-8"},
        )
        self.assertEqual(data["number"], float("inf"))
        with self.assertRaises(ParseError):
            SafeJSONParser().parse(
                BytesIO(b'{"value":"\\ud800"}'), parser_context={"encoding": "utf-8"},
            )

    def test_session_and_evidence_adapters_are_server_derived_and_no_mfa_is_claimed(self):
        response = self.login()
        data = self.data(response)
        self.auth(self.client, data["access_token"])
        request = self.client.get("/api/v1/auth/me/").wsgi_request
        session = SesionDispositivo.objects.get(pk=data["session_id"])
        request.user = self.user
        request.auth = session
        contact_session = acting_session_for_contact_security(request)
        self.assertEqual(contact_session.user_id, self.user.public_id)
        self.assertEqual(contact_session.session_id, session.pk)
        evidence = reauthentication_for_contact_security(request)
        self.assertEqual(evidence.user_id, self.user.public_id)
        self.assertEqual(evidence.session_id, session.pk)
        self.assertIs(evidence.origin, ContactEvidenceOrigin.REAUTHENTICATION)
        self.assertFalse(evidence.independent_factor_verified)
        self.assertIs(reauthentication_freshness(request), Freshness.CURRENT)
        policy_session = acting_session_for_sensitive_policy(request)
        self.assertIs(policy_session.state, ActingSessionState.ACTIVE)
        self.assertEqual(policy_session.identity.account_id, self.user.public_id)
        self.assertEqual(policy_session.identity.session_id, session.pk)
        context = SessionAuthorizationContext(request)
        self.assertIs(context.acting_session().state, ActingSessionState.ACTIVE)
        evidence = context.evidence_for(policy_session.identity)
        self.assertEqual(evidence.identity.account_id, self.user.public_id)
        self.assertEqual(evidence.identity.session_id, session.pk)
        self.assertIs(evidence.independent_factor, Factor.PASSWORD)
        self.assertIs(evidence.freshness, Freshness.CURRENT)
        with patch(
            "apps.accounts.session_adapters.reauthentication_freshness", return_value=Freshness.UNKNOWN,
        ) as freshness:
            self.assertIsNone(context.evidence_for(policy_session.identity))
        freshness.assert_called_once_with(request)

    def test_security_events_never_store_passwords_or_tokens(self):
        response = self.login()
        token = self.data(response)["refresh_token"]
        self.assertTrue(RegistroSeguridadSesion.objects.filter(event="LOGIN_SUCCESS").exists())
        self.assertNotIn(token, str(list(RegistroSeguridadSesion.objects.values())))
        self.assertNotIn(self.password, str(list(RegistroSeguridadSesion.objects.values())))
