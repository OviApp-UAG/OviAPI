from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db.models.query import QuerySet
from django.test import TestCase
from django.utils import timezone

from apps.core.models import Association, Afiliacion, Auditoria, Ranch, Vinculo
from .sensitive_action_policy import (
    ActingIdentity,
    ActingSession,
    ActingSessionState,
    EvidenceOrigin,
    Factor,
    Freshness,
    PolicyDecision,
    ReinforcedEvidence,
    Scope,
    ScopeKind,
    SensitiveAction,
    SensitiveOperation,
    evaluate_sensitive_operation,
)
from .access_policy import (
    OfflineCaptureContext,
    PermissionCode,
    ProfileCode,
    ProfileVersion,
    PROFILE_CATALOG,
    build_operation_grant,
    evaluate_access,
    filter_authorized_ranch_ids,
    grant_vinculo_permissions,
    revoke_vinculo,
    ScopedActionPermission,
)


class AccreditedReader:
    def __init__(self, verified=True):
        self.verified = verified

    def is_verified(self, actor, scope):
        return self.verified


class ReinforcedContext:
    def __init__(self, identity, grant, evidence):
        self.identity = identity
        self.grant = grant
        self.evidence = evidence

    def acting_session(self):
        return ActingSession(self.identity, ActingSessionState.ACTIVE)

    def grant_for(self, identity, operation):
        return self.grant

    def evidence_for(self, identity):
        return self.evidence


class AccessPolicyIntegrationTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user(username="owner", password="x", status="ACTIVE")
        self.coowner = User.objects.create_user(username="coowner", password="x", status="ACTIVE")
        self.worker = User.objects.create_user(username="worker", password="x", status="ACTIVE")
        self.other_worker = User.objects.create_user(username="other-worker", password="x", status="ACTIVE")
        self.vet = User.objects.create_user(username="vet", password="x", status="ACTIVE")
        self.evaluator = User.objects.create_user(username="evaluator", password="x", status="ACTIVE")
        self.admin = User.objects.create_user(username="admin", password="x", status="ACTIVE")

        self.ranch_a = Ranch.objects.create(
            name="Rancho A", country="MX", state="Jalisco", municipality="Tlaquepaque",
            locality="Centro", descriptive_location="A", official_owner=self.owner,
        )
        self.ranch_b = Ranch.objects.create(
            name="Rancho B", country="MX", state="Jalisco", municipality="Tlaquepaque",
            locality="Centro", descriptive_location="B", official_owner=self.owner,
        )
        self.association = Association.objects.create(name="Asociación Uno", status="ACTIVE")
        self.now = timezone.now()

    def grant_at_test_time(self, *args, **kwargs):
        with patch("apps.accounts.access_policy.timezone.now", return_value=self.now):
            return grant_vinculo_permissions(*args, **kwargs)

    def ranch_link(self, user, ranch, profile="WORKER", permissions=None, **kwargs):
        return Vinculo.objects.create(
            user=user,
            scope_type="RANCH",
            ranch=ranch,
            profile=profile,
            permissions=[p.value if isinstance(p, PermissionCode) else p for p in (permissions or [])],
            profile_version=kwargs.pop("profile_version", "1.0"),
            status=kwargs.pop("status", "ACTIVE"),
            valid_from=kwargs.pop("valid_from", self.now - timedelta(days=1)),
            valid_until=kwargs.pop("valid_until", None),
            access_revision=kwargs.pop("access_revision", 1),
            principal=kwargs.pop("principal", False),
        )

    def association_link(self, user, profile="ASSOCIATION_VET", permissions=None, association=None, **kwargs):
        return Vinculo.objects.create(
            user=user,
            scope_type="ASSOCIATION",
            association=association or self.association,
            profile=profile,
            permissions=[p.value if isinstance(p, PermissionCode) else p for p in (permissions or [])],
            profile_version=kwargs.pop("profile_version", "1.0"),
            status=kwargs.pop("status", "ACTIVE"),
            valid_from=kwargs.pop("valid_from", self.now - timedelta(days=1)),
            valid_until=kwargs.pop("valid_until", None),
            principal=kwargs.pop("principal", False),
        )

    def affiliation(
        self,
        ranch=None,
        status="ACTIVE",
        shared_sections=None,
        active_from=None,
        ended_at=None,
        association=None,
    ):
        return Afiliacion.objects.create(
            ranch=ranch or self.ranch_a,
            association=association or self.association,
            status=status,
            shared_sections=shared_sections or [],
            terms_version="1",
            requested_by=self.admin,
            requested_at=self.now - timedelta(days=2),
            active_from=active_from or self.now - timedelta(days=1),
            ended_at=ended_at,
        )

    def test_ranch_isolation_a03_and_filter(self):
        self.ranch_link(self.worker, self.ranch_a, permissions=[PermissionCode.RANCH_READ, PermissionCode.ANIMAL_READ])
        scope_b = Scope(ScopeKind.RANCH, self.ranch_b.id)
        decision = evaluate_access(self.worker, scope_b, PermissionCode.RANCH_READ, now=self.now)
        self.assertEqual(decision.http_status, 404)
        self.assertEqual(decision.error_code, "NOT_FOUND")
        ids = filter_authorized_ranch_ids(self.worker, PermissionCode.RANCH_READ, now=self.now)
        self.assertEqual(ids, {self.ranch_a.id})

    def test_anti_elevation_and_worker_delegation(self):
        worker_link = self.ranch_link(self.worker, self.ranch_a, permissions=[PermissionCode.VINCULO_READ])
        with self.assertRaises(PermissionError):
            grant_vinculo_permissions(self.worker, worker_link, [PermissionCode.ANIMAL_CAPTURE])
        with self.assertRaises(PermissionError):
            revoke_vinculo(self.worker, worker_link)

        owner_link = self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.VINCULO_READ, PermissionCode.VINCULO_REVOKE_CO_OWNER,
        ], principal=True)
        with self.assertRaises(PermissionError):
            revoke_vinculo(self.owner, owner_link)

        other = self.ranch_link(self.other_worker, self.ranch_a, permissions=[PermissionCode.RANCH_READ])
        with self.assertRaises(PermissionError):
            grant_vinculo_permissions(self.worker, other, [PermissionCode.ANIMAL_CAPTURE])

    def test_grant_rejects_permission_actor_does_not_effectively_hold_atomically(self):
        target = self.ranch_link(
            self.worker,
            self.ranch_a,
            permissions=[PermissionCode.RANCH_READ],
            access_revision=4,
        )
        actor_link = self.ranch_link(
            self.owner,
            self.ranch_a,
            profile="OWNER",
            permissions=[PermissionCode.VINCULO_MANAGE_WORKERS, PermissionCode.RANCH_READ],
            principal=True,
        )
        target.version = 8
        target.save(update_fields=["version"])
        before_permissions = list(target.permissions)
        before_revision = target.access_revision
        before_version = target.version
        before_audits = list(Auditoria.objects.filter(
            resource_type="Vinculo",
            resource_id=target.id,
        ).values_list("pk", "action", "before_version", "after_version"))

        self.assertIn(PermissionCode.VINCULO_MANAGE_WORKERS.value, actor_link.permissions)
        self.assertNotIn(PermissionCode.ANIMAL_CAPTURE.value, actor_link.permissions)
        self.assertIn(
            PermissionCode.ANIMAL_CAPTURE,
            PROFILE_CATALOG["1.0"]["WORKER"].max_permissions,
        )
        with self.assertRaises(PermissionError) as denied:
            grant_vinculo_permissions(
                self.owner,
                target,
                [PermissionCode.RANCH_READ, PermissionCode.ANIMAL_CAPTURE],
            )

        self.assertEqual(str(denied.exception), "PERMISSION_DENIED")
        target.refresh_from_db()
        self.assertEqual(target.permissions, before_permissions)
        self.assertEqual(target.access_revision, before_revision)
        self.assertEqual(target.version, before_version)
        after_audits = list(Auditoria.objects.filter(
            resource_type="Vinculo",
            resource_id=target.id,
        ).values_list("pk", "action", "before_version", "after_version"))
        self.assertEqual(after_audits, before_audits)

    def test_profile_version_reduction_expansion_and_audit(self):
        target = self.ranch_link(self.worker, self.ranch_a, permissions=[PermissionCode.ANIMAL_CAPTURE])
        owner = self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.VINCULO_MANAGE_WORKERS,
            PermissionCode.VINCULO_INVITE_CO_OWNER,
            PermissionCode.RANCH_READ,
            PermissionCode.ANIMAL_CAPTURE,
        ], principal=True)

        custom = {
            "1.0": {"WORKER": ProfileVersion("1.0", frozenset(PROFILE_CATALOG["1.0"]["WORKER"].max_permissions))},
            "1.1": {"WORKER": ProfileVersion("1.1", frozenset({PermissionCode.RANCH_READ, PermissionCode.ANIMAL_CAPTURE}))},
        }
        target.profile_version = "1.1"
        target.save(update_fields=["profile_version"])
        decision = evaluate_access(self.worker, Scope(ScopeKind.RANCH, self.ranch_a.id),
                                  PermissionCode.ANIMAL_CAPTURE, catalog=custom, now=self.now)
        self.assertTrue(decision.allowed)

        reduced = {
            "1.0": {"WORKER": ProfileVersion("1.0", frozenset(PROFILE_CATALOG["1.0"]["WORKER"].max_permissions))},
            "1.1": {"WORKER": ProfileVersion("1.1", frozenset({PermissionCode.RANCH_READ}))},
        }
        target.permissions = [PermissionCode.ANIMAL_CAPTURE.value]
        target.save(update_fields=["permissions"])
        decision = evaluate_access(self.worker, Scope(ScopeKind.RANCH, self.ranch_a.id),
                                  PermissionCode.ANIMAL_CAPTURE, catalog=reduced, now=self.now)
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.http_status, 403)

        target.profile_version = "1.0"
        target.permissions = [PermissionCode.RANCH_READ.value]
        target.save(update_fields=["profile_version", "permissions"])
        before_revision = target.access_revision
        before_version = target.version
        grant_vinculo_permissions(
            self.owner,
            target,
            [PermissionCode.RANCH_READ, PermissionCode.ANIMAL_CAPTURE],
            profile_version="1.1",
        )
        target.refresh_from_db()
        self.assertEqual(target.access_revision, before_revision + 1)
        self.assertEqual(target.version, before_version + 1)
        audit = Auditoria.objects.get(
            resource_type="Vinculo",
            resource_id=target.id,
            action="CHANGE_PERMISSIONS",
        )
        self.assertEqual(audit.before_version, before_version)
        self.assertEqual(audit.after_version, before_version + 1)
        self.assertGreaterEqual(len(audit.reason.strip()), 10)
        self.assertLessEqual(len(audit.reason), 1000)

    def test_capture_validation_separation(self):
        self.ranch_link(self.worker, self.ranch_a, permissions=[
            PermissionCode.RANCH_READ, PermissionCode.ISOLATION_CAPTURE,
        ])
        ranch_scope = Scope(ScopeKind.RANCH, self.ranch_a.id)
        self.assertTrue(evaluate_access(self.worker, ranch_scope, PermissionCode.ISOLATION_CAPTURE, now=self.now).allowed)
        for permission in (
            PermissionCode.HEALTH_VALIDATE_CLINICAL,
            PermissionCode.NUTRITION_VALIDATE,
            PermissionCode.FINANCE_AUTHORIZE,
        ):
            decision = evaluate_access(self.worker, ranch_scope, permission, now=self.now)
            self.assertFalse(decision.allowed)
            self.assertEqual(decision.http_status, 403)

    def test_association_vet_and_evaluator_access(self):
        self.affiliation(shared_sections=["CLINICAL"])
        inst_vet = self.association_link(self.vet, "ASSOCIATION_VET", [
            PermissionCode.RANCH_READ, PermissionCode.HEALTH_CAPTURE,
            PermissionCode.AFFILIATION_READ_SHARED,
        ])
        ranch_scope = Scope(ScopeKind.RANCH, self.ranch_a.id)
        decision = evaluate_access(self.vet, ranch_scope, PermissionCode.HEALTH_CAPTURE,
                                   accreditation_reader=AccreditedReader(), now=self.now)
        self.assertEqual(decision.http_status, 404)

        inst_vet.delegated_ranches.add(self.ranch_a)
        direct = self.ranch_link(self.vet, self.ranch_a, profile="ASSOCIATION_VET", permissions=[
            PermissionCode.RANCH_READ, PermissionCode.HEALTH_CAPTURE,
        ])
        decision = evaluate_access(self.vet, ranch_scope, PermissionCode.HEALTH_CAPTURE,
                                   section="CLINICAL", accreditation_reader=AccreditedReader(), now=self.now)
        self.assertTrue(decision.allowed)

        inst_eval = self.association_link(self.evaluator, "EVALUATOR_TECH", [
            PermissionCode.RANCH_READ, PermissionCode.AFFILIATION_READ_SHARED,
        ])
        inst_eval.delegated_ranches.add(self.ranch_a)
        decision = evaluate_access(self.evaluator, ranch_scope, PermissionCode.RANCH_READ,
                                   section="CLINICAL", delegated_ranch_ids={self.ranch_a.id},
                                   accreditation_reader=AccreditedReader(), now=self.now)
        self.assertTrue(decision.allowed)
        decision = evaluate_access(self.evaluator, ranch_scope, PermissionCode.RANCH_READ,
                                   section="FINANCE", delegated_ranch_ids={self.ranch_a.id},
                                   accreditation_reader=AccreditedReader(), now=self.now)
        self.assertEqual(decision.http_status, 404)
        decision = evaluate_access(self.evaluator, Scope(ScopeKind.RANCH, self.ranch_b.id),
                                   PermissionCode.RANCH_READ, section="CLINICAL",
                                   delegated_ranch_ids={self.ranch_a.id},
                                   accreditation_reader=AccreditedReader(), now=self.now)
        self.assertEqual(decision.http_status, 404)

    def test_affiliation_ended_and_correction_conflict(self):
        ended = self.affiliation(status="ENDED", shared_sections=["CLINICAL"], ended_at=self.now)
        scope = Scope(ScopeKind.RANCH, self.ranch_a.id)
        self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.RANCH_READ, PermissionCode.ANIMAL_EDIT_DIRECT,
            PermissionCode.MORTALITY_ANNUL_DIRECT, PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
        ], principal=True)
        self.association_link(self.evaluator, "ASSOCIATION_ADMIN", [
            PermissionCode.AFFILIATION_READ_SHARED, PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
        ])
        before = self.now - timedelta(hours=1)
        self.assertTrue(evaluate_access(self.owner, scope, PermissionCode.RANCH_READ,
                                        event_effective_at=before, section="INVENTORY", now=self.now).allowed)
        self.assertEqual(evaluate_access(self.evaluator, scope, PermissionCode.AFFILIATION_READ_SHARED,
                                         event_effective_at=before, section="INVENTORY", now=self.now).http_status, 403)
        frozen = evaluate_access(self.evaluator, scope, PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
                                 event_effective_at=before, section="CLINICAL", now=self.now)
        self.assertTrue(frozen.allowed)
        later = evaluate_access(self.evaluator, scope, PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
                                event_effective_at=self.now + timedelta(seconds=1), section="CLINICAL", now=self.now)
        self.assertEqual(later.http_status, 404)

        ended.status = "ACTIVE"
        ended.active_from = self.now - timedelta(days=1)
        ended.ended_at = None
        ended.save(update_fields=["status", "active_from", "ended_at"])
        for permission in (PermissionCode.ANIMAL_EDIT_DIRECT, PermissionCode.MORTALITY_ANNUL_DIRECT):
            decision = evaluate_access(self.owner, scope, permission,
                                      event_effective_at=self.now - timedelta(hours=1),
                                      section="INVENTORY", now=self.now)
            self.assertEqual(decision.http_status, 409)
            self.assertEqual(decision.error_code, "STATE_CONFLICT")

    def test_institutional_finance_read_requires_grant_and_current_sharing(self):
        affiliation = self.affiliation(shared_sections=["INVENTORY"])
        link = self.association_link(self.admin, "ASSOCIATION_ADMIN", [PermissionCode.ANIMAL_READ],
                                     profile_version="1.1")
        scope = Scope(ScopeKind.RANCH, self.ranch_a.id)
        self.assertTrue(evaluate_access(self.admin, scope, PermissionCode.ANIMAL_READ,
                                        section="INVENTORY", now=self.now).allowed)
        self.assertEqual(evaluate_access(self.admin, scope, PermissionCode.FINANCE_VIEW,
                                         now=self.now).http_status, 403)
        link.permissions.append(PermissionCode.FINANCE_VIEW.value)
        link.save(update_fields=["permissions"])
        self.assertEqual(evaluate_access(self.admin, scope, PermissionCode.FINANCE_VIEW,
                                         now=self.now).http_status, 404)
        affiliation.shared_sections.append("FINANCE")
        affiliation.save(update_fields=["shared_sections"])
        self.assertTrue(evaluate_access(self.admin, scope, PermissionCode.FINANCE_VIEW, now=self.now).allowed)
        Afiliacion.objects.filter(pk=affiliation.pk).update(
            status="WITHDRAWAL_PENDING", withdrawal_requested_at=self.now,
            withdrawal_due_at=self.now + timedelta(days=7),
        )
        self.assertEqual(evaluate_access(self.admin, scope, PermissionCode.FINANCE_VIEW,
                                         now=self.now).http_status, 404)

    def test_active_affiliation_controls_corrections_and_ended_remains_archivable(self):
        ended_at = self.now - timedelta(days=2)
        self.affiliation(
            status="ENDED",
            shared_sections=["INVENTORY"],
            active_from=self.now - timedelta(days=4),
            ended_at=ended_at,
            association=self.association,
        )
        other_association = Association.objects.create(name="Asociación Dos", status="ACTIVE")
        self.affiliation(
            status="ACTIVE",
            active_from=self.now - timedelta(days=1),
            association=other_association,
        )

        self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.ANIMAL_EDIT_DIRECT,
        ], principal=True)
        correction = evaluate_access(
            self.owner,
            Scope(ScopeKind.RANCH, self.ranch_a.id),
            PermissionCode.ANIMAL_EDIT_DIRECT,
            event_effective_at=self.now,
            now=self.now,
        )
        self.assertEqual(correction.http_status, 409)
        self.assertEqual(correction.error_code, "STATE_CONFLICT")

        self.association_link(self.admin, "ASSOCIATION_ADMIN", [
            PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
        ])
        archive = evaluate_access(
            self.admin,
            Scope(ScopeKind.RANCH, self.ranch_a.id),
            PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
            event_effective_at=ended_at - timedelta(hours=1),
            section="INVENTORY",
            now=self.now,
        )
        self.assertTrue(archive.allowed)
        self.assertEqual(archive.reason, "frozen_archive_allowed")

    def test_active_affiliation_wins_across_institutional_candidates(self):
        previous_association = self.association
        current_association = Association.objects.create(name="Asociación Actual", status="ACTIVE")
        self.affiliation(
            status="ENDED",
            ended_at=self.now - timedelta(days=1),
            association=previous_association,
        )
        self.affiliation(
            status="ACTIVE",
            active_from=self.now - timedelta(hours=2),
            association=current_association,
        )
        permissions = [
            PermissionCode.VINCULO_READ,
            PermissionCode.AFFILIATION_READ_SHARED,
        ]
        self.association_link(
            self.admin,
            "ASSOCIATION_ADMIN",
            permissions,
            association=previous_association,
        )
        self.association_link(
            self.admin,
            "ASSOCIATION_ADMIN",
            permissions,
            association=current_association,
        )

        decision = evaluate_access(
            self.admin,
            Scope(ScopeKind.RANCH, self.ranch_a.id),
            PermissionCode.AFFILIATION_READ_SHARED,
            now=self.now,
        )
        self.assertTrue(decision.allowed)

    def test_frozen_archive_uses_only_the_ended_period_containing_event(self):
        first_start = self.now - timedelta(days=12)
        first_end = self.now - timedelta(days=8)
        second_start = self.now - timedelta(days=7)
        second_end = self.now - timedelta(days=2)
        self.affiliation(
            status="ENDED",
            shared_sections=["INVENTORY"],
            active_from=first_start,
            ended_at=first_end,
        )
        self.affiliation(
            status="ENDED",
            shared_sections=["CLINICAL"],
            active_from=second_start,
            ended_at=second_end,
        )
        self.association_link(self.admin, "ASSOCIATION_ADMIN", [
            PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
        ])
        scope = Scope(ScopeKind.RANCH, self.ranch_a.id)

        first_period_clinical = evaluate_access(
            self.admin,
            scope,
            PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
            event_effective_at=first_start + timedelta(days=1),
            section="CLINICAL",
            now=self.now,
        )
        self.assertFalse(first_period_clinical.allowed)
        self.assertEqual(first_period_clinical.http_status, 404)
        self.assertEqual(first_period_clinical.error_code, "NOT_FOUND")

        gap_event = evaluate_access(
            self.admin,
            scope,
            PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
            event_effective_at=first_end + timedelta(hours=12),
            section="INVENTORY",
            now=self.now,
        )
        self.assertFalse(gap_event.allowed)
        self.assertEqual(gap_event.http_status, 404)
        self.assertEqual(gap_event.error_code, "NOT_FOUND")

        second_period_clinical = evaluate_access(
            self.admin,
            scope,
            PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
            event_effective_at=second_start + timedelta(days=1),
            section="CLINICAL",
            now=self.now,
        )
        self.assertTrue(second_period_clinical.allowed)
        self.assertEqual(second_period_clinical.reason, "frozen_archive_allowed")

    def test_association_vet_direct_access_requires_institutional_link(self):
        self.affiliation(shared_sections=["CLINICAL"])
        self.ranch_link(self.vet, self.ranch_a, profile="ASSOCIATION_VET", permissions=[
            PermissionCode.RANCH_READ,
            PermissionCode.HEALTH_CAPTURE,
        ])

        decision = evaluate_access(
            self.vet,
            Scope(ScopeKind.RANCH, self.ranch_a.id),
            PermissionCode.HEALTH_CAPTURE,
            accreditation_reader=AccreditedReader(),
            now=self.now,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.http_status, 404)

    def test_association_vet_institutional_access_requires_direct_ranch_link(self):
        self.affiliation(shared_sections=["CLINICAL"])
        self.association_link(self.vet, "ASSOCIATION_VET", [
            PermissionCode.RANCH_READ,
            PermissionCode.HEALTH_CAPTURE,
            PermissionCode.AFFILIATION_READ_SHARED,
        ])

        decision = evaluate_access(
            self.vet,
            Scope(ScopeKind.RANCH, self.ranch_a.id),
            PermissionCode.HEALTH_CAPTURE,
            accreditation_reader=AccreditedReader(),
            now=self.now,
        )
        self.assertFalse(decision.allowed)
        self.assertEqual(decision.http_status, 404)

    def test_ended_affiliation_blocks_association_vet_but_not_independent_profiles(self):
        self.affiliation(
            status="ENDED",
            shared_sections=["CLINICAL"],
            ended_at=self.now,
        )
        institution = self.association_link(self.vet, "ASSOCIATION_VET", [
            PermissionCode.RANCH_READ,
            PermissionCode.HEALTH_CAPTURE,
            PermissionCode.AFFILIATION_READ_SHARED,
        ])
        institution.delegated_ranches.add(self.ranch_a)
        self.ranch_link(self.vet, self.ranch_a, profile="ASSOCIATION_VET", permissions=[
            PermissionCode.RANCH_READ,
            PermissionCode.HEALTH_CAPTURE,
        ])
        self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.RANCH_READ,
            PermissionCode.HEALTH_CAPTURE,
        ], principal=True)
        self.ranch_link(self.worker, self.ranch_a, profile="PRIVATE_VET", permissions=[
            PermissionCode.RANCH_READ,
            PermissionCode.HEALTH_CAPTURE,
        ])

        scope = Scope(ScopeKind.RANCH, self.ranch_a.id)
        institutional_vet = evaluate_access(
            self.vet,
            scope,
            PermissionCode.HEALTH_CAPTURE,
            accreditation_reader=AccreditedReader(),
            now=self.now,
        )
        self.assertFalse(institutional_vet.allowed)
        self.assertEqual(institutional_vet.reason, "affiliation_ended")
        self.assertTrue(evaluate_access(
            self.owner, scope, PermissionCode.HEALTH_CAPTURE, now=self.now,
        ).allowed)
        self.assertTrue(evaluate_access(
            self.worker, scope, PermissionCode.HEALTH_CAPTURE,
            accreditation_reader=AccreditedReader(), now=self.now,
        ).allowed)

    def test_offline_uncertainty_requires_review_without_valid_until(self):
        link = self.ranch_link(self.worker, self.ranch_a, permissions=[PermissionCode.RANCH_READ])
        offline = OfflineCaptureContext(
            captured_at=self.now,
            estimated_server_time=self.now,
            clock_uncertainty=timedelta(minutes=6),
            access_revision=link.access_revision,
        )

        decision = evaluate_access(
            self.worker,
            Scope(ScopeKind.RANCH, self.ranch_a.id),
            PermissionCode.RANCH_READ,
            offline_capture=offline,
            now=self.now,
        )
        self.assertTrue(decision.allowed)
        self.assertTrue(decision.requires_review)
        self.assertEqual(decision.reason, "offline_requires_review")

    def test_offline_missing_time_requires_review_with_valid_until(self):
        link = self.ranch_link(
            self.worker,
            self.ranch_a,
            permissions=[PermissionCode.RANCH_READ],
            valid_until=self.now + timedelta(days=1),
        )
        offline = OfflineCaptureContext(
            captured_at=None,
            estimated_server_time=None,
            clock_uncertainty=timedelta(0),
            access_revision=link.access_revision,
        )

        decision = evaluate_access(
            self.worker,
            Scope(ScopeKind.RANCH, self.ranch_a.id),
            PermissionCode.RANCH_READ,
            offline_capture=offline,
            now=self.now,
        )

        self.assertTrue(decision.allowed)
        self.assertTrue(decision.requires_review)
        self.assertEqual(decision.reason, "offline_requires_review")

    def test_grant_resolves_destination_profile_from_locked_row(self):
        target = self.ranch_link(self.worker, self.ranch_a, permissions=[PermissionCode.RANCH_READ])
        self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.VINCULO_MANAGE_WORKERS,
            PermissionCode.RANCH_READ,
            PermissionCode.ANIMAL_CAPTURE,
        ], principal=True)
        target.profile_version = "unknown-stale-version"

        granted = grant_vinculo_permissions(
            self.owner,
            target,
            [PermissionCode.RANCH_READ, PermissionCode.ANIMAL_CAPTURE],
        )
        self.assertEqual(granted.profile_version, "1.0")
        self.assertIn(PermissionCode.ANIMAL_CAPTURE.value, granted.permissions)

    def test_grant_and_revoke_use_one_id_ordered_lock_query(self):
        target = self.ranch_link(self.worker, self.ranch_a, permissions=[PermissionCode.RANCH_READ])
        self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.VINCULO_MANAGE_WORKERS,
            PermissionCode.RANCH_READ,
            PermissionCode.ANIMAL_CAPTURE,
        ], principal=True)

        def capture_locks(operation):
            lock_queries = []
            original_fetch_all = QuerySet._fetch_all

            def tracked_fetch_all(queryset):
                if (
                    queryset.query.select_for_update
                    and queryset.model is Vinculo
                    and queryset._result_cache is None
                ):
                    lock_queries.append(queryset.query.sql_with_params())
                return original_fetch_all(queryset)

            with patch.object(QuerySet, "_fetch_all", tracked_fetch_all):
                operation()
            return lock_queries

        grant_locks = capture_locks(lambda: grant_vinculo_permissions(
            self.owner,
            target,
            [PermissionCode.RANCH_READ, PermissionCode.ANIMAL_CAPTURE],
        ))
        revoke_locks = capture_locks(lambda: revoke_vinculo(self.owner, target))

        for lock_queries in (grant_locks, revoke_locks):
            self.assertEqual(len(lock_queries), 1, lock_queries)
            sql, params = lock_queries[0]
            self.assertIn(" OR ", sql.upper())
            self.assertIn(target.id, params)
            self.assertIn(self.owner.id, params)
            normalized_sql = sql.lower()
            order_clause = normalized_sql.split("order by", 1)[1].split("for update", 1)[0]
            self.assertRegex(order_clause, r'"id"\s+asc')
            lock_clause = normalized_sql.split("for update", 1)[1]
            self.assertIn('of "core_vinculo"', lock_clause)
            self.assertNotIn("accounts_user", lock_clause)

    def test_grant_rechecks_actor_account_state_from_db_after_locking(self):
        target = self.ranch_link(self.worker, self.ranch_a, permissions=[PermissionCode.RANCH_READ])
        self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.VINCULO_MANAGE_WORKERS,
            PermissionCode.RANCH_READ,
            PermissionCode.ANIMAL_CAPTURE,
        ], principal=True)
        original_permissions = list(target.permissions)
        lock_acquired = False
        original_fetch_all = QuerySet._fetch_all

        def suspend_actor_after_lock(queryset):
            nonlocal lock_acquired
            if (
                queryset.query.select_for_update
                and queryset.model is Vinculo
                and queryset._result_cache is None
            ):
                result = original_fetch_all(queryset)
                get_user_model().objects.filter(pk=self.owner.pk).update(
                    is_active=False,
                    status="SUSPENDED",
                )
                lock_acquired = True
                return result
            return original_fetch_all(queryset)

        self.assertTrue(self.owner.is_active)
        self.assertEqual(self.owner.status, "ACTIVE")
        with patch.object(QuerySet, "_fetch_all", suspend_actor_after_lock):
            with self.assertRaises(PermissionError) as denied:
                grant_vinculo_permissions(
                    self.owner,
                    target,
                    [PermissionCode.RANCH_READ, PermissionCode.ANIMAL_CAPTURE],
                )

        self.assertTrue(lock_acquired)
        self.assertEqual(str(denied.exception), "PERMISSION_DENIED")
        self.assertTrue(self.owner.is_active)
        self.assertEqual(self.owner.status, "ACTIVE")
        target.refresh_from_db()
        self.assertEqual(target.permissions, original_permissions)
        self.assertEqual(target.access_revision, 1)
        self.assertFalse(Auditoria.objects.filter(
            resource_type="Vinculo",
            resource_id=target.id,
            action="CHANGE_PERMISSIONS",
        ).exists())

    def test_mutual_admin_revocations_fail_cleanly_after_authority_is_removed(self):
        actor_a_link = self.association_link(self.owner, "ASSOCIATION_ADMIN", [
            PermissionCode.VINCULO_MANAGE_INSTITUTIONAL_MEMBERS,
        ])
        actor_b_link = self.association_link(self.coowner, "ASSOCIATION_ADMIN", [
            PermissionCode.VINCULO_MANAGE_INSTITUTIONAL_MEMBERS,
        ])

        revoke_vinculo(self.owner, actor_b_link)
        actor_b_link.refresh_from_db()
        self.assertEqual(actor_b_link.status, "REVOKED")

        with self.assertRaises(PermissionError) as denied:
            revoke_vinculo(self.coowner, actor_a_link)
        self.assertEqual(str(denied.exception), "PERMISSION_DENIED")
        self.assertFalse(Auditoria.objects.filter(
            resource_type="Vinculo",
            resource_id=actor_a_link.id,
            action="REVOKE",
        ).exists())
    def test_grant_rejects_inactive_or_out_of_window_delegators(self):
        target = self.ranch_link(self.worker, self.ranch_a, permissions=[PermissionCode.RANCH_READ])
        for valid_from, valid_until in (
            (self.now - timedelta(days=1), self.now - timedelta(seconds=1)),
            (self.now + timedelta(seconds=1), None),
        ):
            with self.subTest(valid_from=valid_from, valid_until=valid_until):
                delegate = self.ranch_link(
                    self.owner,
                    self.ranch_a,
                    profile="OWNER",
                    permissions=[
                        PermissionCode.VINCULO_MANAGE_WORKERS,
                        PermissionCode.RANCH_READ,
                        PermissionCode.ANIMAL_CAPTURE,
                    ],
                    principal=True,
                    valid_from=valid_from,
                    valid_until=valid_until,
                )
                with self.assertRaises(PermissionError):
                    self.grant_at_test_time(
                        self.owner,
                        target,
                        [PermissionCode.RANCH_READ, PermissionCode.ANIMAL_CAPTURE],
                    )
                delegate.delete()

        valid_delegate = self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.VINCULO_MANAGE_WORKERS,
            PermissionCode.RANCH_READ,
            PermissionCode.ANIMAL_CAPTURE,
        ], principal=True)
        granted = self.grant_at_test_time(
            self.owner,
            target,
            [PermissionCode.RANCH_READ, PermissionCode.ANIMAL_CAPTURE],
        )
        self.assertCountEqual(
            granted.permissions,
            [PermissionCode.RANCH_READ.value, PermissionCode.ANIMAL_CAPTURE.value],
        )

        self.owner.is_active = False
        self.owner.save(update_fields=["is_active"])
        with self.assertRaises(PermissionError):
            grant_vinculo_permissions(
                self.owner,
                target,
                [PermissionCode.RANCH_READ, PermissionCode.ANIMAL_CAPTURE],
            )
        self.owner.is_active = True
        self.owner.save(update_fields=["is_active"])
        valid_delegate.delete()

    def test_revoke_worker_requires_management_authority(self):
        target = self.ranch_link(self.worker, self.ranch_a, permissions=[PermissionCode.RANCH_READ])
        self.ranch_link(self.other_worker, self.ranch_a, permissions=[PermissionCode.RANCH_READ])

        with self.assertRaises(PermissionError):
            revoke_vinculo(self.other_worker, target)
        self.assertFalse(Auditoria.objects.filter(resource_type="Vinculo", resource_id=target.id).exists())

        self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.VINCULO_MANAGE_WORKERS,
        ], principal=True)
        revoked = revoke_vinculo(self.owner, target)
        self.assertEqual(revoked.status, "REVOKED")

    def test_revoke_preserves_original_valid_until_when_already_revoked(self):
        original_valid_until = self.now - timedelta(days=4)
        target = self.ranch_link(
            self.worker,
            self.ranch_a,
            status="REVOKED",
            valid_until=original_valid_until,
        )
        self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.VINCULO_MANAGE_WORKERS,
        ], principal=True)

        revoked = revoke_vinculo(self.owner, target)
        self.assertEqual(revoked.valid_until, original_valid_until)

    def test_revoke_active_vinculo_does_not_extend_expired_valid_until(self):
        expired_at = self.now - timedelta(days=1)
        target = self.ranch_link(
            self.worker,
            self.ranch_a,
            status="ACTIVE",
            valid_until=expired_at,
        )
        self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.VINCULO_MANAGE_WORKERS,
        ], principal=True)

        revoked = revoke_vinculo(self.owner, target)
        self.assertEqual(revoked.status, "REVOKED")
        self.assertEqual(revoked.valid_until, expired_at)

    def test_filter_includes_ranches_reached_through_active_association_link(self):
        self.affiliation(shared_sections=["INVENTORY"])
        self.association_link(self.admin, "ASSOCIATION_ADMIN", [
            PermissionCode.AFFILIATION_READ_SHARED,
        ])

        ranch_ids = filter_authorized_ranch_ids(
            self.admin,
            PermissionCode.AFFILIATION_READ_SHARED,
            now=self.now,
        )
        self.assertEqual(ranch_ids, {self.ranch_a.id})

    def test_scoped_permission_passes_trusted_accreditation_reader(self):
        reader = AccreditedReader()
        request = SimpleNamespace(user=self.vet, acting_session=None)
        view = SimpleNamespace(
            required_permission=PermissionCode.HEALTH_CAPTURE,
            kwargs={"ranch_id": self.ranch_a.id},
            accreditation_reader=reader,
        )
        allowed_decision = SimpleNamespace(allowed=True)

        with patch("apps.accounts.access_policy.evaluate_access", return_value=allowed_decision) as evaluate:
            self.assertTrue(ScopedActionPermission().has_permission(request, view))

        self.assertIs(evaluate.call_args.kwargs["accreditation_reader"], reader)

    def test_official_owner_vs_coowner(self):
        owner_link = self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.VINCULO_MANAGE_WORKERS, PermissionCode.VINCULO_INVITE_CO_OWNER,
            PermissionCode.VINCULO_REVOKE_CO_OWNER,
        ], principal=True)
        coowner_link = self.ranch_link(self.coowner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.VINCULO_MANAGE_WORKERS,
            PermissionCode.VINCULO_INVITE_CO_OWNER,
            PermissionCode.RANCH_READ,
            PermissionCode.ANIMAL_CAPTURE,
        ], principal=False)
        target = self.ranch_link(self.worker, self.ranch_a, profile="WORKER", permissions=[PermissionCode.RANCH_READ])

        grant_before_version = target.version
        granted = grant_vinculo_permissions(self.coowner, target,
                                            [PermissionCode.RANCH_READ, PermissionCode.ANIMAL_CAPTURE])
        self.assertGreater(granted.access_revision, 1)
        grant_audit = Auditoria.objects.get(
            resource_type="Vinculo",
            resource_id=target.id,
            action="CHANGE_PERMISSIONS",
        )
        self.assertEqual(grant_audit.before_version, grant_before_version)
        self.assertEqual(grant_audit.after_version, grant_before_version + 1)
        self.assertGreaterEqual(len(grant_audit.reason.strip()), 10)
        self.assertLessEqual(len(grant_audit.reason), 1000)

        with self.assertRaises(PermissionError):
            revoke_vinculo(self.coowner, owner_link)
        with self.assertRaises(PermissionError):
            revoke_vinculo(self.coowner, coowner_link)

        revoke_before_version = coowner_link.version
        revoke_vinculo(self.owner, coowner_link)
        coowner_link.refresh_from_db()
        self.assertEqual(coowner_link.status, "REVOKED")
        revoke_audit = Auditoria.objects.get(
            resource_type="Vinculo",
            resource_id=coowner_link.id,
            action="REVOKE",
        )
        self.assertEqual(revoke_audit.before_version, revoke_before_version)
        self.assertEqual(revoke_audit.after_version, revoke_before_version + 1)
        self.assertGreaterEqual(len(revoke_audit.reason.strip()), 10)
        self.assertLessEqual(len(revoke_audit.reason), 1000)

    def test_offline_revocation_uses_full_uncertainty_interval(self):
        valid_until = self.now
        link = self.ranch_link(
            self.worker,
            self.ranch_a,
            permissions=[PermissionCode.RANCH_READ],
            status="REVOKED",
            valid_until=valid_until,
        )
        scope = Scope(ScopeKind.RANCH, self.ranch_a.id)

        completely_before = OfflineCaptureContext(
            captured_at=valid_until - timedelta(minutes=5),
            estimated_server_time=valid_until - timedelta(minutes=5),
            clock_uncertainty=timedelta(minutes=1),
            access_revision=link.access_revision,
        )
        before_decision = evaluate_access(
            self.worker, scope, PermissionCode.RANCH_READ,
            offline_capture=completely_before, now=self.now,
        )
        self.assertTrue(before_decision.allowed)
        self.assertFalse(before_decision.requires_review)
        self.assertEqual(before_decision.reason, "offline_delivery_allowed")

        completely_after = OfflineCaptureContext(
            captured_at=valid_until + timedelta(minutes=5),
            estimated_server_time=valid_until + timedelta(minutes=5),
            clock_uncertainty=timedelta(minutes=1),
            access_revision=link.access_revision,
        )
        after_decision = evaluate_access(
            self.worker, scope, PermissionCode.RANCH_READ,
            offline_capture=completely_after, now=self.now,
        )
        self.assertFalse(after_decision.allowed)
        self.assertEqual(after_decision.http_status, 403)
        self.assertEqual(after_decision.reason, "offline_revocation_elapsed")

        crossing_cut = OfflineCaptureContext(
            captured_at=valid_until + timedelta(minutes=1),
            estimated_server_time=valid_until + timedelta(minutes=1),
            clock_uncertainty=timedelta(minutes=2),
            access_revision=link.access_revision,
        )
        crossing_decision = evaluate_access(
            self.worker, scope, PermissionCode.RANCH_READ,
            offline_capture=crossing_cut, now=self.now,
        )
        self.assertGreater(crossing_cut.estimated_server_time, valid_until)
        self.assertTrue(crossing_decision.allowed)
        self.assertTrue(crossing_decision.requires_review)
        self.assertEqual(crossing_decision.reason, "offline_requires_review")

    def test_api008_owner_finance_grant_and_denials(self):
        owner_link = self.ranch_link(self.owner, self.ranch_a, profile="OWNER", permissions=[
            PermissionCode.FINANCE_AUTHORIZE,
        ], principal=True)
        identity = ActingIdentity(self.owner.public_id, uuid4())
        session = ActingSession(identity, ActingSessionState.ACTIVE)
        operation = SensitiveOperation(
            SensitiveAction.AUTHORIZE_SENSITIVE_FINANCIAL,
            Scope(ScopeKind.RANCH, self.ranch_a.id),
            uuid4(),
        )
        grant = build_operation_grant(identity, operation, session=session, now=self.now)
        self.assertIsNotNone(grant)

        evidence = ReinforcedEvidence(identity, Factor.AUTHENTICATOR_TOTP,
                                      EvidenceOrigin.REAUTHENTICATION, Freshness.CURRENT)
        context = ReinforcedContext(identity, grant, evidence)
        self.assertEqual(grant.identity, identity)
        self.assertEqual(grant.operation, operation)
        self.assertEqual(context.acting_session(), session)
        self.assertEqual(context.grant_for(identity, operation), grant)
        self.assertEqual(context.evidence_for(identity), evidence)
        from .sensitive_action_policy import evaluate_sensitive_operation
        decision = evaluate_sensitive_operation(operation, context=context)
        self.assertEqual(decision, PolicyDecision.INTERNAL_CHECK_PASSED)

        worker_link = self.ranch_link(self.worker, self.ranch_a, permissions=[PermissionCode.FINANCE_AUTHORIZE])
        worker_identity = ActingIdentity(self.worker.public_id, uuid4())
        worker_session = ActingSession(worker_identity, ActingSessionState.ACTIVE)
        self.assertIsNone(build_operation_grant(worker_identity, operation, session=worker_session, now=self.now))

        private_vet = self.ranch_link(self.vet, self.ranch_a, profile="PRIVATE_VET", permissions=[
            PermissionCode.FINANCE_AUTHORIZE,
        ])
        vet_identity = ActingIdentity(self.vet.public_id, uuid4())
        vet_session = ActingSession(vet_identity, ActingSessionState.ACTIVE)
        self.assertIsNone(build_operation_grant(vet_identity, operation, session=vet_session, now=self.now))
