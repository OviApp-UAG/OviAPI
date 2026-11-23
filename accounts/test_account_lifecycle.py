from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import authenticate, get_user
from django.db import close_old_connections, connections
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.exceptions import NotAuthenticated, NotFound, PermissionDenied, ValidationError

from core.exceptions import StateConflict
from core.models import Animal, Auditoria, Ranch, Vinculo

from .account_lifecycle import revoke_ranch_link
from .models import User
from .sensitive_action_policy import (
    ActingIdentity,
    ActingSession,
    ActingSessionState,
    EvidenceOrigin,
    Factor,
    Freshness,
    OperationGrant,
    ReinforcedEvidence,
)


class _Authorization:
    def __init__(self, user, ranch):
        self._user_pk = user.pk
        self._identity = ActingIdentity(uuid4(), uuid4())
        self.allowed_ranch = ranch.id
        self.session = ActingSession(self._identity, ActingSessionState.ACTIVE)
        self.evidence = ReinforcedEvidence(
            self._identity, Factor.AUTHENTICATOR_TOTP, EvidenceOrigin.REAUTHENTICATION, Freshness.CURRENT,
        )

    def acting_session(self):
        return self.session

    def user_pk_for(self, identity):
        return self._user_pk if identity == self._identity else None

    def can_manage_members(self, identity, ranch_id):
        return identity == self._identity and ranch_id == self.allowed_ranch

    def grant_for(self, identity, operation):
        if self.can_manage_members(identity, operation.scope.id):
            return OperationGrant(identity, operation)
        return None

    def evidence_for(self, identity):
        return self.evidence if identity == self._identity else None


def _make_ranch(owner, name):
    return Ranch.objects.create(
        name=name, country="México", state="Jalisco", municipality="QA",
        locality="QA", descriptive_location="Datos sintéticos", official_owner=owner,
    )


def _link(user, ranch, profile):
    return Vinculo.objects.create(
        user=user, ranch=ranch, scope_type="RANCH", profile=profile,
        valid_from=timezone.now() - timedelta(hours=1),
    )


def _revoke(ranch, target, authorization, reason="Retiro documentado de prueba"):
    return revoke_ranch_link(
        ranch_id=ranch.id, link_id=target.id, reason=reason, authorization=authorization,
    )


class AccountStatusTests(TestCase):
    def test_suspended_or_closed_account_cannot_log_in_or_use_an_existing_session(self):
        for status in ("SUSPENDED", "CLOSED"):
            with self.subTest(status=status):
                user = User.objects.create_user(username=status, password="fixture-local-only")
                self.assertTrue(self.client.login(username=status, password="fixture-local-only"))
                request = self.client.get("/admin/").wsgi_request
                self.assertEqual(get_user(request), user)
                User.objects.filter(pk=user.pk).update(status=status)
                request = self.client.get("/admin/").wsgi_request
                self.assertFalse(get_user(request).is_authenticated)
                self.assertIsNone(authenticate(username=status, password="fixture-local-only"))
                self.client.logout()

    def test_django_deactivation_also_denies_access(self):
        user = User.objects.create_user(username="inactive", password="fixture-local-only", is_active=False)
        self.assertFalse(user.allows_protected_access)
        self.assertIsNone(authenticate(username=user.username, password="fixture-local-only"))


