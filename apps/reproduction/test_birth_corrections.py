from datetime import datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PermissionCode
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalCatalogValue, ParentageChangeRequest
from apps.animals.models import Animal, EstanciaAnimal, Medicion
from apps.associations.models import Afiliacion, Association
from apps.auditing.models import Auditoria
from apps.ranches.models import Vinculo
from apps.ranches.services import OWNER_PERMISSIONS
from apps.synchronization.models import Operacion
from . import birth_requests
from .correction_models import BirthCorrectionRequest
from .models import CriaParto, Parto
from .test_parto_atomico import BaseParto, ficha


class DirectBirthTimeCorrectionTests(BaseParto, TestCase):
    def setUp(self):
        self.preparar()

    def correction(self, **changes):
        return {
            'operation_id': str(uuid4()), 'base_version': 1,
            'changes': [{'field': 'hora_efectiva', 'value': '20:00:00Z'}],
            'motivo': 'Se comprobó la hora en el registro de campo.',
            'sin_evidencia_motivo': 'El registro electrónico anterior no conserva la foto.',
            **changes,
        }

    def send(self, birth, body):
        return self.client.post(f'{self.raiz}/births/{birth.pk}/corrections/', body, format='json')

    def test_a15_uses_central_registration_and_recovers_direct_correction_at_exit(self):
        earlier = Parto.objects.get(pk=self.confirmar(self.cuerpo([ficha('CRIA-ANTES')]))['data']['id'])
        during = Parto.objects.get(pk=self.confirmar(self.cuerpo(
            [ficha('CRIA-DURANTE')], fecha_efectiva='2026-11-11',
        ))['data']['id'])
        now = timezone.now()
        Parto.objects.filter(pk=earlier.pk).update(created_at=now - timedelta(days=2))
        cut = now - timedelta(days=1)
        affiliation = Afiliacion.objects.create(
            ranch=self.rancho, association=Association.objects.create(name='Asociación QA'),
            status='ACTIVE', active_from=cut, requested_at=cut - timedelta(hours=1),
            requested_by=self.duena, terms_version='qa-v1',
        )
        self.assertEqual(self.send(earlier, self.correction()).status_code, 200)
        protected = self.correction()
        response = self.send(during, protected)
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['error']['code'], 'STATE_CONFLICT')
        self.assertFalse(Operacion.objects.filter(operation_id=protected['operation_id']).exists())

        Afiliacion.objects.filter(pk=affiliation.pk).update(status='ENDED', ended_at=now)
        response = self.send(during, protected)
        self.assertEqual(response.status_code, 200, response.content)
        body = response.json()
        self.assertEqual((body['data']['version'], body['data']['hora_efectiva']), (2, '20:00:00Z'))
        self.assertEqual(body['meta']['receipt']['resource_id'], str(during.pk))
        replay = self.send(during, protected).json()
        self.assertEqual(replay['data'], body['data'])
        self.assertEqual(replay['meta']['receipt'], body['meta']['receipt'])
        during.refresh_from_db()
        self.assertEqual(during.created_by_id, self.duena.pk)
        self.assertEqual(during.effective_date.isoformat(), '2026-11-11')
        self.assertEqual(during.crias.count(), 1)
        self.assertEqual(Auditoria.objects.filter(resource_id=during.pk, action='CORRECT').count(), 1)

        stale = self.send(during, self.correction())
        self.assertEqual(stale.status_code, 409, stale.content)
        self.assertEqual(stale.json()['error']['code'], 'VERSION_CONFLICT')

    def test_rejects_unknown_fields_and_unlinked_evidence(self):
        birth = Parto.objects.get(pk=self.confirmar(self.cuerpo([ficha('CRIA-QA')]))['data']['id'])
        out_of_scope = self.send(birth, self.correction(changes=[{'field': 'created_at', 'value': '2026-11-09'}]))
        self.assertEqual(out_of_scope.status_code, 400, out_of_scope.content)
        foreign = self.send(birth, self.correction(evidence_ids=[str(uuid4())]))
        self.assertEqual(foreign.status_code, 400, foreign.content)
        birth.refresh_from_db()
        self.assertEqual(birth.version, 1)
        self.assertFalse(Operacion.objects.filter(kind='BIRTH_CORRECTION').exists())

    def test_corrects_date_weight_and_identified_offspring_atomically(self):
        birth = Parto.objects.get(pk=self.confirmar(self.cuerpo([ficha('C-1'), ficha('C-2')]))['data']['id'])
        first, second = [row.animal for row in birth.crias.select_related('animal').order_by('pk')]
        changes = [{'field': 'fecha_efectiva', 'value': '2026-11-09'},
                   {'field': 'crias', 'value': [{'animal_id': str(first.pk), 'base_version': first.version,
                                                 'peso_nacimiento_kg': 3.9}]},
                   {'field': 'anular_crias', 'value': [{'animal_id': str(second.pk), 'base_version': second.version}]}]
        values = self.correction(changes=changes)
        response = self.send(birth, values)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(self.send(birth, values).json()['data'], response.json()['data'])
        first.refresh_from_db()
        second.refresh_from_db()
        weight = Medicion.objects.get(animal=first)
        self.assertEqual(first.birth_date.isoformat(), '2026-11-09')
        self.assertEqual(weight.effective_date, first.birth_date)
        self.assertEqual(str(weight.value), '3.90')
        self.assertEqual(first.estancias.get().entry_date, first.birth_date)
        self.assertEqual(second.registry_status, 'ANNULLED')
        self.assertEqual(birth.crias.count(), 2)
        self.assertEqual(response.json()['data']['nacidos_vivos'], 1)

    def test_institutional_proposal_requires_other_reviewer_and_applies_only_on_approval(self):
        birth = Parto.objects.get(pk=self.confirmar(self.cuerpo([ficha('C-INST')]))['data']['id'])
        affiliation = Afiliacion.objects.create(ranch=self.rancho, association=Association.objects.create(name='QA'),
            status='ACTIVE', active_from=timezone.now()-timedelta(days=1), requested_at=timezone.now()-timedelta(days=2),
            requested_by=self.duena, terms_version='qa')
        reviewer = get_user_model().objects.create_user(nombre='Revisor QA', phone='+12025550879', phone_verified=True)
        reviewer_client = APIClient()
        authenticate_client(reviewer_client, reviewer)
        Vinculo.objects.create(user=reviewer, scope_type='ASSOCIATION', association=affiliation.association,
            profile='ASSOCIATION_ADMIN', permissions=[PermissionCode.CORRECTION_RESOLVE.value],
            valid_from=timezone.now()-timedelta(days=1))
        changes = [{'field': 'fecha_efectiva', 'value': '2026-11-09'}]
        command = self.correction(changes=changes)
        body = {'kind': 'BIRTH_CORRECTION', 'resource_version': 1, 'resource_id': str(birth.pk),
                'proposed_changes': command.pop('changes'), **command}
        del body['base_version']
        url = f'{self.raiz}/correction-requests/'
        created = self.client.post(url, body, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        birth.refresh_from_db()
        self.assertEqual(birth.version, 1)
        row = created.json()['data']
        inbox = reviewer_client.get(f'/api/v1/associations/{affiliation.association_id}/correction-requests/')
        self.assertEqual(inbox.status_code, 200, inbox.content)
        displayed = next(item for item in inbox.json()['data'] if item['id'] == row['id'])
        self.assertEqual(displayed['ranch_name'], self.rancho.name)
        self.assertEqual(displayed['birth_date'], birth.effective_date.isoformat())
        self.assertEqual(set(displayed['child_folios'].values()), {'C-INST'})
        decision = {'decision': 'APPROVE', 'operation_id': str(uuid4()), 'base_version': 1,
                    'resource_version': 1, 'motivo': 'Fecha verificada contra la documentación de campo.'}
        resolve = f"{url}{row['id']}/resolve/"
        other_association = Association.objects.create(name='Otra asociación QA')
        Vinculo.objects.create(user=reviewer, scope_type='ASSOCIATION', association=other_association,
            profile='ASSOCIATION_ADMIN', permissions=[PermissionCode.CORRECTION_RESOLVE.value],
            valid_from=timezone.now()-timedelta(days=1))
        suffix = f'/ranches/{self.rancho.pk}/correction-requests/{row["id"]}/resolve/'
        wrong_scope = f'/api/v1/associations/{other_association.pk}{suffix}'
        active_scope = f'/api/v1/associations/{affiliation.association_id}{suffix}'
        self.assertIn(self.client.post(resolve, decision, format='json').status_code, (403, 404))
        self.assertEqual(reviewer_client.post(wrong_scope, decision, format='json').status_code, 404)
        self.assertFalse(Operacion.objects.filter(operation_id=decision['operation_id']).exists())
        result = reviewer_client.post(resolve, decision, format='json')
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()['data']['request']['status'], 'APPROVED')
        self.assertEqual(result.json()['data']['resource']['fecha_efectiva'], '2026-11-09')
        self.assertEqual(reviewer_client.post(resolve, decision, format='json').json()['data'], result.json()['data'])
        self.assertEqual(reviewer_client.post(active_scope, decision, format='json').json()['data'], result.json()['data'])
        self.assertEqual(reviewer_client.post(wrong_scope, decision, format='json').status_code, 404)


