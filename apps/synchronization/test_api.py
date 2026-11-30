from datetime import datetime, timedelta, timezone as dt_timezone
from uuid import uuid4
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.test import RequestFactory
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.access_policy import PermissionCode, Scope, ScopeKind, evaluate_access
from apps.accounts.models import SesionDispositivo
from apps.accounts.services import ACCESS_TTL, SESSION_TTL, _issue_session_tokens
from apps.accounts.session_adapters import acting_session_for_sensitive_policy
from apps.auditing.models import Auditoria
from apps.core.models import Ranch, Vinculo
from .models import AutorizacionOffline, Operacion
from .services import fingerprint_payload, resolve_operation_concurrency


@override_settings(ALLOWED_HOSTS=["testserver"])
class OfflineSyncApiTests(APITestCase):
    def setUp(self):
        self.now = timezone.now()
        User = get_user_model()
        self.user = User.objects.create_user(username="offline-a", password="x",
            phone="+523312340001", phone_verified=True)
        self.other = User.objects.create_user(username="offline-b", password="x",
            phone="+523312340002", phone_verified=True)
        self.ranch = Ranch.objects.create(name="A", country="México", state="Jalisco",
            municipality="QA", locality="A", descriptive_location="QA",
            official_owner=self.other, created_by=self.other, created_by_type="USER", updated_by=self.other)
        self.link = Vinculo.objects.create(user=self.user, scope_type="RANCH", ranch=self.ranch,
            profile="WORKER", permissions=[PermissionCode.RANCH_READ.value, PermissionCode.ISOLATION_CAPTURE.value],
            profile_version="1.0", status="ACTIVE", valid_from=self.now-timedelta(days=1), access_revision=3,
            principal=False)
        self.session, self.token = self.make_session(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.token}")

    def make_session(self, user, expires=None):
        now = timezone.now()
        session = SesionDispositivo.objects.create(user=user, device_id=uuid4(), client_type="MOBILE",
            started_at=now, absolute_expires_at=now+SESSION_TTL, last_user_activity_at=now)
        if expires is not None:
            # Session.save makes its absolute lifetime immutable, as required.
            SesionDispositivo.objects.filter(pk=session.pk).update(absolute_expires_at=expires)
            session.refresh_from_db()
        access, _, _ = _issue_session_tokens(session, now)
        return session, access

    def issue_authorization(self):
        request = RequestFactory().get("/", HTTP_AUTHORIZATION=f"Bearer {self.token}")
        acting = acting_session_for_sensitive_policy(request, user=self.user, session=self.session)
        decision = evaluate_access(self.user, Scope(ScopeKind.RANCH, self.ranch.pk),
            PermissionCode.ISOLATION_CAPTURE, session=acting)
        self.assertTrue(decision.allowed, decision.reason)
        try:
            [evaluate_access(self.user, Scope(ScopeKind.RANCH, self.ranch.pk), p, session=acting)
             for p in PermissionCode]
        except Exception as exc:
            self.fail(f"effective-permission scan raised {type(exc).__name__}: {exc}")
        response = self.client.post("/api/v1/sync/authorization/", {"device_id": str(self.session.device_id),
            "ranch_ids": [str(self.ranch.pk), str(self.ranch.pk)], "sections": ["INVENTORY"]}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        return AutorizacionOffline.objects.get(pk=response.data["data"]["id"])

    def payload(self, auth, **overrides):
        instant = timezone.now()
        payload = {"operation_id": str(uuid4()), "authorization_id": str(auth.pk), "device_id": str(self.session.device_id), "ranch_id": str(self.ranch.pk),
            "kind": "ISOLATION_CREATE", "base_version": None, "fecha_efectiva": instant.date().isoformat(),
            "capture_context": {"declared_at": instant.isoformat(), "server_reference_at": instant.isoformat(),
                "monotonic_elapsed_ms": 0, "boot_context_id": str(uuid4()), "time_confidence": "CONTRASTABLE"},
            "payload": {"fecha_efectiva": instant.date().isoformat(), "motivo": "test"}}
        payload.update(overrides)
        return payload

    def make_operation(self, *, kind="WEIGHT_CREATE", base_version=None, resource_id=None,
                       resource_version=None, status="UNDER_REVIEW", payload=None, ranch=None, author=None):
        payload = payload or {"weight": 12}
        return Operacion.objects.create(operation_id=uuid4(), author=author or self.user,
            device_id=None, ranch=ranch or self.ranch, kind=kind,
            normalized_fingerprint=fingerprint_payload(payload), status=status, received_at=timezone.now(),
            base_version=base_version, resource_id=resource_id, resource_version=resource_version,
            response_data={"status": status, "requires_review": status == "UNDER_REVIEW",
                "review_data": {"payload": payload}})

    def test_concurrency_engine_keeps_independent_create_events(self):
        first = self.make_operation(payload={"event": 1})
        second = self.make_operation(payload={"event": 2})
        resolve_operation_concurrency(first, current_version=0, current_values={})
        resolve_operation_concurrency(second, current_version=0, current_values={})
        self.assertEqual(Operacion.objects.filter(pk__in=(first.pk, second.pk)).count(), 2)
        first.refresh_from_db()
        second.refresh_from_db()
        self.assertEqual((first.status, second.status), ("UNDER_REVIEW", "UNDER_REVIEW"))

    def test_concurrency_engine_merges_disjoint_fields_on_stale_base(self):
        resource_id = uuid4()
        previous = self.make_operation(base_version=1, resource_id=resource_id, resource_version=2,
            status="CONFIRMED", payload={"weight": 10})
        proposed = self.make_operation(base_version=1, resource_id=resource_id, status="RECEIVED",
            payload={"condition": "GOOD"})
        resolve_operation_concurrency(proposed, current_version=2, current_values={"weight": 10, "condition": "UNKNOWN"},
            intervening_operations=[previous])
        proposed.refresh_from_db()
        self.assertEqual(proposed.status, "CONFIRMED")
        self.assertEqual(proposed.resource_version, 3)
        self.assertEqual(proposed.response_data["review_data"]["payload"], {"weight": 10, "condition": "GOOD"})

    def test_concurrency_engine_marks_same_field_and_protected_event_conflicts(self):
        resource_id = uuid4()
        previous = self.make_operation(base_version=1, resource_id=resource_id, resource_version=2,
            status="CONFIRMED", payload={"weight": 10})
        overlap = self.make_operation(base_version=1, resource_id=resource_id, payload={"weight": 11})
        resolve_operation_concurrency(overlap, current_version=2, current_values={"weight": 10},
            intervening_operations=[previous])
        overlap.refresh_from_db()
        self.assertEqual(overlap.status, "CONFLICT")
        self.assertEqual(overlap.safe_error["conflict"]["conflicting_fields"], ["weight"])
        protected = self.make_operation(kind="DEATH_CREATE", base_version=1, resource_id=resource_id,
            payload={"condition": "DEAD"})
        resolve_operation_concurrency(protected, current_version=2, current_values={"condition": "ACTIVE"},
            intervening_operations=[])
        protected.refresh_from_db()
        self.assertEqual(protected.status, "CONFLICT")
        self.assertEqual(protected.safe_error["conflict"]["reason"], "PROTECTED_EVENT")

    def test_conflicts_are_ranch_isolated_and_require_resolution_authority(self):
        conflict = self.make_operation(kind="WEIGHT_UPDATE", base_version=1, resource_id=uuid4(), status="CONFLICT",
            payload={"weight": 12})
        conflict.response_data["conflict"] = {"current_version": 2, "base_version": 1,
            "conflicting_fields": ["weight"], "current_values": {"weight": 11},
            "proposed_values": {"weight": 12}, "reason": "OVERLAPPING_FIELDS"}
        conflict.save(update_fields=["response_data"])
        listing = self.client.get("/api/v1/sync/conflicts/")
        self.assertEqual(listing.status_code, 200, listing.data)
        self.assertEqual(listing.data["meta"]["pagination"]["total_items"], 1)
        denied = self.client.post(f"/api/v1/sync/conflicts/{conflict.operation_id}/resolve/",
            {"action": "ACCEPT_PROPOSED", "reason": "Resolver esta operacion"}, format="json")
        self.assertEqual(denied.status_code, 403, denied.data)

        foreign = Ranch.objects.create(name="B", country="México", state="Jalisco", municipality="QA",
            locality="B", descriptive_location="QA", official_owner=self.other,
            created_by=self.other, created_by_type="USER", updated_by=self.other)
        hidden = self.make_operation(kind="WEIGHT_UPDATE", base_version=1, resource_id=uuid4(), status="CONFLICT",
            ranch=foreign, payload={"weight": 9})
        self.assertEqual(self.client.post(f"/api/v1/sync/conflicts/{hidden.operation_id}/resolve/",
            {"action": "KEEP_CURRENT", "reason": "No tengo permiso"}, format="json").status_code, 404)

    def test_conflict_resolution_updates_operation_and_audits_atomically(self):
        self.link.profile = "OWNER"
        self.link.principal = True
        self.link.permissions = [PermissionCode.RANCH_READ.value, PermissionCode.CORRECTION_RESOLVE.value]
        self.link.save(update_fields=["profile", "principal", "permissions"])
        conflict = self.make_operation(kind="WEIGHT_UPDATE", base_version=1, resource_id=uuid4(), status="CONFLICT",
            payload={"weight": 12})
        conflict.response_data["conflict"] = {"current_version": 2, "base_version": 1,
            "conflicting_fields": ["weight"], "current_values": {"weight": 11},
            "proposed_values": {"weight": 12}, "reason": "OVERLAPPING_FIELDS"}
        conflict.save(update_fields=["response_data"])
        response = self.client.post(f"/api/v1/sync/conflicts/{conflict.operation_id}/resolve/",
            {"action": "ACCEPT_PROPOSED", "reason": "La propuesta fue revisada"}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        conflict.refresh_from_db()
        self.assertEqual((conflict.status, conflict.resource_version), ("CONFIRMED", 3))
        self.assertEqual(Auditoria.objects.filter(operation=conflict, action="RESOLVE", actor=self.user).count(), 1)

    def test_authorization_is_capped_at_seven_days_and_session_expiry(self):
        auth = self.issue_authorization()
        self.assertLessEqual(auth.expires_at, auth.issued_at + timedelta(days=7))
        short_session, short_token = self.make_session(self.user, timezone.now()+timedelta(days=2))
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {short_token}")
        response = self.client.post("/api/v1/sync/authorization/", {"device_id": str(short_session.device_id),
            "ranch_ids": [str(self.ranch.pk)], "sections": ["INVENTORY"]}, format="json")
        self.assertEqual(response.status_code, 201, response.data)
        capped = AutorizacionOffline.objects.get(pk=response.data["data"]["id"])
        self.assertEqual(capped.expires_at, short_session.absolute_expires_at)
        self.assertEqual(capped.user_id, self.user.pk)
        self.assertEqual(capped.session_id, short_session.pk)
        self.assertEqual(capped.device_id, short_session.device_id)

    def test_authorization_expiration_does_not_change_when_new_session_is_issued(self):
        auth = self.issue_authorization()
        original = auth.expires_at
        self.make_session(self.user)
        auth.refresh_from_db()
        self.assertEqual(auth.expires_at, original)

    def test_invalid_or_foreign_session_is_not_authorized(self):
        _, token = self.make_session(self.other)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {token}")
        self.assertNotEqual(self.client.post("/api/v1/sync/authorization/", {"ranch_ids": [str(self.ranch.pk)]}, format="json").status_code, 201)

    def test_operation_receipt_is_durable_idempotent_audited_and_private(self):
        auth = self.issue_authorization()
        data = self.payload(auth)
        data["resource_id"] = str(uuid4())
        response = self.client.post("/api/v1/sync/operations/", data, format="json")
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(response.data["data"]["status"], "UNDER_REVIEW")
        operation_id = data["operation_id"]
        self.assertEqual(Operacion.objects.filter(author=self.user, operation_id=operation_id).count(), 1)
        self.assertEqual(Auditoria.objects.filter(actor=self.user, resource_id=Operacion.objects.get(operation_id=operation_id).pk).count(), 1)
        audit = Auditoria.objects.get(actor=self.user, resource_id=Operacion.objects.get(operation_id=operation_id).pk)
        self.assertNotIn("motivo", str(audit.changes))
        self.assertNotIn(data["payload"]["motivo"], str(audit.changes))
        for allowed in ("operation_id", "authorization_id", "kind", "ranch_id", "resource_id",
                        "fecha_efectiva", "status", "review_reasons"):
            self.assertIn(allowed, str(audit.changes))
        retry = self.client.post("/api/v1/sync/operations/", data, format="json")
        self.assertEqual(retry.status_code, 200)
        self.assertEqual(retry.data["data"], response.data["data"])
        self.assertEqual(Auditoria.objects.filter(actor=self.user, resource_id=Operacion.objects.get(operation_id=operation_id).pk).count(), 1)
        receipt = self.client.get(f"/api/v1/sync/operations/{operation_id}/")
        self.assertEqual(receipt.status_code, 200)
        self.client.credentials(HTTP_AUTHORIZATION=f"Bearer {self.make_session(self.other)[1]}")
        self.assertEqual(self.client.get(f"/api/v1/sync/operations/{operation_id}/").status_code, 404)
        self.assertEqual(self.client.get(f"/api/v1/sync/operations/{uuid4()}/").status_code, 404)

    def test_changed_payload_conflicts_without_changing_saved_receipt(self):
        auth = self.issue_authorization()
        data = self.payload(auth)
        first = self.client.post("/api/v1/sync/operations/", data, format="json")
        altered = {**data, "payload": {"motivo": "different"}}
        operation = Operacion.objects.get(author=self.user, operation_id=data["operation_id"])
        fingerprint_before, status_before, response_before = operation.normalized_fingerprint, operation.status, operation.response_data
        conflict = self.client.post("/api/v1/sync/operations/", altered, format="json")
        self.assertEqual(first.status_code, 202)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(Operacion.objects.filter(author=self.user, operation_id=data["operation_id"]).count(), 1)
        operation.refresh_from_db()
        self.assertEqual(operation.normalized_fingerprint, fingerprint_before)
        self.assertEqual(operation.status, status_before)
        self.assertEqual(operation.response_data, response_before)

    def test_clock_discrepancy_requires_review_and_post_cutoff_is_rejected(self):
        auth = self.issue_authorization()
        data = self.payload(auth)
        data["capture_context"]["declared_at"] = (timezone.now()+timedelta(minutes=8)).isoformat()
        response = self.client.post("/api/v1/sync/operations/", data, format="json")
        self.assertEqual(response.status_code, 202)
        auth.expires_at = timezone.now()-timedelta(minutes=1)
        auth.save(update_fields=["expires_at"])
        late = self.payload(auth)
        estimate = auth.server_reference_at + timedelta(days=1)
        late["capture_context"]["server_reference_at"] = estimate.isoformat()
        late["capture_context"]["declared_at"] = estimate.isoformat()
        late["capture_context"]["monotonic_elapsed_ms"] = 24 * 60 * 60 * 1000
        self.assertEqual(self.client.post("/api/v1/sync/operations/", late, format="json").status_code, 403)

    def test_audit_failure_rolls_back_operation_record(self):
        auth = self.issue_authorization()
        data = self.payload(auth)
        with patch("apps.synchronization.views.registrar_auditoria", side_effect=RuntimeError("audit failure")):
            with self.assertRaises(RuntimeError):
                self.client.post("/api/v1/sync/operations/", data, format="json")
        self.assertFalse(Operacion.objects.filter(author=self.user, operation_id=data["operation_id"]).exists())

    def test_strict_unknown_fields_bad_json_shape_and_batch_limit(self):
        bad_auth = {"device_id": str(self.session.device_id), "ranch_ids": [str(self.ranch.pk)],
            "sections": ["INVENTORY"], "admin": True}
        self.assertEqual(self.client.post("/api/v1/sync/authorization/", bad_auth, format="json").status_code, 400)
        self.assertEqual(self.client.post("/api/v1/sync/authorization/", ["not", "object"], format="json").status_code, 400)
        too_many = {"device_id": str(self.session.device_id), "ranch_ids": [str(uuid4()) for _ in range(51)],
            "sections": ["INVENTORY"]}
        self.assertEqual(self.client.post("/api/v1/sync/authorization/", too_many, format="json").status_code, 400)
        auth = self.issue_authorization()
        data = self.payload(auth)
        data["unexpected"] = "no"
        self.assertEqual(self.client.post("/api/v1/sync/operations/", data, format="json").status_code, 400)
        data = self.payload(auth)
        data["base_version"] = -1
        self.assertEqual(self.client.post("/api/v1/sync/operations/", data, format="json").status_code, 400)

    def test_integrity_error_race_replays_existing_receipt_or_conflicts(self):
        auth = self.issue_authorization()
        data = self.payload(auth)
        first = self.client.post("/api/v1/sync/operations/", data, format="json")
        self.assertEqual(first.status_code, 202)
        from django.db import IntegrityError
        with patch("apps.synchronization.views.Operacion.objects.select_for_update") as locked_query, \
             patch("apps.synchronization.views.Operacion.objects.create", side_effect=IntegrityError("race")) as create:
            locked_query.return_value.filter.return_value.first.return_value = None
            replay = self.client.post("/api/v1/sync/operations/", data, format="json")
        create.assert_called_once()
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.data["data"], first.data["data"])

    def test_capture_before_vinculo_revocation_enters_review_and_requires_snapshot_permission(self):
        auth = self.issue_authorization()
        denied_auth = self.issue_authorization()
        data = self.payload(auth)
        estimated = auth.server_reference_at + timedelta(seconds=20)
        cutoff = auth.server_reference_at + timedelta(seconds=10)
        data["capture_context"].update({"server_reference_at": auth.server_reference_at.isoformat(),
            "monotonic_elapsed_ms": 20_000, "declared_at": (estimated + timedelta(seconds=20)).isoformat()})
        self.link.status = "REVOKED"
        self.link.valid_until = cutoff
        self.link.save(update_fields=["status", "valid_until"])
        response = self.client.post("/api/v1/sync/operations/", data, format="json")
        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(response.data["data"]["status"], "UNDER_REVIEW")
        self.assertTrue(response.data["data"]["restricted_channel"])
        self.assertNotIn("review_data", response.data["data"])

        denied_auth.effective_permissions[str(self.ranch.pk)] = [PermissionCode.RANCH_READ.value]
        denied_auth.save(update_fields=["effective_permissions"])
        denied_data = self.payload(denied_auth)
        self.assertEqual(self.client.post("/api/v1/sync/operations/", denied_data, format="json").status_code, 403)

    def test_restricted_delivery_before_revocation_is_durable_and_returns_only_purge_receipt(self):
        auth = self.issue_authorization()
        cutoff = auth.server_reference_at + timedelta(seconds=10)
        auth.revoked_at = cutoff
        auth.save(update_fields=["revoked_at"])
        data = self.payload(auth)
        estimated = auth.server_reference_at + timedelta(seconds=5)
        data["capture_context"].update({"server_reference_at": auth.server_reference_at.isoformat(),
            "monotonic_elapsed_ms": 5_000, "declared_at": estimated.isoformat()})

        response = self.client.post("/api/v1/sync/operations/", data, format="json")

        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(set(response.data["data"]), {
            "operation_id", "status", "received_at", "purge_local_copy", "restricted_channel"})
        self.assertEqual(response.data["data"]["status"], "UNDER_REVIEW")
        self.assertTrue(response.data["data"]["purge_local_copy"])
        self.assertTrue(response.data["data"]["restricted_channel"])
        self.assertNotIn(str(self.ranch.pk), str(response.data))
        self.assertNotIn("resource_id", response.data["data"])
        stored = Operacion.objects.get(author=self.user, operation_id=data["operation_id"])
        self.assertEqual(stored.status, "UNDER_REVIEW")
        audit = Auditoria.objects.get(operation=stored, action="CREATE")
        self.assertIn("restricted_channel", str(audit.changes))
        self.assertIn("purge_local_copy_after_durable_receipt", str(audit.changes))
        receipt = self.client.get(f"/api/v1/sync/operations/{data['operation_id']}/")
        self.assertEqual(receipt.status_code, 200)
        self.assertTrue(receipt.data["data"]["purge_local_copy"])
        self.assertNotIn("review_data", receipt.data["data"])

    def test_restricted_delivery_after_revocation_is_denied(self):
        auth = self.issue_authorization()
        auth.revoked_at = auth.server_reference_at + timedelta(seconds=5)
        auth.save(update_fields=["revoked_at"])
        data = self.payload(auth)
        estimated = auth.server_reference_at + timedelta(seconds=10)
        data["capture_context"].update({"server_reference_at": auth.server_reference_at.isoformat(),
            "monotonic_elapsed_ms": 10_000, "declared_at": estimated.isoformat()})

        response = self.client.post("/api/v1/sync/operations/", data, format="json")

        self.assertEqual(response.status_code, 403, response.data)
        self.assertFalse(Operacion.objects.filter(author=self.user, operation_id=data["operation_id"]).exists())

    def test_restricted_delivery_with_uncertainty_crossing_revocation_is_quarantined(self):
        auth = self.issue_authorization()
        auth.revoked_at = auth.server_reference_at + timedelta(seconds=5)
        auth.save(update_fields=["revoked_at"])
        data = self.payload(auth)
        estimated = auth.server_reference_at + timedelta(seconds=4)
        declared = auth.server_reference_at + timedelta(seconds=7)
        data["capture_context"].update({"server_reference_at": auth.server_reference_at.isoformat(),
            "monotonic_elapsed_ms": 4_000, "declared_at": declared.isoformat()})

        response = self.client.post("/api/v1/sync/operations/", data, format="json")

        self.assertEqual(response.status_code, 202, response.data)
        self.assertEqual(response.data["data"]["status"], "UNDER_REVIEW")
        self.assertTrue(response.data["data"]["purge_local_copy"])
        self.assertNotIn("review_data", response.data["data"])
        self.assertNotIn("ranch_id", str(response.data))
        self.assertEqual(Operacion.objects.get(operation_id=data["operation_id"]).status, "UNDER_REVIEW")

    def test_global_security_suspension_requires_support_for_sync_delivery(self):
        auth = self.issue_authorization()
        data = self.payload(auth)
        self.user.status = "SUSPENDED"
        self.user.is_active = False
        self.user.save(update_fields=["status", "is_active"])

        response = self.client.post("/api/v1/sync/operations/", data, format="json")

        self.assertEqual(response.status_code, 403, response.data)
        self.assertEqual(response.data["error"]["code"], "GLOBAL_SUSPENSION_REQUIRES_SUPPORT")
        self.assertFalse(Operacion.objects.filter(author=self.user, operation_id=data["operation_id"]).exists())

    def test_datetime_extremes_return_field_validation_error(self):
        auth = self.issue_authorization()
        for extreme in (datetime.max.replace(tzinfo=dt_timezone.utc), datetime.min.replace(tzinfo=dt_timezone.utc)):
            with self.subTest(extreme=extreme):
                data = self.payload(auth)
                data["capture_context"]["declared_at"] = extreme.isoformat()
                response = self.client.post("/api/v1/sync/operations/", data, format="json")
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("declared_at", str(response.data))

    def test_sync_receipt_hides_online_operation_without_offline_authorization(self):
        operation_id = uuid4()
        online = Operacion.objects.create(author=self.user, operation_id=operation_id, device_id=None,
            ranch=self.ranch, kind="ONLINE_TEST", normalized_fingerprint=fingerprint_payload({"online": True}),
            status="CONFIRMED", received_at=timezone.now(), response_data={"status": "CONFIRMED"})
        response = self.client.get(f"/api/v1/sync/operations/{operation_id}/")
        self.assertEqual(response.status_code, 404)
        self.assertIsNone(online.offline_authorization_id)

    def test_batch_eight_of_ten_reuses_existing_receipts_and_processes_only_two(self):
        auth = self.issue_authorization()
        first_eight = [self.payload(auth) for _ in range(8)]
        for item in first_eight:
            self.assertEqual(self.client.post("/api/v1/sync/operations/", item, format="json").status_code, 202)
        batch_items = first_eight + [self.payload(auth) for _ in range(2)]
        before = Operacion.objects.filter(author=self.user).count()
        response = self.client.post("/api/v1/sync/batches/", {"batch_id": str(uuid4()), "operations": batch_items}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"]["total"], 10)
        self.assertEqual(response.data["data"]["under_review"], 10)
        self.assertFalse(response.data["data"]["is_complete"])
        self.assertEqual(Operacion.objects.filter(author=self.user).count(), before + 2)

    def test_batch_partial_status_counts_include_evidence_and_rejected_units(self):
        auth = self.issue_authorization()
        pending = self.payload(auth, pending_evidence=True)
        rejected = self.payload(auth, kind="TREATMENT_BATCH_CREATE", payload={"treatment": "x"})
        review = self.payload(auth)
        confirmed = self.payload(auth)
        self.assertEqual(self.client.post("/api/v1/sync/operations/", confirmed, format="json").status_code, 202)
        stored = Operacion.objects.get(author=self.user, operation_id=confirmed["operation_id"])
        stored.status = "CONFIRMED"
        stored.response_data["status"] = "CONFIRMED"
        stored.save(update_fields=["status", "response_data"])
        response = self.client.post("/api/v1/sync/batches/", {"operations": [review, pending, rejected, confirmed]}, format="json")
        self.assertEqual(response.status_code, 200, response.data)
        data = response.data["data"]
        self.assertFalse(data["is_complete"])
        self.assertEqual(data["status"], "PARTIAL")
        self.assertEqual((data["total"], data["confirmed"], data["under_review"], data["evidence_pending"], data["rejected"]), (4, 1, 1, 1, 1))
        saved_pending = Operacion.objects.get(author=self.user, operation_id=pending["operation_id"])
        self.assertEqual(saved_pending.pending_evidence, ["UNSPECIFIED"])
        self.assertEqual(data["results"][1]["review_data"]["missing_evidence"], ["UNSPECIFIED"])

    def test_birth_is_an_indivisible_unit_and_treatment_members_are_explicit(self):
        self.link.permissions += [PermissionCode.HEALTH_CAPTURE.value, PermissionCode.BIRTH_CAPTURE.value]
        self.link.save(update_fields=["permissions"])
        auth = self.issue_authorization()
        birth = self.payload(auth, kind="BIRTH_CREATE", payload={"crias": [
            {"client_ref": "lamb-1"}, {"folio": "missing-ref"}]})
        rejected = self.client.post("/api/v1/sync/operations/", birth, format="json")
        self.assertEqual(rejected.status_code, 400)
        self.assertEqual(Operacion.objects.get(author=self.user, operation_id=birth["operation_id"]).status, "REJECTED")
        self.assertEqual(Operacion.objects.filter(author=self.user, operation_id=birth["operation_id"]).count(), 1)

        auth = self.issue_authorization()
        included, excluded = uuid4(), uuid4()
        treatment = self.payload(auth, kind="TREATMENT_BATCH_CREATE", payload={
            "animal_ids": [str(included)], "excluded_animal_ids": [str(excluded)], "treatment": "topical"})
        response = self.client.post("/api/v1/sync/operations/", treatment, format="json")
        self.assertEqual(response.status_code, 202, response.data)
        members = response.data["data"]["review_data"]["members"]
        self.assertEqual([member["animal_id"] for member in members], [str(included), str(excluded)])
        self.assertEqual([member["result"] for member in members], ["INCLUDED", "EXCLUDED"])
        self.assertFalse(any(member["applied"] for member in members))

    def test_pending_summary_is_author_and_current_ranch_permission_scoped(self):
        auth = self.issue_authorization()
        first = self.payload(auth)
        self.client.post("/api/v1/sync/operations/", first, format="json")
        second_ranch = Ranch.objects.create(name="Private", country="México", state="Jalisco", municipality="QA",
            locality="Private", descriptive_location="QA", official_owner=self.other,
            created_by=self.other, created_by_type="USER", updated_by=self.other)
        Operacion.objects.create(operation_id=uuid4(), author=self.user, ranch=second_ranch, kind="WEIGHT_CREATE",
            normalized_fingerprint=fingerprint_payload({"x": 1}), status="UNDER_REVIEW", received_at=timezone.now(),
            response_data={"status": "UNDER_REVIEW"})
        own_other_user = Operacion.objects.create(operation_id=uuid4(), author=self.other, ranch=self.ranch, kind="WEIGHT_CREATE",
            normalized_fingerprint=fingerprint_payload({"x": 2}), status="UNDER_REVIEW", received_at=timezone.now(),
            response_data={"status": "UNDER_REVIEW"})
        response = self.client.get("/api/v1/sync/pending/")
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual(response.data["data"], [{"ranch_id": str(self.ranch.pk), "count": 1}])
        self.assertTrue(own_other_user)
