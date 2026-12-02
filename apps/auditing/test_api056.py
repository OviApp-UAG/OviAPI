from datetime import date, datetime, timedelta, timezone as UTC
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PermissionCode
from apps.accounts.models import DesafioVerificacion, RegistroSeguridadSesion, SesionDispositivo
from apps.animals.models import Animal, EstanciaAnimal
from apps.auditing.models import Auditoria, RetentionSuppression, TemporaryArtifact
from apps.auditing.retention import apply_retention, reapply_suppressions
from apps.auditing.services import ambito_rancho, registrar_auditoria, recurso_de
from apps.core.models import Association, Afiliacion, BirthReservation, Ranch, Vinculo
from apps.storage.models import EvidenceFile


class API056HistoryAndRetentionTests(TestCase):
    def setUp(self):
        User = get_user_model()
        self.owner = User.objects.create_user(username="api056-owner", password="x", status="ACTIVE")
        self.worker = User.objects.create_user(username="api056-worker", password="x", status="ACTIVE")
        self.outsider = User.objects.create_user(username="api056-outsider", password="x", status="ACTIVE")
        self.ranch = Ranch.objects.create(
            name="API056 A", country="MX", state="Jalisco", municipality="QA", locality="QA",
            descriptive_location="Ficticio", official_owner=self.owner,
        )
        self.other_ranch = Ranch.objects.create(
            name="API056 B", country="MX", state="Jalisco", municipality="QA", locality="QA",
            descriptive_location="Ficticio B", official_owner=self.outsider,
        )
        self.now = timezone.now()
        self.owner_link = self.link(self.owner, self.ranch, "OWNER", [
            PermissionCode.RANCH_READ, PermissionCode.ANIMAL_READ,
            PermissionCode.HEALTH_READ, PermissionCode.FINANCE_READ, PermissionCode.FINANCE_VIEW,
        ])
        self.worker_link = self.link(self.worker, self.ranch, "WORKER", [
            PermissionCode.RANCH_READ, PermissionCode.ANIMAL_READ,
        ])
        self.animal = Animal.objects.create(
            created_by=self.owner, created_by_type="USER", sex="FEMALE", breed_code="CRIOLLA",
            color_code="BLANCA", registered_at=self.now, registry_status="COMPLETE",
        )
        self.stay = EstanciaAnimal.objects.create(
            created_by=self.owner, created_by_type="USER", animal=self.animal, ranch=self.ranch,
            entry_date=self.now.date(), entry_reason="BIRTH", custodian=self.owner,
        )
        self.other_animal = Animal.objects.create(
            created_by=self.outsider, created_by_type="USER", sex="MALE", breed_code="CRIOLLA",
            color_code="NEGRA", registered_at=self.now, registry_status="COMPLETE",
        )
        EstanciaAnimal.objects.create(
            created_by=self.outsider, created_by_type="USER", animal=self.other_animal, ranch=self.other_ranch,
            entry_date=self.now.date(), entry_reason="BIRTH", custodian=self.outsider,
        )
        self.event = self.audit(self.owner, self.animal, {
            "observations": "visible", "health_result": "private-health", "finance_total": "private-finance",
        }, {
            "observations": "visible-updated", "health_result": "private-health-updated", "finance_total": "private-finance-updated",
        })
        self.client = APIClient()

    def link(self, user, ranch, profile, permissions):
        return Vinculo.objects.create(
            user=user, scope_type="RANCH", ranch=ranch, profile=profile,
            permissions=[item.value for item in permissions], profile_version="1.0",
            status="ACTIVE", valid_from=self.now - timedelta(days=30),
        )

    def audit(self, actor, resource, before, after, *, date_effective=None):
        from django.db import transaction
        with transaction.atomic():
            return registrar_auditoria(
                ambito=ambito_rancho(self.ranch), recurso=recurso_de(resource), accion="UPDATE", actor=actor,
                version_antes=1, version_despues=2, antes=before, despues=after,
                fecha_efectiva=date_effective,
            )

    def get_as(self, user, url):
        self.client.force_authenticate(user=user)
        return self.client.get(url)

    def test_history_and_ranch_audit_filter_fields_without_global_audit_grant(self):
        history_url = f"/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/history/"
        ranch_url = f"/api/v1/ranches/{self.ranch.pk}/audit-events/"
        history = self.get_as(self.worker, history_url)
        self.assertEqual(history.status_code, 200, history.content)
        event = history.json()["data"][0]
        fields = {change["field"] for change in event["changes"]}
        self.assertEqual(fields, {"observations"})
        self.assertEqual(event["action"], "UPDATE")

        audited = self.get_as(self.worker, ranch_url + f"?resource_type=Animal&resource_id={self.animal.pk}")
        self.assertEqual(audited.status_code, 200, audited.content)
        fields = {change["field"] for change in audited.json()["data"][0]["changes"]}
        self.assertEqual(fields, {"observations"})
        self.assertNotIn("audit.read", self.worker_link.permissions)

        owner = self.get_as(self.owner, ranch_url + f"?resource_id={self.animal.pk}")
        fields = {change["field"] for change in owner.json()["data"][0]["changes"]}
        self.assertEqual(fields, {"observations", "health_result", "finance_total"})
        self.owner_link.permissions.remove(PermissionCode.FINANCE_VIEW.value)
        self.owner_link.save(update_fields=['permissions'])
        restricted = self.get_as(self.owner, ranch_url + f"?resource_id={self.animal.pk}")
        self.assertNotIn('finance_total', {c['field'] for c in restricted.json()['data'][0]['changes']})

    def test_rejects_inverted_dates_and_hides_other_ranch(self):
        history = f"/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/history/"
        invalid = self.get_as(self.owner, history + "?fecha_desde=2026-12-02&fecha_hasta=2026-12-01")
        self.assertEqual(invalid.status_code, 400)
        other = self.get_as(self.worker, f"/api/v1/ranches/{self.other_ranch.pk}/audit-events/")
        self.assertEqual(other.status_code, 404)
        foreign_history = self.get_as(self.owner, f"/api/v1/ranches/{self.ranch.pk}/animals/{self.other_animal.pk}/history/")
        self.assertEqual(foreign_history.status_code, 404)

    def test_institutional_audit_uses_only_the_selected_association_grants(self):
        active = Association.objects.create(name='Historial institucional QA')
        other = Association.objects.create(name='Otro historial institucional QA')
        for association in (active, other):
            Vinculo.objects.create(user=self.owner, association=association, scope_type='ASSOCIATION',
                profile='ASSOCIATION_ADMIN', profile_version='1.1', permissions=[PermissionCode.ANIMAL_READ.value],
                status='ACTIVE', valid_from=self.now - timedelta(days=1))
        Afiliacion.objects.create(ranch=self.ranch, association=active, status='ACTIVE',
            active_from=self.now - timedelta(hours=1), requested_at=self.now - timedelta(days=1),
            requested_by=self.owner, shared_sections=['HEALTH', 'FINANCE'], terms_version='qa-v1')
        suffix = f'/ranches/{self.ranch.pk}/audit-events/?resource_id={self.animal.pk}'
        response = self.get_as(self.owner, f'/api/v1/associations/{active.pk}{suffix}')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual({item['field'] for item in response.json()['data'][0]['changes']}, {'observations'})
        self.assertEqual(self.get_as(self.owner, f'/api/v1/associations/{other.pk}{suffix}').status_code, 404)

    def test_revoked_worker_cannot_read_history_even_for_prior_events(self):
        self.worker_link.status = "REVOKED"
        self.worker_link.valid_until = timezone.now()
        self.worker_link.save(update_fields=["status", "valid_until"])
        response = self.get_as(self.worker, f"/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/history/")
        self.assertEqual(response.status_code, 404, response.content)

    def test_sale_amount_and_counterparty_require_finance_grant_in_nested_changes(self):
        self.audit(self.owner, self.animal, {'sale': None}, {'sale': {
            'amount': '980.00', 'counterparty': 'private buyer', 'state': 'RECORDED'}})
        history = self.get_as(self.worker, f"/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/history/")
        self.assertEqual(history.status_code, 200, history.content)
        sale = next(change for row in history.json()['data'] for change in row['changes'] if change['field'] == 'sale')
        self.assertEqual(sale['after'], {'state': 'RECORDED'})

    def test_ended_affiliation_exposes_only_shared_frozen_history(self):
        association = Association.objects.create(name="API056 Asociación")
        ended_at = timezone.now() + timedelta(days=1)
        affiliation = Afiliacion.objects.create(
            ranch=self.ranch, association=association, status="ENDED", shared_sections=["IDENTIFICATION", "HEALTH"],
            terms_version="1", requested_by=self.owner, requested_at=ended_at - timedelta(days=30),
            active_from=ended_at - timedelta(days=20), ended_at=ended_at,
        )
        Vinculo.objects.create(
            user=self.outsider, scope_type="ASSOCIATION", association=association, profile="ASSOCIATION_ADMIN",
            permissions=[PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE.value], profile_version="1.0",
            status="ACTIVE", valid_from=ended_at - timedelta(days=60),
        )
        before = self.audit(self.owner, self.animal, {"observations": "archived"}, {"observations": "archived-visible"},
                            date_effective=(ended_at - timedelta(days=2)).date())
        after = self.audit(self.owner, self.animal, {"observations": "new"}, {"observations": "new-hidden"},
                           date_effective=(ended_at + timedelta(days=2)).date())
        from apps.associations.models import ArchivoAfiliacion
        from apps.auditing.history import freeze_business_history
        ArchivoAfiliacion.objects.create(afiliacion=affiliation, ranch=self.ranch, association=association,
            snapshot_at=ended_at, sections=['IDENTIFICATION', 'HEALTH'],
            content={'history': freeze_business_history(self.ranch.pk, ended_at, ['IDENTIFICATION', 'HEALTH'])},
            created_by=self.owner, updated_by=self.owner)
        response = self.get_as(
            self.outsider,
            f"/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/history/",
        )
        self.assertEqual(response.status_code, 200, response.content)
        returned_ids = {item["id"] for item in response.json()["data"]}
        self.assertIn(str(before.pk), returned_ids)
        self.assertNotIn(str(after.pk), returned_ids)
        # A previously shared domain still needs the reader's current grant.
        for url in (f"/api/v1/ranches/{self.ranch.pk}/audit-events/",
                    f"/api/v1/associations/{association.pk}/archives/{affiliation.pk}/"):
            result = self.get_as(self.outsider, url)
            self.assertEqual(result.status_code, 200, result.content)
            self.assertNotIn('private-health', result.content.decode('utf8'))

    def test_optional_history_stops_at_withdrawal_even_inside_basic_animal_events(self):
        from apps.auditing.history import freeze_business_history
        before = self.event
        after = self.audit(self.owner, self.animal, {}, {'observations': 'kept', 'health_result': 'after-withdrawal'})
        # recorded_at usa el reloj de PostgreSQL. Los cortes de la prueba
        # parten de esos mismos instantes para evitar diferencias de resolución.
        self.assertGreater(after.recorded_at, before.recorded_at)
        history = freeze_business_history(self.ranch.pk, after.recorded_at, {'IDENTIFICATION', 'HEALTH'},
                                          optional_until=before.recorded_at)
        fields = {row['id']: {change['field'] for change in row['changes']} for row in history}
        self.assertIn('health_result', fields[str(before.pk)])
        self.assertEqual(fields[str(after.pk)], {'observations'})

    def test_date_only_event_uses_the_ranch_date_at_the_cut(self):
        from apps.auditing.history import freeze_business_history
        self.ranch.timezone = 'America/Mexico_City'
        self.ranch.save(update_fields=['timezone'])
        tomorrow = timezone.now().date() + timedelta(days=2)
        utc_cut = datetime(tomorrow.year, tomorrow.month, tomorrow.day, 1, tzinfo=UTC.utc)
        prior = self.audit(self.owner, self.animal, {}, {'observations': 'local day'},
                           date_effective=tomorrow - timedelta(days=1))
        future = self.audit(self.owner, self.animal, {}, {'observations': 'local tomorrow'},
                            date_effective=tomorrow)
        rows = freeze_business_history(self.ranch.pk, utc_cut, {'IDENTIFICATION'})
        ids = {row['id'] for row in rows}
        self.assertIn(str(prior.pk), ids)
        self.assertNotIn(str(future.pk), ids)

    def test_frozen_animal_relations_use_only_archived_data(self):
        from types import SimpleNamespace
        from apps.auditing.history import archived_animal_resources
        animal, other = str(self.animal.pk), str(self.other_animal.pk)
        birth, parentage, weight, unrelated = (str(uuid4()) for _ in range(4))
        content = {'sections': {'BIRTHS': {'records': [{'id': birth, 'madre_id': animal}]},
                                'FILIATION': {'records': [{'id': parentage, 'animal_id': animal}]}},
                   'history': [{'resource_type': 'Medicion', 'resource_id': weight,
                                'changes': [{'field': 'animal', 'after': animal}]},
                               {'resource_type': 'Medicion', 'resource_id': unrelated,
                                'changes': [{'field': 'animal', 'after': other}]}]}
        with self.assertNumQueries(0):
            resources = archived_animal_resources(SimpleNamespace(content=content), content, self.animal.pk)
        self.assertEqual(resources, {('ANIMAL', animal), ('PARTO', birth), ('PARENTAGE', parentage), ('MEDICION', weight)})

    def test_retention_separates_business_security_evidence_and_temporary_and_reapplies(self):
        old = timezone.now() - timedelta(days=200)
        challenge = DesafioVerificacion.objects.create(
            user=self.owner, channel="PHONE", destination_hash="d" * 64, code_hash="c" * 64,
            created_at=old - timedelta(minutes=10), expires_at=old, origin_hash="o" * 64,
        )
        session = SesionDispositivo.objects.create(
            user=self.owner, device_id=uuid4(), client_type="MOBILE", started_at=old - timedelta(days=30),
            absolute_expires_at=old, status="EXPIRED", last_user_activity_at=old,
        )
        security = RegistroSeguridadSesion.objects.create(
            user=self.owner, session=session, event="LOGIN_FAILURE", origin_fingerprint="f" * 64, created_at=old,
        )
        pending = self.evidence_fixture('pending', available=False)
        confirmed = self.evidence_fixture('linked', available=True)
        self.animal.evidence.add(confirmed)
        reservation = BirthReservation.objects.create(
            mother=self.animal, ranch=self.ranch, holder=self.owner, device_id=uuid4(),
            heartbeat_at=old - timedelta(seconds=60), expires_at=old, status="EXPIRED",
        )
        artifact = TemporaryArtifact.objects.create(kind="EXPORT", object_key="api056-not-present.zip", expires_at=old)
        business_event = self.event
        # Age the pending evidence for its seven-day policy.
        EvidenceFile.objects.filter(pk=pending.pk).update(created_at=old)
        result = apply_retention(now=timezone.now())
        self.assertGreaterEqual(result["SECURITY"], 3)
        legacy = pending.status == "PENDING"
        self.assertEqual(result["EVIDENCE"], 1 if legacy else 0)
        self.assertGreaterEqual(result["TEMPORARY"], 1)
        self.assertEqual(result["BUSINESS"], 0)
        self.assertTrue(Auditoria.objects.filter(pk=business_event.pk).exists())
        self.assertFalse(DesafioVerificacion.objects.filter(pk=challenge.pk).exists())
        self.assertFalse(RegistroSeguridadSesion.objects.filter(pk=security.pk).exists())
        self.assertEqual(EvidenceFile.objects.filter(pk=pending.pk).exists(), not legacy)
        self.assertTrue(EvidenceFile.objects.filter(pk=confirmed.pk).exists())
        self.assertFalse(BirthReservation.objects.filter(pk=reservation.pk).exists())
        self.assertFalse(TemporaryArtifact.objects.filter(pk=artifact.pk).exists())
        tombstone = RetentionSuppression.objects.get(model_label="accounts.DesafioVerificacion", object_id=str(challenge.pk))
        DesafioVerificacion.objects.create(id=challenge.pk, user=self.owner, channel="PHONE",
            destination_hash="d" * 64, code_hash="c" * 64, created_at=old-timedelta(minutes=10),
            expires_at=old, origin_hash="o" * 64)
        reapplied = reapply_suppressions(backup_cutoff=tombstone.suppressed_at - timedelta(seconds=1))
        self.assertGreaterEqual(reapplied["SECURITY"], 1)
        self.assertFalse(DesafioVerificacion.objects.filter(pk=challenge.pk).exists())
        self.assertEqual(reapply_suppressions(backup_cutoff=tombstone.suppressed_at-timedelta(seconds=1))["SECURITY"], 0)

    def evidence_fixture(self, key, available):
        values = dict(ranch=self.ranch, uploader=self.owner, purpose="ANIMAL", content_type="image/jpeg",
                      size_bytes=10, object_key=f"qa/api056/{key}.jpg")
        names = {field.name for field in EvidenceFile._meta.fields}
        if 'input_sha256' in names:
            values.update(status='AVAILABLE' if available else 'UPLOADING', input_size_bytes=10,
                          input_sha256='a'*64, stored_sha256='a'*64 if available else '',
                          confirmed_at=timezone.now() if available else None, object_version='qa-1' if available else '')
        else:
            values.update(status='CONFIRMED' if available else 'PENDING', sha256='a'*64)
        return EvidenceFile.objects.create(**values)
