from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import replace
from datetime import timedelta
from queue import Queue
from threading import Event
from time import monotonic
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import authenticate, get_user
from django.db import IntegrityError, close_old_connections, connection, connections, transaction
from django.test import TestCase, TransactionTestCase, skipUnlessDBFeature
from django.utils import timezone
from rest_framework.exceptions import NotAuthenticated, NotFound, PermissionDenied, ValidationError

from apps.animals.models import Animal
from apps.auditing import services as audit_services
from apps.auditing.models import Auditoria
from apps.core.exceptions import StateConflict
from apps.ranches.models import Ranch, Vinculo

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
        self.assertEqual((audit.scope, audit.resource_type, audit.action), (
            f"ranch:{self.ranch.pk}", "Vinculo", "REVOKE",
        ))
        self.assertEqual(audit.actor_type, "USER")
        self.assertEqual(audit.effective_time, revoked.valid_until)
        self.assertGreaterEqual(audit.recorded_at, audit.effective_time)
        changes = {entry["field"]: entry for entry in audit.changes}
        self.assertEqual(set(changes), {"status", "valid_until", "access_revision"})
        self.assertEqual((changes["status"]["before"], changes["status"]["after"]), ("ACTIVE", "REVOKED"))
        self.assertEqual((changes["access_revision"]["before"], changes["access_revision"]["after"]), (1, 2))
        self.assertEqual(changes["valid_until"], {
            "field": "valid_until", "before": None, "after": audit_services.valor_auditable(revoked.valid_until),
        })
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
        future_expiry = timezone.now() + timedelta(days=1)
        Vinculo.objects.filter(pk=self.target.pk).update(
            valid_until=future_expiry, revocation_reason="Motivo previo de prueba",
            access_revision=3, version=5, updated_by=self.coowner,
        )
        insert_event = audit_services._insertar

        def insert_with_missing_resource(event, using):
            event.resource_id = None
            return insert_event(event, using)

        with patch.object(audit_services, "_insertar", side_effect=insert_with_missing_resource) as insert:
            with self.assertRaises(IntegrityError) as error:
                _revoke(self.ranch, self.target, self.auth)
        insert.assert_called_once()
        self.assertEqual(error.exception.__cause__.sqlstate, "23502")  # not_null_violation
        self.target.refresh_from_db()
        self.assertEqual(
            (self.target.status, self.target.valid_until, self.target.revocation_reason,
             self.target.access_revision, self.target.version, self.target.updated_by_id),
            ("ACTIVE", future_expiry, "Motivo previo de prueba", 3, 5, self.coowner.pk),
        )
        self.assertFalse(Auditoria.objects.filter(resource_id=self.target.pk).exists())


@skipUnlessDBFeature("has_select_for_update")
class ConcurrentOwnershipTests(TransactionTestCase):
    def setUp(self):
        self.official = User.objects.create_user(username="official")
        self.coowner = User.objects.create_user(username="coowner")
        self.member = User.objects.create_user(username="worker")
        self.ranch = _make_ranch(self.official, "Rancho concurrente")
        self.official_link = _link(self.official, self.ranch, "OWNER")
        self.coowner_link = _link(self.coowner, self.ranch, "OWNER")
        self.target = _link(self.member, self.ranch, "WORKER")

    @contextmanager
    def blocked_revocation(self, actor):
        if connection.vendor != "postgresql":
            self.skipTest("pg_blocking_pids requires PostgreSQL")
        worker_pid = Queue(maxsize=1)
        poll_interval = Event()

        def attempt():
            close_old_connections()
            try:
                with connection.cursor() as cursor:
                    cursor.execute("SET lock_timeout = '15s'")
                    cursor.execute("SELECT pg_backend_pid()")
                    worker_pid.put(cursor.fetchone()[0])
                return _revoke(self.ranch, self.target, _Authorization(actor, self.ranch))
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=1) as pool:
            with transaction.atomic():
                Ranch.objects.select_for_update().get(pk=self.ranch.pk)
                with connection.cursor() as cursor:
                    cursor.execute("SELECT pg_backend_pid()")
                    holder_pid = cursor.fetchone()[0]
                    pending = pool.submit(attempt)
                    pid = worker_pid.get(timeout=10)
                    deadline = monotonic() + 10
                    while True:
                        cursor.execute("SELECT pg_blocking_pids(%s)", [pid])
                        if holder_pid in cursor.fetchone()[0]:
                            break
                        if pending.done():
                            pending.result()
                            self.fail("Revocation completed before the ranch lock was released")
                        if monotonic() >= deadline:
                            self.fail("PostgreSQL did not report the worker waiting on the ranch lock")
                        poll_interval.wait(0.02)
                self.assertFalse(pending.done())
                yield pending

    def test_revocation_waits_for_ranch_lock(self):
        with self.blocked_revocation(self.official) as pending:
            self.target.refresh_from_db()
            self.assertEqual(self.target.status, "ACTIVE")
        self.assertEqual(pending.result(timeout=10).status, "REVOKED")
        self.assertEqual(Auditoria.objects.filter(resource_id=self.target.pk).count(), 1)

    def test_waiting_revocation_rechecks_actor_membership_after_ranch_lock(self):
        with self.blocked_revocation(self.coowner) as pending:
            removed = _revoke(self.ranch, self.coowner_link, _Authorization(self.official, self.ranch))
            self.assertEqual(removed.status, "REVOKED")
        with self.assertRaises(NotFound):
            pending.result(timeout=10)
        self.target.refresh_from_db()
        self.assertEqual((self.target.status, self.target.access_revision, self.target.version), ("ACTIVE", 1, 1))
        self.assertFalse(Auditoria.objects.filter(resource_id=self.target.pk).exists())
        self.assertEqual(Auditoria.objects.filter(resource_id=self.coowner_link.pk).count(), 1)

    def test_concurrent_revocations_of_same_link_write_once(self):
        with self.blocked_revocation(self.official) as pending:
            revoked = _revoke(self.ranch, self.target, _Authorization(self.official, self.ranch))
            self.assertEqual(revoked.status, "REVOKED")
        with self.assertRaises(StateConflict):
            pending.result(timeout=10)
        self.target.refresh_from_db()
        self.official_link.refresh_from_db()
        self.assertEqual((self.target.status, self.target.access_revision, self.target.version), ("REVOKED", 2, 2))
        self.assertEqual(self.official_link.status, "ACTIVE")
        self.assertEqual(Auditoria.objects.filter(resource_id=self.target.pk).count(), 1)
