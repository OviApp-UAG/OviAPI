from datetime import datetime, timedelta, timezone as dt_timezone
from uuid import uuid4
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.test import override_settings
from django.test import RequestFactory, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient, APITestCase

from apps.accounts.access_policy import PermissionCode, Scope, ScopeKind, evaluate_access
from apps.accounts.models import SesionDispositivo
from apps.accounts.services import ACCESS_TTL, SESSION_TTL, _issue_session_tokens
from apps.accounts.session_adapters import acting_session_for_sensitive_policy
from apps.auditing.models import Auditoria
from apps.core.models import Ranch, Vinculo
from .models import AutorizacionOffline, Operacion
from .services import fingerprint_payload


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
        from apps.core.test_integrated_domains import seed_animal
        self.animal, self.stay = seed_animal(self.other, self.ranch)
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
            "kind": "ISOLATION_CREATE", "resource_id": str(self.animal.pk), "base_version": None, "fecha_efectiva": instant.date().isoformat(),
            "capture_context": {"declared_at": instant.isoformat(), "server_reference_at": auth.server_reference_at.isoformat(),
                "monotonic_elapsed_ms": 0, "boot_context_id": str(uuid4()), "time_confidence": "CONTRASTABLE"},
            "payload": {"fecha_efectiva": instant.date().isoformat(), "motivo": "Synthetic QA isolation", "responsable_id": str(self.user.public_id)}}
        payload.update(overrides)
        return payload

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
        self.assertEqual(retry.status_code, 202)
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
        altered = {**data, "payload": {**data["payload"], "motivo": "Different valid reason"}}
        operation = Operacion.objects.get(author=self.user, operation_id=data["operation_id"])
        fingerprint_before, status_before, response_before = operation.normalized_fingerprint, operation.status, operation.response_data
        conflict = self.client.post("/api/v1/sync/operations/", altered, format="json")
        self.assertEqual(first.status_code, 202)
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['error']['code'], 'IDEMPOTENCY_CONFLICT')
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
        late["capture_context"]["server_reference_at"] = auth.server_reference_at.isoformat()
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
        self.assertEqual(replay.status_code, 202)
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
        self.assertEqual(Operacion.objects.get(operation_id=data["operation_id"]).temporal_review_reason,
                         "PERMISSION_CUTOFF_CROSSED")
        self.assertNotIn("review_data", response.data["data"])
        self.assertEqual(Operacion.objects.get(operation_id=data["operation_id"]).response_data["review_data"]["payload"], data["payload"])

        denied_auth.effective_permissions[str(self.ranch.pk)] = [PermissionCode.RANCH_READ.value]
        denied_auth.save(update_fields=["effective_permissions"])
        denied_data = self.payload(denied_auth)
        self.assertEqual(self.client.post("/api/v1/sync/operations/", denied_data, format="json").status_code, 403)

    def test_datetime_extremes_return_field_validation_error(self):
        auth = self.issue_authorization()
        for extreme in (datetime.max.replace(tzinfo=dt_timezone.utc), datetime.min.replace(tzinfo=dt_timezone.utc)):
            with self.subTest(extreme=extreme):
                data = self.payload(auth)
                data["capture_context"]["declared_at"] = extreme.isoformat()
                response = self.client.post("/api/v1/sync/operations/", data, format="json")
                self.assertEqual(response.status_code, 400, response.data)
                self.assertIn("declared_at", str(response.data))

    def test_sync_receipt_returns_only_minimal_metadata_for_own_online_operation(self):
        operation_id = uuid4()
        online = Operacion.objects.create(author=self.user, operation_id=operation_id, device_id=None,
            ranch=self.ranch, kind="ONLINE_TEST", normalized_fingerprint=fingerprint_payload({"online": True}),
            status="CONFIRMED", received_at=timezone.now(), response_data={"status": "CONFIRMED"})
        response = self.client.get(f"/api/v1/sync/operations/{operation_id}/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.data['data']['status'], 'CONFIRMED')
        self.assertIsNone(response.data['data']['resource_id'])
        self.assertIsNone(online.offline_authorization_id)

    def test_every_receipt_route_redacts_private_data_after_revocation(self):
        data = self.payload(self.issue_authorization())
        first = self.client.post('/api/v1/sync/operations/', data, format='json')
        self.assertEqual(first.status_code, 202, first.data)
        self.link.status, self.link.valid_until = 'REVOKED', timezone.now()
        self.link.save(update_fields=['status', 'valid_until'])
        replay = self.client.post('/api/v1/sync/operations/', data, format='json')
        lookup = self.client.get(f"/api/v1/sync/operations/{data['operation_id']}/")
        self.assertEqual(lookup.data['data'], replay.data['data'])
        self.assertEqual(first.data['data']['status'], replay.data['data']['status'])
        self.assertTrue(replay.data['data']['purge_local_copy'])
        for response in (first, replay, lookup):
            self.assertNotIn('review_data', response.data['data'])
            self.assertNotIn(str(self.animal.pk), str(response.data))
            self.assertNotIn(str(self.ranch.pk), str(response.data))
        self.assertEqual(replay.status_code, 202)
        self.assertEqual(lookup.status_code, 200)
        saved = Operacion.objects.get(operation_id=data['operation_id'])
        self.assertEqual(saved.response_data['review_data']['payload'], data['payload'])

    def test_pending_capture_survives_new_login_on_same_account_and_device(self):
        auth = self.issue_authorization()
        data = self.payload(auth)
        SesionDispositivo.objects.filter(pk=self.session.pk).update(status='REVOKED', revoked_at=timezone.now())
        replacement, access = self.make_session(self.user)
        SesionDispositivo.objects.filter(pk=replacement.pk).update(device_id=self.session.device_id)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        response = self.client.post('/api/v1/sync/operations/', data, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        auth.refresh_from_db()
        self.assertEqual(auth.session_id, self.session.pk)

    def test_new_login_on_other_device_cannot_deliver_historical_authorization(self):
        data = self.payload(self.issue_authorization())
        _, access = self.make_session(self.user)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        self.assertEqual(self.client.post('/api/v1/sync/operations/', data, format='json').status_code, 403)

    def test_pre_reduction_capture_is_reviewed_without_restoring_write_permission(self):
        auth = self.issue_authorization()
        data = self.payload(auth)
        self.link.permissions = [PermissionCode.RANCH_READ.value]
        self.link.access_revision += 1
        self.link.save(update_fields=['permissions', 'access_revision', 'updated_at'])
        response = self.client.post('/api/v1/sync/operations/', data, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        replacement = self.client.post('/api/v1/sync/authorization/', {
            'device_id': str(self.session.device_id), 'ranch_ids': [str(self.ranch.pk)],
            'sections': ['INVENTORY']}, format='json')
        self.assertEqual(replacement.status_code, 201, replacement.data)
        self.assertNotIn(PermissionCode.ISOLATION_CAPTURE.value,
                         replacement.data['data']['effective_permissions'][str(self.ranch.pk)])

    def test_known_capture_after_permission_reduction_is_denied(self):
        auth = self.issue_authorization()
        self.link.permissions = [PermissionCode.RANCH_READ.value]
        self.link.access_revision += 1
        self.link.save(update_fields=['permissions', 'access_revision', 'updated_at'])
        data = self.payload(auth)
        estimate = auth.server_reference_at + timedelta(seconds=60)
        data['capture_context'].update(declared_at=estimate.isoformat(), monotonic_elapsed_ms=60_000)
        self.assertEqual(self.client.post('/api/v1/sync/operations/', data, format='json').status_code, 403)
        self.assertEqual(Operacion.objects.get(operation_id=data['operation_id']).status, 'REJECTED')

    def test_unknown_capture_time_stays_null_and_enters_review(self):
        data = self.payload(self.issue_authorization(), capture_context={
            'declared_at': None, 'server_reference_at': None, 'monotonic_elapsed_ms': None,
            'boot_context_id': None, 'time_confidence': None})
        response = self.client.post('/api/v1/sync/operations/', data, format='json')
        self.assertEqual(response.status_code, 202, response.data)
        saved = Operacion.objects.get(operation_id=data['operation_id'])
        self.assertIsNone(saved.declared_client_at)
        self.assertIsNone(saved.monotonic_elapsed_ms)

    def test_invalid_payloads_do_not_create_receipts(self):
        auth = self.issue_authorization()
        for changes in ({}, {'fecha_efectiva': '2000-01-01'}, {'responsable_id': str(uuid4())},
                        {'operation_id': str(uuid4())}, {'motivo': 'short'}, {'ranch_id': str(self.ranch.pk)}):
            data = self.payload(auth)
            data['payload'] = {**data['payload'], **changes} if changes else {}
            with self.subTest(changes=changes):
                response = self.client.post('/api/v1/sync/operations/', data, format='json')
                self.assertEqual(response.status_code, 400, response.data)
                self.assertFalse(Operacion.objects.filter(operation_id=data['operation_id']).exists())

    def test_foreign_animal_cannot_be_received_in_authorized_ranch(self):
        from apps.core.test_integrated_domains import seed_owner, seed_animal
        owner, ranch = seed_owner()
        animal, _ = seed_animal(owner, ranch)
        data = self.payload(self.issue_authorization(), resource_id=str(animal.pk))
        self.assertEqual(self.client.post('/api/v1/sync/operations/', data, format='json').status_code, 404)
        self.assertFalse(Operacion.objects.filter(operation_id=data['operation_id']).exists())

    def test_unknown_sections_are_rejected_and_unselected_capture_grants_are_excluded(self):
        body = {'device_id': str(self.session.device_id), 'ranch_ids': [str(self.ranch.pk)],
                'sections': ['UNKNOWN']}
        self.assertEqual(self.client.post('/api/v1/sync/authorization/', body, format='json').status_code, 400)
        body['sections'] = ['FINANCE']
        response = self.client.post('/api/v1/sync/authorization/', body, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        self.assertNotIn(PermissionCode.ISOLATION_CAPTURE.value,
                         response.data['data']['effective_permissions'][str(self.ranch.pk)])

    def test_each_registered_kind_accepts_valid_schema_and_rejects_empty_payload(self):
        from apps.health.models import HealthProduct
        from .inputs import KIND_PERMISSION
        self.link.permissions = list({permission.value for permission in KIND_PERMISSION.values()})
        self.link.save(update_fields=['permissions'])
        Vinculo.objects.create(user=self.other, scope_type='RANCH', ranch=self.ranch,
            profile='OWNER', permissions=[], valid_from=self.now-timedelta(days=1))
        product = HealthProduct.objects.create(name='QA synthetic', kind='MEDICATION', unit='mL')
        response = self.client.post('/api/v1/sync/authorization/', {
            'device_id': str(self.session.device_id), 'ranch_ids': [str(self.ranch.pk)],
            'sections': ['INVENTORY', 'HEALTH', 'BIRTHS']}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        auth = AutorizacionOffline.objects.get(pk=response.data['data']['id'])
        common = {'fecha_efectiva': self.now.date().isoformat(), 'responsable_id': str(self.user.public_id)}
        payloads = {
            'WEIGHT_CREATE': {**common, 'peso_kg': 22.5},
            'ISOLATION_CREATE': {**common, 'motivo': 'Synthetic isolation reason'},
            'REINTEGRATION_CREATE': {**common, 'motivo': 'Synthetic recovery reason'},
            'TREATMENT_CREATE': {**common, 'producto_id': str(product.identity), 'producto_version': 1,
                'cantidad': 1.5, 'unidad': 'mL', 'via': 'Oral', 'motivo': 'Synthetic clinical reason'},
            'BIRTH_CREATE': {**common, 'madre_id': str(self.animal.pk),
                'motivo_sin_gestacion': 'Synthetic historic birth', 'crias': [{
                    'client_ref': str(uuid4()), 'folio': 'QA-LAMB', 'condicion_nacimiento': 'LIVE',
                    'sexo': 'FEMALE', 'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO',
                    'padre': {'tipo': 'UNKNOWN', 'certeza': 'DECLARED',
                              'motivo': 'Synthetic unknown parent'}}]},
            'ANIMAL_CREATE': {'fecha_ingreso': self.now.date().isoformat(), 'propietario_id': str(self.other.public_id),
                'motivo_ingreso': 'PURCHASE', 'folio': 'QA-NEW', 'sexo': 'FEMALE',
                'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO'},
        }
        for kind, payload in payloads.items():
            with self.subTest(kind=kind):
                data = self.payload(auth, kind=kind, payload=payload,
                    resource_id=None if kind == 'ANIMAL_CREATE' else str(self.animal.pk))
                response = self.client.post('/api/v1/sync/operations/', data, format='json')
                self.assertEqual(response.status_code, 202, response.data)
                data.update(operation_id=str(uuid4()), payload={})
                response = self.client.post('/api/v1/sync/operations/', data, format='json')
                self.assertEqual(response.status_code, 400, response.data)
                self.assertFalse(Operacion.objects.filter(operation_id=data['operation_id']).exists())

    def test_known_capture_after_original_session_revocation_is_denied_on_new_login(self):
        auth = self.issue_authorization()
        data = self.payload(auth)
        cutoff = auth.server_reference_at + timedelta(seconds=10)
        SesionDispositivo.objects.filter(pk=self.session.pk).update(status='REVOKED', revoked_at=cutoff)
        replacement, access = self.make_session(self.user)
        SesionDispositivo.objects.filter(pk=replacement.pk).update(device_id=self.session.device_id)
        self.client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
        data['capture_context'].update(declared_at=(cutoff+timedelta(seconds=50)).isoformat(),
                                       monotonic_elapsed_ms=60_000)
        self.assertEqual(self.client.post('/api/v1/sync/operations/', data, format='json').status_code, 403)

    def test_legacy_authorization_still_honors_known_membership_cutoff(self):
        auth = self.issue_authorization()
        auth.context_snapshot = {}
        auth.save(update_fields=['context_snapshot'])
        cutoff = auth.server_reference_at + timedelta(seconds=10)
        self.link.status, self.link.valid_until = 'REVOKED', cutoff
        self.link.save(update_fields=['status', 'valid_until'])
        data = self.payload(auth)
        data['capture_context'].update(declared_at=(cutoff+timedelta(seconds=50)).isoformat(),
                                       monotonic_elapsed_ms=60_000)
        self.assertEqual(self.client.post('/api/v1/sync/operations/', data, format='json').status_code, 403)

    def test_naive_timestamps_and_non_integer_monotonic_values_are_invalid(self):
        auth = self.issue_authorization()
        for field, value in (('declared_at', '2026-11-30T12:00:00'),
                             ('server_reference_at', '2026-11-30T12:00:00'),
                             ('monotonic_elapsed_ms', True), ('monotonic_elapsed_ms', '0')):
            with self.subTest(field=field, value=value):
                data = self.payload(auth)
                data['capture_context'][field] = value
                self.assertEqual(self.client.post('/api/v1/sync/operations/', data, format='json').status_code, 400)

    def test_online_result_is_recovered_through_sync_without_duplicate_fact(self):
        from apps.animals.domain_models import AnimalFact
        data = self.payload(self.issue_authorization())
        effective_day = timezone.localdate().isoformat()
        data['fecha_efectiva'] = effective_day
        data['payload']['fecha_efectiva'] = effective_day
        path = f'/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/isolations/'
        first = self.client.post(path, {'operation_id': data['operation_id'], **data['payload']}, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        sync = self.client.post('/api/v1/sync/operations/', data, format='json')
        self.assertEqual(sync.status_code, 201, sync.data)
        self.assertEqual(sync.data['data']['status'], 'CONFIRMED')
        self.assertEqual(sync.data['data']['operation_id'], data['operation_id'])
        lookup = self.client.get(f"/api/v1/sync/operations/{data['operation_id']}/")
        self.assertEqual(lookup.data['data'], sync.data['data'])
        self.assertEqual(AnimalFact.objects.filter(animal=self.animal, kind='ISOLATION').count(), 1)
        self.assertEqual(Operacion.objects.filter(author=self.user, operation_id=data['operation_id']).count(), 1)
        data['payload']['motivo'] = 'Changed synthetic business content'
        conflict = self.client.post('/api/v1/sync/operations/', data, format='json')
        self.assertEqual(conflict.status_code, 409)
        self.assertEqual(conflict.data['error']['code'], 'IDEMPOTENCY_CONFLICT')

    def test_online_retry_of_pending_sync_receipt_does_not_apply_business_fact(self):
        from apps.animals.domain_models import AnimalFact
        data = self.payload(self.issue_authorization())
        first = self.client.post('/api/v1/sync/operations/', data, format='json')
        self.assertEqual(first.status_code, 202, first.data)
        path = f'/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/isolations/'
        retry = self.client.post(path, {'operation_id': data['operation_id'], **data['payload']}, format='json')
        self.assertEqual(retry.status_code, 202, retry.data)
        self.assertEqual(retry.data['meta']['receipt'], first.data['data'])
        self.assertNotIn('review_data', retry.data['data'])
        self.assertFalse(AnimalFact.objects.filter(animal=self.animal, kind='ISOLATION').exists())

    def test_retry_keeps_identity_when_only_delivery_authorization_changes(self):
        auth = self.issue_authorization()
        data = self.payload(auth)
        first = self.client.post('/api/v1/sync/operations/', data, format='json')
        replacement = self.issue_authorization()
        data['authorization_id'] = str(replacement.pk)
        data['capture_context']['boot_context_id'] = str(uuid4())
        replay = self.client.post('/api/v1/sync/operations/', data, format='json')
        self.assertEqual(replay.status_code, first.status_code, replay.data)
        self.assertEqual(replay.data['data'], first.data['data'])

    def test_legacy_sync_envelope_replays_through_online_route(self):
        data = self.payload(self.issue_authorization())
        first = self.client.post('/api/v1/sync/operations/', data, format='json')
        op = Operacion.objects.get(operation_id=data['operation_id'])
        op.kind, op.normalized_fingerprint = data['kind'], fingerprint_payload(data)
        op.save(update_fields=['kind', 'normalized_fingerprint'])
        path = f'/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/isolations/'
        replay = self.client.post(path, {'operation_id': data['operation_id'], **data['payload']}, format='json')
        self.assertEqual(replay.status_code, 202, replay.data)
        self.assertEqual(replay.data['meta']['receipt'], first.data['data'])

    def birth_delivery(self):
        from apps.animals.domain_models import AnimalCatalogValue
        self.link.permissions = [PermissionCode.BIRTH_CAPTURE.value]
        self.link.save(update_fields=['permissions'])
        for kind, code in [('BREED', 'PELIBUEY'), ('COLOR', 'BLANCO')]:
            AnimalCatalogValue.objects.get_or_create(kind=kind, code=code, version='1.0', defaults={'label': code})
        issued = self.client.post('/api/v1/sync/authorization/', {
            'device_id': str(self.session.device_id), 'ranch_ids': [str(self.ranch.pk)],
            'sections': ['BIRTHS']}, format='json')
        self.assertEqual(issued.status_code, 201, issued.data)
        auth = AutorizacionOffline.objects.get(pk=issued.data['data']['id'])
        return self.payload(auth, kind='BIRTH_CREATE', payload={
            'madre_id': str(self.animal.pk), 'fecha_efectiva': self.now.date().isoformat(),
            'responsable_id': str(self.user.public_id), 'motivo_sin_gestacion': 'Synthetic historic birth',
            'crias': [{'client_ref': str(uuid4()), 'folio': 'QA-CROSS-BIRTH', 'sexo': 'FEMALE',
                'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO', 'condicion_nacimiento': 'LIVE',
                'peso_nacimiento_kg': 3.5,
                'padre': {'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Synthetic unknown father'}}]})

    def test_online_birth_and_legacy_birth_recover_same_receipt_through_sync(self):
        from apps.core.models import Parto
        from apps.reproduction.births import birth_payload
        from apps.reproduction.services import _normalized_birth_payload
        from .idempotency import parsed_payload
        data = self.birth_delivery()
        effective_day = timezone.localdate().isoformat()
        data['fecha_efectiva'] = effective_day
        data['payload']['fecha_efectiva'] = effective_day
        response = self.client.post(f'/api/v1/ranches/{self.ranch.pk}/births/',
            {'operation_id': data['operation_id'], **data['payload']}, format='json')
        self.assertEqual(response.status_code, 201, response.data)
        first = self.client.post('/api/v1/sync/operations/', data, format='json')
        self.assertEqual(first.status_code, 201, first.data)
        self.assertEqual(first.data['data']['status'], 'EVIDENCE_PENDING')
        op = Operacion.objects.get(operation_id=data['operation_id'])
        legacy_payload = birth_payload(self.ranch, parsed_payload(data), self.user,
            evidence_pending=True, resolve_person=lambda value: self.user)
        op.normalized_fingerprint = fingerprint_payload({'payload': _normalized_birth_payload(legacy_payload),
            'mother_id': str(self.animal.pk), 'ranch_id': str(self.ranch.pk)})
        op.save(update_fields=['normalized_fingerprint'])
        retry = self.client.post('/api/v1/sync/operations/', data, format='json')
        self.assertEqual(retry.status_code, 201, retry.data)
        self.assertEqual(retry.data['data'], first.data['data'])
        self.assertEqual(Parto.objects.filter(mother=self.animal).count(), 1)
        data['payload']['crias'][0]['peso_nacimiento_kg'] = 4.0
        self.assertEqual(self.client.post('/api/v1/sync/operations/', data, format='json').status_code, 409)

    def test_online_birth_retry_preserves_pending_sync_receipt_without_creating_offspring(self):
        from apps.core.models import Parto
        data = self.birth_delivery()
        first = self.client.post('/api/v1/sync/operations/', data, format='json')
        self.assertEqual(first.status_code, 202, first.data)
        retry = self.client.post(f'/api/v1/ranches/{self.ranch.pk}/births/',
            {'operation_id': data['operation_id'], **data['payload']}, format='json')
        self.assertEqual(retry.status_code, 202, retry.data)
        self.assertEqual(retry.data['meta']['receipt'], first.data['data'])
        self.assertFalse(Parto.objects.filter(mother=self.animal).exists())


@override_settings(ALLOWED_HOSTS=['testserver'])
class TemporalIntegrationTests(APITestCase):
    setUp = OfflineSyncApiTests.setUp
    make_session = OfflineSyncApiTests.make_session
    issue_authorization = OfflineSyncApiTests.issue_authorization

    def temporal_payload(self, auth, **overrides):
        instant = timezone.now()
        effective_day = timezone.localtime(instant).date()
        elapsed_ms = max(0, int((instant - auth.server_reference_at).total_seconds() * 1000))
        payload = {"operation_id": str(uuid4()), "authorization_id": str(auth.pk),
            "device_id": str(self.session.device_id), "ranch_id": str(self.ranch.pk),
            "kind": "ISOLATION_CREATE", "resource_id": str(self.animal.pk), "base_version": None,
            "fecha_efectiva": effective_day.isoformat(),
            "capture_context": {"declared_at": instant.isoformat(),
                "server_reference_at": auth.server_reference_at.isoformat(),
                "monotonic_elapsed_ms": elapsed_ms, "boot_context_id": str(uuid4()),
                "time_confidence": "CONTRASTABLE"},
            "payload": {"fecha_efectiva": effective_day.isoformat(),
                "motivo": "Synthetic QA isolation", "responsable_id": str(self.user.public_id)}}
        payload.update(overrides)
        return payload

    def test_valid_capture_received_later_keeps_four_independent_moments(self):
        auth = self.issue_authorization()
        data = self.temporal_payload(auth)
        captured = auth.server_reference_at
        data['capture_context'].update(declared_at=captured.isoformat(), monotonic_elapsed_ms=0)

        response = self.client.post('/api/v1/sync/operations/', data, format='json')

        self.assertEqual(response.status_code, 201, response.data)
        operation = Operacion.objects.get(operation_id=data['operation_id'])
        self.assertEqual(operation.capture_contrastada_at, captured)
        self.assertEqual(operation.capture_window_start_at, captured)
        self.assertEqual(operation.capture_window_end_at, captured)
        self.assertLess(operation.capture_contrastada_at, operation.received_at)
        self.assertLessEqual(operation.received_at, operation.accepted_at)
        self.assertNotEqual(operation.capture_contrastada_at, operation.accepted_at)

    def test_manipulated_device_clock_is_retained_for_review_without_capture_credit(self):
        auth = self.issue_authorization()
        data = self.temporal_payload(auth)
        data['capture_context'].update(
            declared_at=(auth.server_reference_at + timedelta(minutes=6)).isoformat(),
            monotonic_elapsed_ms=0,
        )

        response = self.client.post('/api/v1/sync/operations/', data, format='json')

        self.assertEqual(response.status_code, 202, response.data)
        operation = Operacion.objects.get(operation_id=data['operation_id'])
        self.assertEqual(operation.status, 'UNDER_REVIEW')
        self.assertIsNone(operation.capture_contrastada_at)
        self.assertEqual(operation.temporal_review_reason, 'CLOCK_SKEW')
        self.assertIsNone(operation.accepted_at)


@override_settings(ALLOWED_HOSTS=['testserver'])
class CrossRouteConcurrencyTests(TransactionTestCase):
    client_class = APIClient
    setUp = OfflineSyncApiTests.setUp
    make_session = OfflineSyncApiTests.make_session
    issue_authorization = OfflineSyncApiTests.issue_authorization
    payload = OfflineSyncApiTests.payload

    def test_simultaneous_online_and_sync_delivery_has_one_durable_outcome(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from django.db import connections
        from apps.animals.domain_models import AnimalFact
        data = self.payload(self.issue_authorization())
        effective_day = timezone.localdate().isoformat()
        data['fecha_efectiva'] = effective_day
        data['payload']['fecha_efectiva'] = effective_day
        barrier = Barrier(2)

        def send(path, body):
            client = APIClient()
            client.credentials(HTTP_AUTHORIZATION=f'Bearer {self.token}')
            try:
                barrier.wait(timeout=10)
                response = client.post(path, body, format='json')
                return response.status_code, response.data
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            online = executor.submit(send,
                f'/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/isolations/',
                {'operation_id': data['operation_id'], **data['payload']})
            sync = executor.submit(send, '/api/v1/sync/operations/', data)
            online_result, sync_result = online.result(timeout=20), sync.result(timeout=20)
        self.assertIn(online_result[0], (200, 201, 202), online_result)
        self.assertIn(sync_result[0], (200, 201, 202), sync_result)
        operations = Operacion.objects.filter(author=self.user, operation_id=data['operation_id'])
        self.assertEqual(operations.count(), 1)
        operation = operations.get()
        self.assertEqual(sync_result[1]['data']['status'], operation.status)
        facts = AnimalFact.objects.filter(animal=self.animal, kind='ISOLATION').count()
        self.assertEqual(facts, 1 if operation.status == 'CONFIRMED' else 0)