class InstitutionalBirthCorrectionTests(BaseParto, TestCase):
    zona = ZoneInfo('America/Mexico_City')

    def setUp(self):
        self.preparar()
        self.birth_sequence = 0
        now = timezone.now()
        self.association = Association.objects.create(name='Asociación API-025 QA')
        self.affiliation = Afiliacion.objects.create(
            ranch=self.rancho, association=self.association, status='ACTIVE',
            active_from=now - timedelta(days=2), requested_at=now - timedelta(days=3),
            requested_by=self.duena, terms_version='qa-api025-v1',
        )
        self.reviewer, self.reviewer_client = self.create_reviewer(self.association)

    def create_reviewer(self, association):
        reviewer = get_user_model().objects.create_user(
            nombre='Revisor API-025 QA', phone='+12025550879', phone_verified=True,
        )
        client = APIClient()
        authenticate_client(client, reviewer)
        Vinculo.objects.create(
            user=reviewer, scope_type='ASSOCIATION', association=association,
            profile='ASSOCIATION_ADMIN', permissions=[PermissionCode.CORRECTION_RESOLVE.value],
            valid_from=timezone.now() - timedelta(days=1),
        )
        return reviewer, client

    def create_birth(self, folio, **child_values):
        self.birth_sequence += 1
        affiliation_active = self.affiliation.status == 'ACTIVE'
        if affiliation_active:
            Afiliacion.objects.filter(pk=self.affiliation.pk).update(status='ENDED', ended_at=timezone.now())
        body = self.cuerpo([ficha(folio, **child_values)], fecha_efectiva=f'2026-11-{10 + self.birth_sequence:02d}')
        result = self.confirmar(body)
        birth = Parto.objects.get(pk=result['data']['id'])
        if affiliation_active:
            Parto.objects.filter(pk=birth.pk).update(created_at=timezone.now())
            Afiliacion.objects.filter(pk=self.affiliation.pk).update(status='ACTIVE', ended_at=None)
            self.affiliation.refresh_from_db()
            birth.refresh_from_db()
        return birth

    def test_completing_protected_catalog_fields_reuses_the_resolvable_birth_workflow(self):
        AnimalCatalogValue.objects.create(kind='COLOR', code='NO_IDENTIFICADO', version='1.0', label='No identificado')
        missing = {'field': 'color_codigo', 'motivo': 'Color pendiente de confirmar en campo.',
                   'responsable_id': str(self.duena.public_id)}
        birth = self.create_birth('CRIA-COLOR', sexo='UNDETERMINED', color_codigo='NO_IDENTIFICADO', faltantes=[missing])
        child = birth.crias.get().animal
        self.assertEqual(child.registry_status, 'PROVISIONAL')
        completion = self.client.post(f'{self.raiz}/animals/{child.pk}/completions/', {
            'operation_id': str(uuid4()), 'base_version': child.version, 'values': {'sexo': 'FEMALE'},
            'motivo': 'Color corroborado por el responsable de campo.',
        }, format='json')
        self.assertEqual(completion.status_code, 409, completion.content)
        self.assertEqual(completion.json()['error']['code'], 'STATE_CONFLICT')
        self.assertFalse(ParentageChangeRequest.objects.exists())
        proposal = self.request_body(birth)
        proposal['proposed_changes'] = [{'field': 'crias', 'value': [
            {'animal_id': str(child.pk), 'base_version': child.version, 'color_codigo': 'BLANCO', 'sexo': 'FEMALE'},
        ]}]
        created = self.client.post(f'{self.raiz}/correction-requests/', proposal, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        decision, _ = self.resolve(created.json()['data'], birth, 'APPROVE')
        self.assertEqual(decision.status_code, 200, decision.content)
        child.refresh_from_db()
        self.assertEqual(child.color_code, 'BLANCO')
        self.assertEqual(child.sex, 'FEMALE')
        self.assertEqual(child.registry_status, 'EVIDENCE_PENDING')
        self.assertEqual(child.faltantes.get(field='color_codigo').status, 'RESOLVED')

    def request_body(self, birth, *, operation_id=None, resource_version=None, value='2026-11-09', reason=None):
        return {
            'operation_id': str(operation_id or uuid4()),
            'kind': 'BIRTH_CORRECTION',
            'resource_id': str(birth.pk),
            'resource_version': birth.version if resource_version is None else resource_version,
            'proposed_changes': [{'field': 'fecha_efectiva', 'value': value}],
            'motivo': reason or 'Corrección contrastada con el registro del parto.',
            'sin_evidencia_motivo': 'El registro antiguo no conserva una fotografía recuperable.',
        }

    def create_request(self, birth, **changes):
        response = self.client.post(
            f'{self.raiz}/correction-requests/', self.request_body(birth, **changes), format='json',
        )
        self.assertEqual(response.status_code, 201, response.content)
        return response, response.json()['data']

    def resolve(self, request_data, birth, decision, *, client=None, reason=None, operation_id=None):
        body = {
            'decision': decision,
            'operation_id': str(operation_id or uuid4()),
            'base_version': request_data['version'],
            'resource_version': birth.version,
            'motivo': reason or ('Revisión aprobada con evidencia suficiente.' if decision == 'APPROVE'
                                 else 'Rechazada: la evidencia no confirma el dato propuesto.'),
        }
        response = (client or self.reviewer_client).post(
            f'{self.raiz}/correction-requests/{request_data["id"]}/resolve/', body, format='json',
        )
        return response, body

    def cancel(self, request_data, *, client=None, reason=None, operation_id=None):
        body = {
            'operation_id': str(operation_id or uuid4()),
            'base_version': request_data['version'],
            'motivo': reason or 'El solicitante retira esta propuesta pendiente.',
        }
        response = (client or self.client).post(
            f'{self.raiz}/correction-requests/{request_data["id"]}/cancel/', body, format='json',
        )
        return response, body

    def birth_snapshot(self, birth):
        offspring_ids = list(CriaParto.objects.filter(birth=birth).order_by('pk').values_list('animal_id', flat=True))
        return {
            'birth': Parto.objects.filter(pk=birth.pk).values().get(),
            'offspring_links': list(CriaParto.objects.filter(birth=birth).order_by('pk').values()),
            'offspring': list(Animal.objects.filter(pk__in=offspring_ids).order_by('pk').values()),
            'stays': list(EstanciaAnimal.objects.filter(animal_id__in=offspring_ids).order_by('pk').values()),
            'measurements': list(Medicion.objects.filter(animal_id__in=offspring_ids).order_by('pk').values()),
        }

    def make_other_requester(self):
        user = get_user_model().objects.create_user(
            nombre='Otro solicitante API-025 QA', phone='+12025550880', phone_verified=True,
        )
        Vinculo.objects.create(
            user=user, ranch=self.rancho, scope_type='RANCH', profile='OWNER',
            permissions=OWNER_PERMISSIONS, valid_from=timezone.now() - timedelta(days=1),
        )
        client = APIClient()
        authenticate_client(client, user)
        return user, client

    def assert_state_conflict(self, response):
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['error']['code'], 'STATE_CONFLICT')

    def test_a13_cancel_reject_and_approve_preserve_or_apply_the_original(self):
        birth = self.create_birth('A13-CIERRE')
        original = self.birth_snapshot(birth)

        _, cancel_request = self.create_request(birth, value='2026-11-08')
        self.assertEqual(cancel_request['status'], 'PENDING')
        self.assertEqual(self.birth_snapshot(birth), original)
        cancelled, _ = self.cancel(cancel_request)
        self.assertEqual(cancelled.status_code, 200, cancelled.content)
        self.assertEqual(cancelled.json()['data']['status'], 'CANCELLED')
        self.assertEqual(self.birth_snapshot(birth), original)

        _, reject_request = self.create_request(birth, value='2026-11-07')
        self.assertEqual(reject_request['status'], 'PENDING')
        self.assertEqual(self.birth_snapshot(birth), original)
        rejection_reason = 'Rechazada porque el expediente contradice la fecha solicitada.'
        rejected, _ = self.resolve(reject_request, birth, 'REJECT', reason=rejection_reason)
        self.assertEqual(rejected.status_code, 200, rejected.content)
        self.assertEqual(rejected.json()['data']['request']['status'], 'REJECTED')
        self.assertEqual(rejected.json()['data']['request']['resolution_reason'], rejection_reason)
        self.assertEqual(self.birth_snapshot(birth), original)

        _, approve_request = self.create_request(birth, value='2026-11-06')
        self.assertEqual(approve_request['status'], 'PENDING')
        self.assertEqual(self.birth_snapshot(birth), original)
        approved, _ = self.resolve(approve_request, birth, 'APPROVE')
        self.assertEqual(approved.status_code, 200, approved.content)
        self.assertEqual(approved.json()['data']['request']['status'], 'APPROVED')
        birth.refresh_from_db()
        self.assertEqual((birth.effective_date.isoformat(), birth.version), ('2026-11-06', 2))
        self.assertNotEqual(self.birth_snapshot(birth), original)
        self.assertEqual(Parto.objects.get(pk=birth.pk).version, 2)

    def test_only_the_original_requester_can_cancel_and_terminal_states_block_every_transition(self):
        _, other_client = self.make_other_requester()
        birth = self.create_birth('ESTADOS-CANCEL')
        _, request_data = self.create_request(birth)
        denied, _ = self.cancel(request_data, client=other_client)
        self.assertIn(denied.status_code, (403, 404), denied.content)
        self.assertEqual(BirthCorrectionRequest.objects.get(pk=request_data['id']).status, 'PENDING')
        self.assertEqual(Auditoria.objects.filter(resource_id=request_data['id'], action='CANCEL').count(), 0)

        for index, final_status in enumerate(('APPROVED', 'REJECTED', 'CANCELLED')):
            with self.subTest(final_status=final_status):
                birth = self.create_birth(f'ESTADO-FINAL-{index}')
                _, pending = self.create_request(birth)
                if final_status == 'CANCELLED':
                    result, _ = self.cancel(pending)
                    self.assertEqual(result.status_code, 200, result.content)
                else:
                    decision = 'APPROVE' if final_status == 'APPROVED' else 'REJECT'
                    result, _ = self.resolve(pending, birth, decision)
                    self.assertEqual(result.status_code, 200, result.content)
                row = BirthCorrectionRequest.objects.get(pk=pending['id'])
                self.assertEqual(row.status, final_status)
                terminal = birth_requests.data(row)
                for action in ('cancel', 'approve', 'reject'):
                    if action == 'cancel':
                        attempted, _ = self.cancel(terminal, operation_id=uuid4())
                    else:
                        attempted, _ = self.resolve(terminal, birth, action.upper(), operation_id=uuid4())
                    self.assert_state_conflict(attempted)
                row.refresh_from_db()
                self.assertEqual(row.status, final_status)

    def test_stale_resource_version_is_rejected_when_creating_or_approving(self):
        stale_birth = self.create_birth('VERSION-CREATE')
        Parto.objects.filter(pk=stale_birth.pk).update(version=2)
        stale_birth.refresh_from_db()
        stale_create = self.client.post(
            f'{self.raiz}/correction-requests/',
            self.request_body(stale_birth, resource_version=1), format='json',
        )
        self.assertEqual(stale_create.status_code, 409, stale_create.content)
        self.assertEqual(stale_create.json()['error']['code'], 'VERSION_CONFLICT')
        self.assertFalse(BirthCorrectionRequest.objects.filter(birth=stale_birth).exists())

        birth = self.create_birth('VERSION-RESOLVE')
        _, request_data = self.create_request(birth)
        Parto.objects.filter(pk=birth.pk).update(version=2, effective_date='2026-11-12')
        birth.refresh_from_db()
        changed_snapshot = self.birth_snapshot(birth)
        response, _ = self.resolve(request_data, birth, 'APPROVE')
        self.assertEqual(response.status_code, 409, response.content)
        self.assertEqual(response.json()['error']['code'], 'VERSION_CONFLICT')
        row = BirthCorrectionRequest.objects.get(pk=request_data['id'])
        self.assertEqual(row.status, 'PENDING')
        self.assertEqual(self.birth_snapshot(birth), changed_snapshot)

    def test_pending_request_replay_is_idempotent_and_changed_content_conflicts(self):
        birth = self.create_birth('REPLAY-PENDING')
        body = self.request_body(birth)
        first = self.client.post(f'{self.raiz}/correction-requests/', body, format='json')
        self.assertEqual(first.status_code, 201, first.content)
        replay = self.client.post(f'{self.raiz}/correction-requests/', body, format='json')
        self.assertEqual(replay.status_code, 201, replay.content)
        self.assertEqual(replay.json()['data'], first.json()['data'])
        self.assertEqual(replay.json()['meta']['receipt'], first.json()['meta']['receipt'])
        self.assertEqual(BirthCorrectionRequest.objects.filter(birth=birth).count(), 1)

        changed = {**body, 'motivo': 'Cambio de contenido en el reintento de la misma solicitud.'}
        conflict = self.client.post(f'{self.raiz}/correction-requests/', changed, format='json')
        self.assertEqual(conflict.status_code, 409, conflict.content)
        self.assertEqual(conflict.json()['error']['code'], 'IDEMPOTENCY_CONFLICT')
        self.assertEqual(BirthCorrectionRequest.objects.filter(birth=birth).count(), 1)
        self.assertEqual(BirthCorrectionRequest.objects.get(birth=birth).status, 'PENDING')

    @override_settings(AFFILIATION_NON_WORKING_DAYS=('2026-12-01',))
    def test_serialized_attention_reminder_and_escalation_cross_weekend_and_configured_holiday(self):
        birth = self.create_birth('ALERTAS-HABILES')
        _, request_data = self.create_request(birth)
        row = BirthCorrectionRequest.objects.get(pk=request_data['id'])
        submitted_at = datetime(2026, 11, 27, 12, 0, tzinfo=self.zona)
        BirthCorrectionRequest.objects.filter(pk=row.pk).update(created_at=submitted_at)
        row.refresh_from_db()

        early = birth_requests.data(row, now=datetime(2026, 12, 1, 23, 59, tzinfo=self.zona))
        self.assertEqual(early['attention_due_at'], '2026-12-04T00:00:00-06:00')
        self.assertFalse(early['attention_overdue'])
        self.assertFalse(early['reminder_due'])
        self.assertFalse(early['escalation_due'])

        reminder = birth_requests.data(row, now=datetime(2026, 12, 2, 0, 0, tzinfo=self.zona))
        self.assertTrue(reminder['reminder_due'])
        self.assertFalse(reminder['attention_overdue'])
        self.assertFalse(reminder['escalation_due'])

        attention = birth_requests.data(row, now=datetime(2026, 12, 4, 0, 0, tzinfo=self.zona))
        self.assertEqual(attention['attention_due_at'], '2026-12-04T00:00:00-06:00')
        self.assertTrue(attention['attention_overdue'])
        self.assertFalse(attention['escalation_due'])

        escalation = birth_requests.data(row, now=datetime(2026, 12, 7, 0, 0, tzinfo=self.zona))
        self.assertTrue(escalation['reminder_due'])
        self.assertTrue(escalation['attention_overdue'])
        self.assertTrue(escalation['escalation_due'])

    def test_real_birth_correction_audit_records_actor_scope_reason_versions_and_times(self):
        cases = (
            ('AUDIT-APPROVE', 'APPROVE', 'Aprobada tras cotejar el registro central del nacimiento.', 'RESOLVE'),
            ('AUDIT-REJECT', 'REJECT', 'Rechazada porque el dato no coincide con el expediente.', 'RESOLVE'),
            ('AUDIT-CANCEL', 'CANCEL', 'El solicitante retira la propuesta antes de revisión.', 'CANCEL'),
        )
        for folio, transition, reason, action in cases:
            with self.subTest(transition=transition):
                birth = self.create_birth(folio)
                created, request_data = self.create_request(birth)
                row_id = request_data['id']
                create_event = Auditoria.objects.get(
                    resource_type='BirthCorrectionRequest', resource_id=row_id, action='CREATE',
                )
                create_operation = Operacion.objects.get(
                    author=self.duena, operation_id=created.json()['meta']['receipt']['operation_id'],
                )
                self.assertEqual(create_event.actor_id, self.duena.pk)
                self.assertEqual(create_event.scope, f'ranch:{self.rancho.pk}')
                self.assertEqual(create_event.reason, request_data['motivo'])
                self.assertIsNone(create_event.before_version)
                self.assertEqual(create_event.after_version, request_data['version'])
                self.assertEqual(create_event.operation.operation_id, create_operation.operation_id)
                self.assertEqual(str(create_event.request_id), created.json()['meta']['request_id'])
                self.assertIsNotNone(create_event.recorded_at)
                self.assertLessEqual(create_event.recorded_at, timezone.now())
                row = BirthCorrectionRequest.objects.get(pk=row_id)
                self.assertIsNotNone(row.created_at)

                if transition == 'CANCEL':
                    result, body = self.cancel(request_data, reason=reason)
                    actor = self.duena
                else:
                    result, body = self.resolve(request_data, birth, transition, reason=reason)
                    actor = self.reviewer
                self.assertEqual(result.status_code, 200, result.content)
                event = Auditoria.objects.get(
                    resource_type='BirthCorrectionRequest', resource_id=row_id, action=action,
                    operation__operation_id=body['operation_id'],
                )
                row.refresh_from_db()
                self.assertEqual(event.actor_id, actor.pk)
                self.assertEqual(event.scope, f'ranch:{self.rancho.pk}')
                self.assertEqual(event.reason, reason)
                self.assertEqual((event.before_version, event.after_version), (1, 2))
                self.assertEqual(str(event.operation.operation_id), body['operation_id'])
                self.assertEqual(str(event.request_id), result.json()['meta']['request_id'])
                self.assertIsNotNone(row.created_at)
                self.assertIsNotNone(row.resolved_at)
                self.assertIsNotNone(event.recorded_at)
                self.assertLessEqual(event.recorded_at, timezone.now())
                self.assertEqual(row.resolved_by_id, actor.pk)
                self.assertEqual(row.decision_reason, reason)
                self.assertEqual(row.status, 'CANCELLED' if transition == 'CANCEL' else
                                 ('APPROVED' if transition == 'APPROVE' else 'REJECTED'))

    def test_a15_institutional_request_and_access_end_when_affiliation_ends(self):
        birth = self.create_birth('A15-DURANTE')
        _, request_data = self.create_request(birth, value='2026-11-09')
        self.assertEqual(request_data['status'], 'PENDING')
        approved, _ = self.resolve(request_data, birth, 'APPROVE')
        self.assertEqual(approved.status_code, 200, approved.content)

        ended_at = timezone.now()
        Afiliacion.objects.filter(pk=self.affiliation.pk).update(status='ENDED', ended_at=ended_at)
        self.affiliation.refresh_from_db()
        self.assertEqual(self.affiliation.status, 'ENDED')

        direct = {
            'operation_id': str(uuid4()), 'base_version': 2,
            'changes': [{'field': 'hora_efectiva', 'value': '21:00:00Z'}],
            'motivo': 'Se verificó la hora después de finalizar la afiliación.',
            'sin_evidencia_motivo': 'El registro histórico no conserva una fotografía recuperable.',
        }
        direct_response = self.client.post(f'{self.raiz}/births/{birth.pk}/corrections/', direct, format='json')
        self.assertEqual(direct_response.status_code, 200, direct_response.content)
        self.assertEqual(direct_response.json()['data']['version'], 3)

        new_birth = self.create_birth('A15-DESPUES')
        prohibited = self.client.post(
            f'{self.raiz}/correction-requests/', self.request_body(new_birth), format='json',
        )
        self.assertEqual(prohibited.status_code, 409, prohibited.content)
        self.assertEqual(prohibited.json()['error']['code'], 'STATE_CONFLICT')
        self.assertFalse(BirthCorrectionRequest.objects.filter(birth=new_birth).exists())

        inbox = self.reviewer_client.get(
            f'/api/v1/associations/{self.association.pk}/correction-requests/?ranch_id={self.rancho.pk}',
        )
        self.assertEqual(inbox.status_code, 404, inbox.content)
        self.assertNotIn(str(new_birth.pk), inbox.content.decode())
