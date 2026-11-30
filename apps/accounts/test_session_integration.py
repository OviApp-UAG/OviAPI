from datetime import timedelta
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.response import Response
from rest_framework.test import APIRequestFactory
from rest_framework.views import APIView

from apps.accounts.access_policy import (
    OfflineCaptureContext,
    PermissionCode,
    ScopedActionPermission,
    evaluate_access,
)
from apps.accounts.authentication import OviJWTAuthentication
from apps.accounts.models import SesionDispositivo
from apps.accounts.services import SESSION_TTL, _issue_session_tokens
from apps.accounts.session_adapters import SessionAuthorizationContext
from apps.accounts.sensitive_action_policy import (
    ActingIdentity,
    Factor,
    PolicyDecision,
    Scope,
    ScopeKind,
    SensitiveAction,
    SensitiveOperation,
    evaluate_sensitive_operation,
)
from apps.core.models import Ranch, Vinculo


class ScopedProbeView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (ScopedActionPermission,)
    required_permission = PermissionCode.RANCH_READ

    def get_scope(self, request):
        return Scope(ScopeKind.RANCH, UUID(str(self.kwargs["ranch_id"])))

    def get(self, request, ranch_id):
        return Response({"session_id": str(request.acting_session.identity.session_id)})


class ManageWorkersProbeView(ScopedProbeView):
    required_permission = PermissionCode.VINCULO_MANAGE_WORKERS


class IsolationProbeView(ScopedProbeView):
    required_permission = PermissionCode.ISOLATION_CAPTURE


class ClinicalValidationProbeView(ScopedProbeView):
    required_permission = PermissionCode.HEALTH_VALIDATE_CLINICAL


class SessionIntegrationTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.now = timezone.now()
        self.owner = User.objects.create_user(
            username="api028-owner", password="password-for-test",
            phone="+523312345670", phone_verified=True,
        )
        self.worker = User.objects.create_user(
            username="api028-worker", password="password-for-test",
            phone="+523312345671", phone_verified=True,
        )
        self.ranch_a = self.create_ranch("Rancho A", self.owner)
        self.ranch_b = self.create_ranch("Rancho B", self.owner)
        self.worker_link = self.create_link(
            self.worker,
            self.ranch_a,
            "WORKER",
            [PermissionCode.RANCH_READ, PermissionCode.ISOLATION_CAPTURE],
        )
        self.worker_session, self.worker_access = self.create_session(self.worker)
        self.factory = APIRequestFactory()

    def create_ranch(self, name, owner):
        return Ranch.objects.create(
            name=name,
            country="México",
            state="Jalisco",
            municipality="Municipio QA",
            locality=name,
            descriptive_location="Instalación ficticia",
            official_owner=owner,
            created_by=owner,
            created_by_type="USER",
            updated_by=owner,
        )

    def create_link(self, user, ranch, profile, permissions, *, principal=False):
        return Vinculo.objects.create(
            user=user,
            scope_type="RANCH",
            ranch=ranch,
            profile=profile,
            permissions=[permission.value for permission in permissions],
            profile_version="1.0",
            status="ACTIVE",
            valid_from=self.now - timedelta(days=1),
            access_revision=1,
            principal=principal,
        )

    def create_session(self, user):
        session = SesionDispositivo.objects.create(
            user=user,
            device_id=uuid4(),
            client_type="MOBILE",
            started_at=self.now,
            absolute_expires_at=self.now + SESSION_TTL,
            last_user_activity_at=self.now,
        )
        access, _, _ = _issue_session_tokens(session, self.now)
        return session, access

    def request(self, view, ranch, access=None):
        request = self.factory.get(
            f"/api/v1/ranches/{ranch.pk}/integration-probe/",
            HTTP_AUTHORIZATION=f"Bearer {access or self.worker_access}",
        )
        response = view.as_view()(request, ranch_id=str(ranch.pk))
        response.render()
        return response

    def test_bearer_to_acting_session_to_scoped_permission_and_a03_isolation(self):
        allowed = self.request(ScopedProbeView, self.ranch_a)
        self.assertEqual(allowed.status_code, 200, allowed.data)
        self.assertEqual(allowed.data["session_id"], str(self.worker_session.pk))

        # A worker cannot use the API to grant management privileges to themselves.
        elevation = self.request(ManageWorkersProbeView, self.ranch_a)
        self.assertEqual(elevation.status_code, 403)

        # A known identifier for another ranch does not reveal whether it exists.
        foreign = self.request(ScopedProbeView, self.ranch_b)
        self.assertEqual(foreign.status_code, 404)

    def test_a18_operational_isolation_is_not_professional_validation(self):
        isolation = self.request(IsolationProbeView, self.ranch_a)
        self.assertEqual(isolation.status_code, 200, isolation.data)
        self.assertEqual(isolation.data["session_id"], str(self.worker_session.pk))

        validation = self.request(ClinicalValidationProbeView, self.ranch_a)
        self.assertEqual(validation.status_code, 403)

    def test_a23_offline_revocation_crossing_uncertainty_requires_review_then_denies(self):
        raw_request = self.factory.get(
            f"/api/v1/ranches/{self.ranch_a.pk}/offline-probe/",
            HTTP_AUTHORIZATION=f"Bearer {self.worker_access}",
        )
        user, session = OviJWTAuthentication().authenticate(raw_request)
        self.assertEqual(user.pk, self.worker.pk)
        self.assertEqual(raw_request.acting_session.identity.account_id, self.worker.public_id)
        self.assertEqual(raw_request.acting_session.identity.session_id, session.pk)

        cutoff = self.now - timedelta(minutes=2)
        self.worker_link.status = "REVOKED"
        self.worker_link.valid_until = cutoff
        self.worker_link.save(update_fields=["status", "valid_until"])
        scope = Scope(ScopeKind.RANCH, self.ranch_a.pk)

        uncertain = OfflineCaptureContext(
            captured_at=cutoff + timedelta(seconds=20),
            estimated_server_time=cutoff + timedelta(seconds=20),
            clock_uncertainty=timedelta(minutes=1),
            access_revision=self.worker_link.access_revision,
        )
        review = evaluate_access(
            user,
            scope,
            PermissionCode.RANCH_READ,
            session=raw_request.acting_session,
            offline_capture=uncertain,
            now=self.now,
        )
        self.assertTrue(review.allowed)
        self.assertTrue(review.requires_review)
        self.assertEqual(review.reason, "offline_requires_review")

        definitely_after = OfflineCaptureContext(
            captured_at=cutoff + timedelta(minutes=3),
            estimated_server_time=cutoff + timedelta(minutes=3),
            clock_uncertainty=timedelta(seconds=5),
            access_revision=self.worker_link.access_revision,
        )
        denied = evaluate_access(
            user,
            scope,
            PermissionCode.RANCH_READ,
            session=raw_request.acting_session,
            offline_capture=definitely_after,
            now=self.now,
        )
        self.assertFalse(denied.allowed)
        self.assertEqual(denied.reason, "offline_revocation_elapsed")

    def test_api008_context_reads_real_api009_grant_but_password_is_not_totp(self):
        self.create_link(
            self.owner,
            self.ranch_a,
            "OWNER",
            [PermissionCode.FINANCE_AUTHORIZE],
            principal=True,
        )
        owner_session, owner_access = self.create_session(self.owner)
        raw_request = self.factory.get(
            f"/api/v1/ranches/{self.ranch_a.pk}/sensitive-probe/",
            HTTP_AUTHORIZATION=f"Bearer {owner_access}",
        )
        authenticated_user, authenticated_session = OviJWTAuthentication().authenticate(raw_request)
        raw_request.user = authenticated_user
        raw_request.auth = authenticated_session
        authenticated_session.reauthenticated_at = self.now
        authenticated_session.save(update_fields=["reauthenticated_at"])

        identity = ActingIdentity(self.owner.public_id, owner_session.pk)
        operation = SensitiveOperation(
            SensitiveAction.AUTHORIZE_SENSITIVE_FINANCIAL,
            Scope(ScopeKind.RANCH, self.ranch_a.pk),
            uuid4(),
        )
        context = SessionAuthorizationContext(raw_request)
        self.assertEqual(context.acting_session().identity, identity)

        grant = context.grant_for(identity, operation)
        self.assertIsNotNone(grant)
        self.assertEqual(grant.identity, identity)
        self.assertEqual(grant.operation, operation)

        evidence = context.evidence_for(identity)
        self.assertIsNotNone(evidence)
        self.assertIs(evidence.independent_factor, Factor.PASSWORD)
        self.assertIs(
            evaluate_sensitive_operation(operation, context=context),
            PolicyDecision.DENIED,
        )

    def test_session_authorization_context_denies_foreign_identity_and_missing_grant(self):
        raw_request = self.factory.get(
            f"/api/v1/ranches/{self.ranch_a.pk}/sensitive-probe/",
            HTTP_AUTHORIZATION=f"Bearer {self.worker_access}",
        )
        user, session = OviJWTAuthentication().authenticate(raw_request)
        raw_request.user = user
        raw_request.auth = session
        context = SessionAuthorizationContext(raw_request)
        operation = SensitiveOperation(
            SensitiveAction.AUTHORIZE_SENSITIVE_FINANCIAL,
            Scope(ScopeKind.RANCH, self.ranch_a.pk),
            uuid4(),
        )

        self.assertIsNone(context.grant_for(ActingIdentity(uuid4(), session.pk), operation))
        self.assertIsNone(context.grant_for(context.acting_session().identity, operation))
