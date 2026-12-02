from datetime import date, timedelta
from decimal import Decimal
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone
from django.core.management import call_command
from rest_framework.test import APIClient

from apps.accounts.models import User
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalFact
from apps.animals.models import Animal, EstanciaAnimal
from apps.auditing.models import Auditoria
from apps.auditing.services import ambito_rancho, registrar_auditoria, recurso_de
from apps.health.models import HealthApplication, HealthProduct
from apps.privacy.models import PrivacyRequest, PrivacyTreatmentRecord
from apps.privacy.services import reapply_privacy_treatments
from apps.ranches.models import Ranch, Vinculo
from apps.reproduction.models import CriaParto, Parto


API = '/api/v1/privacy-requests/'


def new_user(name, email, *, superuser=False):
    return User.objects.create_user(
        username=None, email=email, password='safe test password 2026', nombre=name,
        is_superuser=superuser, is_staff=superuser, email_verified=True,
    )


class PrivacyRequestAPITests(TestCase):
    def setUp(self):
        self.owner = new_user('Titular de prueba', 'holder@example.test')
        self.other = new_user('Otra persona', 'other@example.test')
        self.governor = new_user('Responsable privacidad', 'privacy@example.test', superuser=True)
        self.client = APIClient()
        self.owner_session = authenticate_client(self.client, self.owner)
        self.gov_client = APIClient()
        authenticate_client(self.gov_client, self.governor)

    def payload(self, **changes):
        return {
            'operation_id': str(uuid4()), 'request_type': 'ACCESS',
            'motivo': 'Solicito conocer mis datos conservados.', **changes,
        }

    def test_personal_scope_remains_private_for_privacy_governor(self):
        foreign = self.client.post(API + '?scope=own', self.payload(), format='json')
        own = self.gov_client.post(API + '?scope=own', self.payload(), format='json')
        self.assertEqual(foreign.status_code, 201, foreign.data)
        self.assertEqual(own.status_code, 201, own.data)
        foreign_id, own_id = foreign.data['data']['id'], own.data['data']['id']

        personal = self.gov_client.get(API + '?scope=own&page=1&page_size=1')
        self.assertEqual(personal.status_code, 200, personal.data)
        self.assertEqual([row['id'] for row in personal.data['data']], [own_id])
        self.assertEqual(personal.data['meta']['pagination']['total_items'], 1)
        self.assertEqual(self.gov_client.get(API + f'{foreign_id}/?scope=own').status_code, 404)
        self.assertEqual(self.gov_client.get(API + f'{own_id}/?scope=own').status_code, 200)
        self.assertEqual(self.client.get(API + f'{own_id}/?scope=own').status_code, 404)
        self.assertEqual(self.gov_client.get(API + '?scope=all').status_code, 400)

        governed = self.gov_client.get(API)
        self.assertCountEqual([row['id'] for row in governed.data['data']], [own_id, foreign_id])
        self.assertEqual(self.gov_client.get(API + f'{foreign_id}/').status_code, 200)
        denied = self.gov_client.post(API + '?scope=own', self.payload(
            subject_id=str(self.owner.public_id), verification_reference='Referencia de acreditación QA',
        ), format='json')
        self.assertEqual(denied.status_code, 403)
        self.assertEqual(PrivacyRequest.objects.count(), 2)

    def test_approved_contact_rectification_requires_fresh_verification_and_revokes_sessions(self):
        created = self.client.post(API, self.payload(request_type='RECTIFICATION'), format='json')
        self.assertEqual(created.status_code, 201, created.data)
        resolution = self.gov_client.post(API + f"{created.data['data']['id']}/resolve/", {
            'operation_id': str(uuid4()), 'base_version': 1, 'decision': 'APPROVED',
            'motivo': 'Cambio autorizado tras validar el expediente.', 'exception_validated': False,
            'changes': {'email': 'rectified@example.test'},
        }, format='json')
        self.assertEqual(resolution.status_code, 200, resolution.data)
        self.owner.refresh_from_db()
        self.owner_session.refresh_from_db()
        self.assertEqual(self.owner.email, 'rectified@example.test')
        self.assertFalse(self.owner.email_verified)
        self.assertEqual(self.owner_session.status, 'REVOKED')

    def test_receipt_idempotency_contact_claim_is_not_identity_and_foreign_detail_is_hidden(self):
        payload = self.payload(request_type='CANCELLATION', contact_claim='new-contact@example.test')
        created = self.client.post(API, payload, format='json')
        self.assertEqual(created.status_code, 201, created.data)
        row = PrivacyRequest.objects.get(pk=created.data['data']['id'])
        self.assertEqual(created.data['data']['verification_digest'], row.verification_digest)
        self.assertEqual(created.data['data']['folio'], row.folio)
        self.assertEqual(created.data['meta']['receipt']['status'], 'CONFIRMED')
        self.assertFalse(row.contact_claim_verified)
        self.assertEqual(row.requester_id, self.owner.pk)
        self.assertEqual((self.owner.phone, self.owner.phone_verified), (None, False))
        replay = self.client.post(API, payload, format='json')
        self.assertEqual(replay.status_code, 200)
        self.assertEqual(replay.data['data']['id'], created.data['data']['id'])
        self.assertEqual(self.client.get(API + f"{row.id}/").status_code, 200)
        self.client.credentials()
        authenticate_client(self.client, self.other)
        hidden = self.client.get(API + f"{row.id}/")
        self.assertEqual(hidden.status_code, 404)
        self.assertEqual(hidden.data['error']['code'], 'NOT_FOUND')
        self.assertFalse(User.objects.filter(email='new-contact@example.test', email_verified=True).exists())

    def test_unvalidated_legal_exception_blocks_resolution_then_validated_reference_allows_it(self):
        created = self.client.post(API, self.payload(
            request_type='DISSOCIATION', legal_exception=True, legal_exception_ref='EXP-PRIV-2026-01',
        ), format='json')
        row_id = created.data['data']['id']
        resolution = {
            'operation_id': str(uuid4()), 'base_version': 1, 'decision': 'APPROVED',
            'motivo': 'Se aprueba tras validar el expediente documental.', 'exception_validated': False,
        }
        blocked = self.gov_client.post(API + f'{row_id}/resolve/', resolution, format='json')
        self.assertEqual(blocked.status_code, 409)
        self.assertEqual(blocked.data['error']['code'], 'STATE_CONFLICT')
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.status, 'ACTIVE')
        row = PrivacyRequest.objects.get(pk=row_id)
        self.assertEqual(row.status, 'IN_REVIEW')
        resolution['exception_validated'] = True
        applied = self.gov_client.post(API + f'{row_id}/resolve/', resolution, format='json')
        self.assertEqual(applied.status_code, 200, applied.data)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.status, 'CLOSED')
        self.assertFalse(self.owner.is_active)
        self.owner_session.refresh_from_db()
        self.assertEqual(self.owner_session.status, 'REVOKED')
        self.assertTrue(PrivacyTreatmentRecord.objects.filter(privacy_request_id=row_id).exists())

    def test_cancellation_keeps_animal_birth_clinical_history_links_and_audit_after_restore(self):
        owner = self.owner
        partner = new_user('Codueño', 'partner@example.test')
        ranch = Ranch.objects.create(
            name='Rancho de prueba', country='México', state='Jalisco', municipality='Zapopan',
            locality='Localidad', descriptive_location='Ubicación de prueba', official_owner=owner,
        )
        Vinculo.objects.create(
            user=partner, scope_type='RANCH', ranch=ranch, profile='OWNER',
            valid_from=timezone.now(), permissions=[],
        )
        mother = Animal.objects.create(
            sex='FEMALE', breed_code='OVI', color_code='WHITE', registered_at=timezone.now(),
        )
        lamb = Animal.objects.create(
            sex='MALE', breed_code='OVI', color_code='BLACK', registered_at=timezone.now(),
        )
        stay = EstanciaAnimal.objects.create(
            animal=mother, ranch=ranch, entry_date=date(2026, 1, 1), entry_reason='BIRTH',
            custodian=owner,
        )
        birth = Parto.objects.create(
            mother=mother, ranch=ranch, effective_date=date(2026, 2, 1), responsible=owner,
        )
        CriaParto.objects.create(
            birth=birth, animal=lamb, client_ref=uuid4(), birth_condition='LIVE',
        )
        fact = AnimalFact.objects.create(
            animal=mother, stay=stay, kind='ISOLATION', effective_date=date(2026, 3, 1),
            responsible=owner, reason='Revisión preventiva.',
        )
        product = HealthProduct.objects.create(name='Producto de ensayo', kind='CARE', unit='ml')
        application = HealthApplication.objects.create(
            animal=mother, stay=stay, product=product, effective_date=date(2026, 3, 2),
            responsible=owner, amount='1.000', unit='ml', route='TOPICAL', reason='Atención de prueba.',
        )
        old_audit = registrar_auditoria(
            ambito=ambito_rancho(ranch), recurso=recurso_de(mother), accion='CREATE', actor=owner,
            version_despues=1, despues={'sex': 'FEMALE'},
        )
        old_audit_changes = old_audit.changes
        request = self.client.post(API, self.payload(request_type='CANCELLATION'), format='json')
        self.assertEqual(request.status_code, 201, request.data)
        row_id = request.data['data']['id']
        decision = {
            'operation_id': str(uuid4()), 'base_version': 1, 'decision': 'APPROVED',
            'motivo': 'La solicitud procede conforme a la revisión.',
        }
        resolved = self.gov_client.post(API + f'{row_id}/resolve/', decision, format='json')
        self.assertEqual(resolved.status_code, 200, resolved.data)
        owner.refresh_from_db()
        self.assertEqual((owner.nombre, owner.email, owner.phone, owner.status), ('Usuario disociado', '', None, 'CLOSED'))
        self.assertEqual(Vinculo.objects.filter(ranch=ranch, user=partner, status='ACTIVE').count(), 1)
        self.assertEqual(Parto.objects.get(pk=birth.pk).responsible_id, owner.pk)
        self.assertEqual(CriaParto.objects.get(birth=birth).animal_id, lamb.pk)
        self.assertEqual(AnimalFact.objects.get(pk=fact.pk).reason, 'Revisión preventiva.')
        self.assertEqual(HealthApplication.objects.get(pk=application.pk).amount, Decimal('1.000'))
        self.assertTrue(Auditoria.objects.filter(pk=old_audit.pk, resource_id=mother.pk).exists())
        self.assertEqual(Auditoria.objects.get(pk=old_audit.pk).changes, old_audit_changes)
        audit_count = Auditoria.objects.count()

        # Simulate a restore from a backup that predates this treatment.
        owner.nombre = 'PII restaurada'
        owner.email = 'restored@example.test'
        owner.phone = '+523312345000'
        owner.phone_verified = True
        owner.email_verified = True
        owner.is_active = True
        owner.status = 'ACTIVE'
        owner.set_password('restored password')
        owner.save()
        self.assertEqual(reapply_privacy_treatments(), 1)
        owner.refresh_from_db()
        self.assertEqual((owner.nombre, owner.email, owner.phone, owner.status), ('Usuario disociado', '', None, 'CLOSED'))
        treatment = PrivacyTreatmentRecord.objects.get(privacy_request_id=row_id)
        self.assertEqual(treatment.reapplied_count, 1)
        self.assertIsNotNone(treatment.last_reapplied_at)
        self.assertEqual(Parto.objects.get(pk=birth.pk).responsible_id, owner.pk)
        self.assertEqual(AnimalFact.objects.get(pk=fact.pk).pk, fact.pk)
        self.assertEqual(HealthApplication.objects.get(pk=application.pk).pk, application.pk)
        self.assertTrue(Auditoria.objects.filter(pk=old_audit.pk).exists())
        self.assertEqual(Auditoria.objects.get(pk=old_audit.pk).changes, old_audit_changes)
        self.assertGreaterEqual(Auditoria.objects.count(), audit_count)
        output = StringIO()
        call_command('reapply_privacy_treatments', stdout=output)
        self.assertIn('Tratamientos reaplicados: 1', output.getvalue())
        treatment.refresh_from_db()
        self.assertEqual(treatment.reapplied_count, 2)



    def test_partial_disposition_only_removes_approved_fields_and_reapplies_after_restore(self):
        created = self.client.post(API, self.payload(request_type='DISSOCIATION'), format='json')
        identity = created.data['data']['id']
        response = self.gov_client.post(API + f'{identity}/resolve/', {
            'operation_id': str(uuid4()), 'base_version': 1, 'decision': 'PARTIALLY_APPROVED',
            'motivo': 'Suprimir únicamente el correo documentado.', 'fields': ['email'],
        }, format='json')
        self.assertEqual(response.status_code, 200, response.data)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.status, 'ACTIVE')
        self.assertEqual(self.owner.nombre, 'Titular de prueba')
        self.assertEqual(self.owner.email, '')
        User.objects.filter(pk=self.owner.pk).update(email='restored@example.test')
        reapply_privacy_treatments()
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.email, '')
        self.assertEqual(self.owner.status, 'ACTIVE')

    def test_support_requires_accreditation_reference_for_inaccessible_subject(self):
        User.objects.filter(pk=self.owner.pk).update(is_active=False, status='SUSPENDED')
        values = self.payload(subject_id=str(self.owner.public_id))
        denied = self.gov_client.post(API, values, format='json')
        self.assertEqual(denied.status_code, 403)
        values['verification_reference'] = 'Expediente protegido de identidad QA-001'
        accepted = self.gov_client.post(API, values, format='json')
        self.assertEqual(accepted.status_code, 201, accepted.data)
        row = PrivacyRequest.objects.get(pk=accepted.data['data']['id'])
        self.assertEqual(row.submitted_by_id, self.governor.pk)
        self.assertEqual(row.verification_reference, values['verification_reference'])

    def test_partial_block_rejects_whole_account_side_effect(self):
        created = self.client.post(API, self.payload(request_type='OPPOSITION'), format='json')
        result = self.gov_client.post(API + f"{created.data['data']['id']}/resolve/", {
            'operation_id': str(uuid4()), 'base_version': 1, 'decision': 'PARTIALLY_APPROVED',
            'fields': ['email'], 'motivo': 'La resolución solo alcanza el correo.',
        }, format='json')
        self.assertEqual(result.status_code, 400)
        self.owner.refresh_from_db()
        self.assertTrue(self.owner.allows_protected_access)

    def test_ledger_recovers_disposition_missing_from_older_database(self):
        from apps.privacy.services import privacy_dispositions
        from django.core import signing
        from django.core.management.base import CommandError
        from apps.auditing.management.commands.privacy_recovery import SALT
        item = {
            'id': str(uuid4()), 'target': str(self.owner.public_id), 'kind': 'DISSOCIATE_ACCOUNT',
            'fields': ['email'], 'at': timezone.now().isoformat(), 'request': str(uuid4()), 'version': 2,
            'operation': str(uuid4()), 'fingerprint': 'f' * 64, 'decision': 'PARTIALLY_APPROVED', 'digest': 'd' * 64,
        }
        now = timezone.now()
        snapshot = {'schema': 1, 'covered': now.isoformat(), 'suppressions': [], 'privacy': [item]}
        with TemporaryDirectory() as directory:
            path = Path(directory) / 'recovery.signed'
            signed = signing.dumps(snapshot, salt=SALT)
            path.write_text(signed + 'x', encoding='ascii')
            with self.assertRaises(CommandError):
                call_command('privacy_recovery', 'reapply', str(path), '--required-through', now.isoformat())
            path.write_text(signed, encoding='ascii')
            with self.assertRaises(CommandError):
                call_command('privacy_recovery', 'reapply', str(path), '--required-through',
                             (now + timedelta(hours=1)).isoformat())
            self.owner.refresh_from_db()
            self.assertEqual(self.owner.email, 'holder@example.test')
            call_command('privacy_recovery', 'reapply', str(path), '--required-through', now.isoformat(),
                         stdout=StringIO())
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.email, '')
        self.assertTrue(self.owner.is_active)
        version = self.owner.version
        self.assertEqual(list(privacy_dispositions()), [item])
        self.assertEqual(reapply_privacy_treatments(), 1)
        self.owner.refresh_from_db()
        self.assertEqual(self.owner.version, version)
