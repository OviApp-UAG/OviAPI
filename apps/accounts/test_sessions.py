import time
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

import jwt
from django.conf import settings
from django.db import connection, connections
from django.middleware.csrf import _mask_cipher_secret, _get_new_csrf_string
from django.test import TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from core.models import Association, Ranch, Vinculo
from core.tests import APIAssertions
from .contact_security import EvidenceOrigin as ContactEvidenceOrigin
from .models import RegistroSeguridadSesion, SesionDispositivo, TokenRenovacion, User
from .sensitive_action_policy import ActingSessionState, Factor, Freshness
from .serializers import instant
from .session_adapters import (
    SessionAuthorizationContext,
    acting_session_for_contact_security,
    acting_session_for_sensitive_policy,
    reauthentication_for_contact_security,
    reauthentication_freshness,
)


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

    def login(self, *, client_type="MOBILE", identifier="persona@example.com", client=None, **headers):
        client = client or self.client
        response = client.post("/api/v1/auth/login/", {
            "identifier": identifier,
            "password": self.password,
            "client_type": client_type,
            "device_id": str(uuid4()),
            "device_name": "Prueba",
        }, format="json", **headers)
        return response

    @staticmethod
    def data(response):
        return response.json().get("data", {})

    @staticmethod
    def auth(client, access):
        client.credentials(HTTP_AUTHORIZATION=f"Bearer {access}")

    @staticmethod
    def csrf(client):
        secret = _get_new_csrf_string()
        client.cookies[settings.CSRF_COOKIE_NAME] = secret
        return {"HTTP_X_CSRFTOKEN": _mask_cipher_secret(secret)}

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
        response = self.login(identifier="persona@example.com")
        self.assert_api_error(response, 401, "AUTHENTICATION_REQUIRED")
        self.assertEqual(response["WWW-Authenticate"], "Bearer")
        self.assertEqual(
            RegistroSeguridadSesion.objects.filter(event="LOGIN_FAILURE").count(), 1,
        )

    def test_login_mobile_issues_access_and_refresh_with_fixed_expiries(self):
        with patch("accounts.services.now", return_value=self.current):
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

    def test_refresh_rotates_without_extending_absolute_expiry_and_reuse_revokes(self):
        with patch("accounts.services.now", return_value=self.current):
            login_response = self.login()
        original = self.data(login_response)["refresh_token"]
        session_id = self.data(login_response)["session_id"]
        absolute = SesionDispositivo.objects.get(pk=session_id).absolute_expires_at
        later = self.current + timedelta(days=1)
        with patch("accounts.services.now", return_value=later):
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

        with patch("accounts.services.now", return_value=later + timedelta(seconds=1)):
            reused = self.client.post("/api/v1/auth/refresh/", {"refresh_token": original}, format="json")
        self.assert_api_error(reused, 401, "AUTHENTICATION_REQUIRED")
        self.assertEqual(reused["WWW-Authenticate"], "Bearer")
        session.refresh_from_db()
        self.assertEqual(session.status, "REVOKED")
        self.assertEqual(session.revocation_reason, "REFRESH_REUSE_DETECTED")
        self.assertTrue(TokenRenovacion.objects.filter(session=session, revoked_at__isnull=False).exists())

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

        csrf_client.cookies["ovi_refresh_token"] = cookie.value
        csrf_client.post(
            "/api/v1/auth/refresh/", {}, format="json", **headers,
        )
        self.assertEqual(csrf_client.cookies["ovi_refresh_token"].value != "", True)

    def test_web_idle_blocks_business_and_refresh_without_resetting_activity_then_reauth_unlocks(self):
        # A WEB session and cookie path are created with valid CSRF, for direct inactivity checks.
        web_client = APIClient(enforce_csrf_checks=True)
        csrf_headers = self.csrf(web_client)
        with patch("accounts.services.now", return_value=self.current):
            web_login = self.login(client_type="WEB", client=web_client, **csrf_headers)
        self.assertEqual(web_login.status_code, 200, web_login.content)
        data = self.data(web_login)
        session = SesionDispositivo.objects.get(pk=data["session_id"])
        self.auth(web_client, data["access_token"])
        locked_time = self.current + timedelta(minutes=30)

        with patch("accounts.services.now", return_value=locked_time):
            blocked = web_client.get("/api/v1/auth/me/")
        self.assert_api_error(blocked, 401, "AUTHENTICATION_REQUIRED")
        before = session.last_user_activity_at
        web_client.credentials()
        with patch("accounts.services.now", return_value=locked_time):
            refresh = web_client.post(
                "/api/v1/auth/refresh/", {}, format="json", **csrf_headers,
            )
        self.assert_api_error(refresh, 401, "AUTHENTICATION_REQUIRED")
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, before)

        self.auth(web_client, data["access_token"])
        with patch("accounts.services.now", return_value=locked_time):
            wrong_password = web_client.post(
                "/api/v1/auth/reauthenticate/", {"password": "incorrecta"}, format="json", **csrf_headers,
            )
        self.assert_api_error(wrong_password, 401, "AUTHENTICATION_REQUIRED")
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, before)
        self.assertEqual(session.status, "ACTIVE")

        with patch("accounts.services.now", return_value=locked_time):
            reauth = web_client.post(
                "/api/v1/auth/reauthenticate/", {"password": self.password}, format="json", **csrf_headers,
            )
        self.assertEqual(reauth.status_code, 200, reauth.content)
        session.refresh_from_db()
        self.assertEqual(session.last_user_activity_at, locked_time)
        self.assertEqual(session.absolute_expires_at, self.current + timedelta(days=30))
        self.assertEqual(self.data(reauth)["valid_until"], instant(locked_time + timedelta(minutes=5)))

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

    def test_logout_all_requires_recent_reauthentication(self):
        with patch("accounts.services.now", return_value=self.current):
            login_response = self.login()
        data = self.data(login_response)
        self.auth(self.client, data["access_token"])
        recent = self.client.post("/api/v1/auth/logout-all/", {}, format="json")
        self.assertEqual(recent.status_code, 204, recent.content)
        self.assertEqual(SesionDispositivo.objects.filter(user=self.user, status="ACTIVE").count(), 0)
        self.client.credentials()

        with patch("accounts.services.now", return_value=self.current):
            again = self.login()
        again_data = self.data(again)
        session = SesionDispositivo.objects.get(pk=again_data["session_id"])
        self.auth(self.client, again_data["access_token"])
        too_old = session.reauthenticated_at + timedelta(minutes=5, microseconds=1)
        with patch("accounts.services.now", return_value=too_old):
            denied = self.client.post("/api/v1/auth/logout-all/", {}, format="json")
        self.assert_api_error(denied, 403, "PERMISSION_DENIED")
        session.refresh_from_db()
        self.assertEqual(session.status, "ACTIVE")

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
        self.assertIs(evidence.origin, ContactEvidenceOrigin.REAUTHENTICATION)
        self.assertFalse(evidence.independent_factor_verified)
        self.assertIs(reauthentication_freshness(request), Freshness.CURRENT)
        policy_session = acting_session_for_sensitive_policy(request)
        self.assertIs(policy_session.state, ActingSessionState.ACTIVE)
        context = SessionAuthorizationContext(request)
        self.assertIs(context.acting_session().state, ActingSessionState.ACTIVE)
        evidence = context.evidence_for(policy_session.identity)
        self.assertIs(evidence.independent_factor, Factor.PASSWORD)
        self.assertIs(evidence.freshness, Freshness.CURRENT)

    def test_security_events_never_store_passwords_or_tokens(self):
        response = self.login()
        token = self.data(response)["refresh_token"]
        self.assertTrue(RegistroSeguridadSesion.objects.filter(event="LOGIN_SUCCESS").exists())
        self.assertNotIn(token, str(list(RegistroSeguridadSesion.objects.values())))
        self.assertNotIn(self.password, str(list(RegistroSeguridadSesion.objects.values())))
