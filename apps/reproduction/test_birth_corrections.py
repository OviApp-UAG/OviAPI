from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PermissionCode
from apps.accounts.test_helpers import authenticate_client
from apps.animals.models import Medicion
from apps.associations.models import Afiliacion, Association
from apps.auditing.models import Auditoria
from apps.ranches.models import Vinculo
from apps.synchronization.models import Operacion
from .models import Parto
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