class RanchRevocationTests(TestCase):
    def setUp(self):
        self.owner = User.objects.create_user(username="official")
        self.member = User.objects.create_user(username="worker")
        self.coowner = User.objects.create_user(username="coowner")
        self.ranch = _make_ranch(self.owner, "Rancho A")
        self.other = _make_ranch(self.owner, "Rancho B")
        self.owner_link = _link(self.owner, self.ranch, "OWNER")
        self.coowner_link = _link(self.coowner, self.ranch, "OWNER")
        self.target = _link(self.member, self.ranch, "WORKER")
        self.other_link = _link(self.member, self.other, "WORKER")
        self.auth = _Authorization(self.owner, self.ranch)

    def test_only_target_link_is_revoked_and_audited_with_cutoff(self):
        authored_animal = Animal.objects.create(
            sex="FEMALE", breed_code="QA", color_code="BLANCO",
            registered_at=timezone.now(), created_by=self.member,
        )
        other_animal = Animal.objects.create(
            sex="FEMALE", breed_code="QA", color_code="NEGRO",
            registered_at=timezone.now(), created_by=self.coowner,
        )
        revoked = _revoke(self.ranch, self.target, self.auth, reason="  Retiro documentado  ")
        self.member.refresh_from_db()
        self.other_link.refresh_from_db()
        self.ranch.refresh_from_db()
        authored_animal.refresh_from_db()
        other_animal.refresh_from_db()
        self.assertTrue(self.member.allows_protected_access)
        self.assertEqual(self.other_link.status, "ACTIVE")
        self.assertEqual(self.ranch.official_owner_id, self.owner.pk)
        self.assertEqual(authored_animal.created_by_id, self.member.pk)
        self.assertEqual(other_animal.created_by_id, self.coowner.pk)
        self.assertEqual((revoked.status, revoked.access_revision, revoked.version), ("REVOKED", 2, 2))
        audit = Auditoria.objects.get(resource_id=revoked.id)
        self.assertEqual(audit.recorded_at, revoked.valid_until)
        self.assertEqual((audit.actor_id, audit.before_version, audit.after_version), (self.owner.pk, 1, 2))
        self.assertEqual(audit.reason, "Retiro documentado")
        with self.assertRaises(StateConflict):
            _revoke(self.ranch, self.target, self.auth)
        self.assertEqual(Auditoria.objects.count(), 1)

    def test_requires_current_session_account_and_permission(self):
        self.auth.session = replace(self.auth.session, state=ActingSessionState.REVOKED)
        with self.assertRaises(NotAuthenticated):
            _revoke(self.ranch, self.target, self.auth)
        self.auth.session = replace(self.auth.session, state=ActingSessionState.ACTIVE)
        self.auth.allowed_ranch = None
        with self.assertRaises(PermissionDenied):
            _revoke(self.ranch, self.target, self.auth)
        with self.assertRaises(PermissionDenied):
            _revoke(self.ranch, self.coowner_link, _Authorization(self.member, self.ranch))
        self.owner.status = "SUSPENDED"
        self.owner.save(update_fields=["status"])
        with self.assertRaises(NotAuthenticated):
            _revoke(self.ranch, self.target, _Authorization(self.owner, self.ranch))

    def test_cross_ranch_links_and_missing_membership_are_hidden(self):
        for ranch, link in [(self.ranch, self.other_link), (self.other, self.other_link)]:
            with self.assertRaises(NotFound):
                _revoke(ranch, link, self.auth)
        with self.assertRaises(ValidationError):
            _revoke(self.ranch, self.target, self.auth, reason="breve")
        self.assertFalse(Auditoria.objects.exists())

    def test_only_official_can_remove_coowner_with_current_session_bound_mfa(self):
        coowner_auth = _Authorization(self.coowner, self.ranch)
        for target in (self.owner_link, self.coowner_link):
            with self.assertRaises(PermissionDenied):
                _revoke(self.ranch, target, coowner_auth)
        original = self.auth.evidence
        for evidence in (
            None, replace(original, freshness=Freshness.EXPIRED),
            replace(original, independent_factor=Factor.SMS),
            replace(original, origin=EvidenceOrigin.REFRESH),
            replace(original, identity=replace(original.identity, session_id=uuid4())),
        ):
            with self.subTest(evidence=evidence):
                self.auth.evidence = evidence
                with self.assertRaises(PermissionDenied):
                    _revoke(self.ranch, self.coowner_link, self.auth)
        self.auth.evidence = original
        _revoke(self.ranch, self.coowner_link, self.auth)
        with self.assertRaises(NotFound):
            _revoke(self.ranch, self.target, coowner_auth)
        with self.assertRaises(StateConflict):
            _revoke(self.ranch, self.owner_link, self.auth)
        self.owner_link.refresh_from_db()
        self.ranch.refresh_from_db()
        self.assertEqual(self.owner_link.status, "ACTIVE")
        self.assertEqual(self.ranch.official_owner_id, self.owner.pk)

    def test_audit_failure_rolls_back_revocation(self):
        with patch("accounts.account_lifecycle.Auditoria.objects.create", side_effect=RuntimeError):
            with self.assertRaises(RuntimeError):
                _revoke(self.ranch, self.target, self.auth)
        self.target.refresh_from_db()
        self.assertEqual((self.target.status, self.target.access_revision), ("ACTIVE", 1))


class ConcurrentOwnershipTests(TransactionTestCase):
    @skipUnlessDBFeature("has_select_for_update")
    def test_concurrent_requests_cannot_remove_the_last_valid_owner(self):
        owner = User.objects.create_user(username="official")
        second = User.objects.create_user(username="coowner")
        ranch = _make_ranch(owner, "Rancho concurrente")
        official_link = _link(owner, ranch, "OWNER")
        coowner_link = _link(second, ranch, "OWNER")
        barrier = Barrier(2, timeout=10)

        def attempt(target):
            close_old_connections()
            try:
                barrier.wait()
                _revoke(ranch, target, _Authorization(owner, ranch))
                return "revoked"
            except StateConflict:
                return "conflict"
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(attempt, (official_link, coowner_link)), ["revoked", "conflict"])
        self.assertEqual(list(ranch.vinculos.filter(status="ACTIVE").values_list("user_id", flat=True)), [owner.pk])
        ranch.refresh_from_db()
        self.assertEqual(ranch.official_owner_id, owner.pk)
        self.assertEqual(Auditoria.objects.count(), 1)
