"""API-045: muerte, corrección y anulación autorizada (RF-16, RF-17, RNF-08; REGLAS 7.2; A-20, A-26)."""

from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG, PermissionCode
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalFact, Parentage
from apps.animals.models import Animal
from apps.associations.models import Afiliacion, Association
from apps.auditing.models import Auditoria
from apps.health.death_models import DeathCorrectionRequest
from apps.health.models import HealthProduct
from apps.ranches.models import Vinculo

from .test_salidas_api046 import DAY, SalidasCase

CAUSE = 'Neumonía confirmada por necropsia'


class MuerteCase(SalidasCase):
    def death(self, animal=None, status=201, day=DAY, client=None, **data):
        animal = animal or self.animal
        data.setdefault('motivo', ...)
        return self.call('post', self.animal_url(animal, 'deaths/'), status, client=client,
                         fecha_efectiva=day.isoformat(), responsable_id=str(self.owner.public_id), **data)

    def deaths(self, animal=None):
        return self.call('get', self.animal_url(animal or self.animal, 'deaths/'), 200)['data']

    def correct(self, death, status=200, client=None, **data):
        data.setdefault('base_version', AnimalFact.objects.get(pk=death['id']).version)
        return self.call('post', self.animal_url(self.animal, f"deaths/{death['id']}/corrections/"), status,
                         client=client, motivo='Corrección documentada de la muerte', **data)

    def annul(self, death, status=200, client=None, operation_id=None, **data):
        data.setdefault('base_version', AnimalFact.objects.get(pk=death['id']).version)
        return self.call('post', self.animal_url(self.animal, f"deaths/{death['id']}/annul/"), status, client=client,
                         motivo='Se registró la muerte del animal equivocado', operation_id=operation_id or str(uuid4()),
                         **data)

    def corrector(self):
        """Trabajador con permiso de corrección (perfil 1.1, `animal.edit_direct`)."""
        user = get_user_model().objects.create_user(nombre='Corrector QA', phone='+13125550177', phone_verified=True)
        Vinculo.objects.create(
            user=user, ranch=self.ranch, scope_type='RANCH', profile='WORKER', status='ACTIVE', profile_version='1.1',
            permissions=[p.value for p in PROFILE_CATALOG['1.1']['WORKER'].max_permissions],
            valid_from=timezone.now() - timedelta(days=1),
        )
        client = APIClient()
        authenticate_client(client, user)
        return user, client


class CapturaTests(MuerteCase):
    """Exigir fecha y responsable, aceptar causa Pendiente y no incluir foto."""

    def test_requires_date_and_responsible(self):
        url = self.animal_url(self.animal, 'deaths/')
        for missing in ('fecha_efectiva', 'responsable_id'):
            body = {'operation_id': str(uuid4()), 'fecha_efectiva': DAY.isoformat(),
                    'responsable_id': str(self.owner.public_id)}
            del body[missing]
            response = self.client.post(url, body, format='json')
            self.assertEqual(response.status_code, 400, response.content)
            self.assertIn(missing, {item['field'] for item in response.json()['error']['details']})
        self.assertFalse(AnimalFact.objects.filter(kind='DEATH').exists())

    def test_non_text_date_is_a_validation_error_not_a_server_error(self):
        self.call('post', self.animal_url(self.animal, 'deaths/'), 400, fecha_efectiva=20261120,
                  responsable_id=str(self.owner.public_id))

    def test_cause_may_stay_pending_and_capture_reason_is_not_a_cause(self):
        data = self.death(motivo='Encontrada en el corral al amanecer')['data']
        self.assertEqual((data['tipo'], data['causa'], data['causa_pendiente']), ('DEATH', None, True))
        self.assertEqual(data['responsable_id'], str(self.owner.public_id))
        self.assertEqual(data['precision'], 'FECHA')
        self.assertIsNone(data['hora_efectiva'])

    def test_known_time_is_kept_with_its_precision(self):
        data = self.death(hora_efectiva='06:30:00-06:00', causa=CAUSE)['data']
        self.assertEqual((data['precision'], data['causa'], data['causa_pendiente']), ('HORA', CAUSE, False))
        self.assertTrue(data['hora_efectiva'].startswith('06:30'))

    def test_registration_photo_is_not_accepted(self):
        file = self.document(self.animal)
        self.death(status=400, evidence_ids=[str(file.pk)])
        self.assertFalse(AnimalFact.objects.filter(kind='DEATH').exists())

    def test_dead_or_exited_animal_cannot_die_again_or_before_a_later_exit(self):
        self.death()
        self.death(status=409, day=DAY + timedelta(days=1))
        other, _ = self.seed_second()
        self.exit([other], 'DONACION', day=DAY)
        self.death(other, status=404, day=DAY + timedelta(days=1))
        self.assertEqual(AnimalFact.objects.filter(kind='DEATH').count(), 1)

    def test_missing_animal_may_be_found_dead_but_not_backdated_before_the_report(self):
        self.fact(self.animal, 'missing-reports')
        self.death(status=409, day=DAY - timedelta(days=1))
        self.death(day=DAY + timedelta(days=2))
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'DEAD')

    def seed_second(self):
        from .test_integrated_domains import seed_animal
        return seed_animal(self.owner, self.ranch, 'S-2')

    def treatment_at(self, hour, status):
        product, _ = HealthProduct.objects.get_or_create(name='Producto QA', kind='OTHER', unit='mL')
        return self.call('post', self.animal_url(self.animal, 'treatments/'), status,
                         fecha_efectiva=DAY.isoformat(), hora_efectiva=hour,
                         producto_id=str(product.identity), producto_version=1,
                         responsable_id=str(self.owner.public_id), cantidad=2, unidad='mL',
                         via='ORAL', motivo='Aplicación de dato sintético para el ensayo')

    def test_treatment_at_known_later_hour_conflicts_with_death(self):
        self.death(hora_efectiva='10:00:00-06:00')
        self.treatment_at('12:00:00-06:00', 409)
        self.treatment_at('09:00:00-06:00', 201)

    def test_cannot_move_death_before_an_existing_treatment_on_same_day(self):
        self.treatment_at('12:00:00-06:00', 201)
        death = self.death(hora_efectiva='14:00:00-06:00')['data']
        self.correct(death, status=409, fecha_efectiva=DAY.isoformat(), hora_efectiva='10:00:00-06:00')
        self.assertEqual(self.deaths()[0]['hora_efectiva'], '14:00:00')


class RetiroTests(MuerteCase):
    """Retirar del vivo por fecha efectiva conservando ficha y descendencia."""

    def test_leaves_live_inventory_from_effective_date_only(self):
        self.death(causa=CAUSE)
        before, after = self.inventory(DAY - timedelta(days=1)), self.inventory(DAY)
        self.assertIn(str(self.animal.pk), before['animales'])
        self.assertNotIn(str(self.animal.pk), after['animales'])
        self.assertIn(str(self.animal.pk), after['muertos'])

    def test_record_history_and_offspring_are_kept(self):
        from .test_integrated_domains import seed_animal
        child, _ = seed_animal(self.owner, self.ranch, 'S-HIJA')
        Parentage.objects.create(created_by=self.owner, updated_by=self.owner, ranch=self.ranch, animal=child,
                                 role='MOTHER', kind='INTERNAL', parent=self.animal, certainty='DECLARED')
        death = self.death()['data']
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'DEAD')
        self.assertTrue(Animal.objects.filter(pk=self.animal.pk).exists())
        self.assertTrue(Parentage.objects.filter(animal=child, parent=self.animal, active=True).exists())
        self.assertEqual(self.detail(child)['estado_inventario'], 'ACTIVE')
        self.assertEqual([row['id'] for row in self.deaths()], [death['id']])

    def reconciliation(self, start, end):
        return self.call('get', f'{self.root}/inventory/', 200, fecha_corte=end.isoformat(), fecha_desde=start.isoformat(),
                         fecha_hasta=end.isoformat())['data']['conciliacion']

    def test_period_reconciliation_counts_death_once_and_annulment_removes_it(self):
        """A-20/A-26: la muerte entra una vez en la conciliación y la anulación la retira sin duplicar al animal."""
        start, end = DAY - timedelta(days=5), DAY + timedelta(days=5)
        before = self.reconciliation(start, end)
        death = self.death()['data']
        after = self.reconciliation(start, end)
        self.assertEqual((after['muertes'], after['final'], after['en_riesgo']),
                         (before['muertes'] + 1, before['final'] - 1, before['en_riesgo']))
        self.assertEqual(after['listas']['muertes'], [str(self.animal.pk)])
        self.assertEqual(after['inicio'] + after['entradas'] - after['muertes'] - after['salidas'] - after['extravios'],
                         after['final'])
        self.annul(death)
        self.annul(death, status=409)
        self.assertEqual(self.reconciliation(start, end), before)


class IndependienteTests(MuerteCase):
    """Rancho independiente: corrigen y anulan dueño o trabajador corrector; anular no reanima dos veces."""

    def test_owner_annuls_once_and_animal_returns_to_previous_state(self):
        death = self.death()['data']
        result = self.annul(death)['data']
        self.assertTrue(result['anulada'])
        self.assertEqual(result['anulada_por']['id'], str(self.owner.public_id))
        self.assertEqual(result['motivo_anulacion'], 'Se registró la muerte del animal equivocado')
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'ACTIVE')
        self.assertIn(str(self.animal.pk), self.inventory(DAY)['animales'])
        # La muerte original se conserva marcada en la historia.
        listed = self.deaths()
        self.assertEqual((len(listed), listed[0]['anulada']), (1, True))
        self.assertTrue(Auditoria.objects.filter(resource_id=death['id'], action='ANNUL').exists())

    def test_repeating_annulment_does_not_revive_twice(self):
        death = self.death()['data']
        operation = str(uuid4())
        first = self.annul(death, operation_id=operation)
        version = AnimalFact.objects.get(pk=death['id']).version
        # Mismo botón: repetición idempotente del mismo acuse, sin otra anulación.
        replay = self.annul(death, operation_id=operation, base_version=version - 1)
        self.assertEqual(replay['data'], first['data'])
        # Otro intento nuevo: conflicto, no una segunda reanimación.
        self.annul(death, status=409)
        self.assertEqual(Auditoria.objects.filter(resource_id=death['id'], action='ANNUL').count(), 1)
        self.assertEqual(Animal.objects.filter(pk=self.animal.pk).count(), 1)
        self.assertEqual(self.inventory(DAY)['animales'].count(str(self.animal.pk)), 1)

    def test_annulment_restores_missing_not_alive_when_it_was_missing(self):
        self.fact(self.animal, 'missing-reports')
        death = self.death(day=DAY + timedelta(days=1))['data']
        self.annul(death)
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'MISSING')

    def test_stale_version_conflicts(self):
        death = self.death()['data']
        self.annul(death, status=409, base_version=death['version'] + 1)
        self.assertFalse(AnimalFact.objects.get(pk=death['id']).annulled)

    def test_corrector_worker_corrects_date_and_cause_and_plain_worker_cannot(self):
        death = self.death(causa='Causa capturada con error')['data']
        _, plain = self.worker()
        self.correct(death, status=403, client=plain, causa=CAUSE)
        _, corrector = self.corrector()
        new_day = DAY - timedelta(days=2)
        result = self.correct(death, client=corrector, causa=CAUSE, fecha_efectiva=new_day.isoformat())['data']
        self.assertEqual((result['causa'], result['fecha_efectiva']), (CAUSE, new_day.isoformat()))
        self.assertIn(str(self.animal.pk), self.inventory(new_day)['muertos'])
        audit = Auditoria.objects.get(resource_id=death['id'], action='CORRECT')
        self.assertEqual(audit.reason, 'Corrección documentada de la muerte')

    def test_corrector_worker_annuls(self):
        death = self.death()['data']
        _, corrector = self.corrector()
        self.annul(death, client=corrector)
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'ACTIVE')

    def test_completing_pending_cause_keeps_animal_dead(self):
        death = self.death()['data']
        _, worker = self.worker()
        result = self.correct(death, client=worker, causa=CAUSE)['data']
        self.assertEqual((result['causa'], result['causa_pendiente'], result['anulada']), (CAUSE, False, False))
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'DEAD')

    def test_correction_cannot_backdate_before_a_later_fact_or_into_the_future(self):
        self.fact(self.animal, 'missing-reports')
        death = self.death(day=DAY + timedelta(days=2))['data']
        self.correct(death, status=409, fecha_efectiva=(DAY - timedelta(days=1)).isoformat())
        self.correct(death, status=400, fecha_efectiva=(timezone.localdate() + timedelta(days=2)).isoformat())
        self.assertEqual(AnimalFact.objects.get(pk=death['id']).effective_date, DAY + timedelta(days=2))

    def test_annulled_death_is_not_corrected(self):
        death = self.death()['data']
        self.annul(death)
        self.correct(death, status=409, causa=CAUSE)


class AfiliadoTests(MuerteCase):
    """Rancho afiliado: la asociación corrige o anula por solicitud; la ruta directa responde 409."""

    def setUp(self):
        super().setUp()
        self.affiliation = Afiliacion.objects.create(
            ranch=self.ranch, association=Association.objects.create(name='API-045 QA'), status='ACTIVE',
            active_from=timezone.now() - timedelta(days=1), requested_at=timezone.now() - timedelta(days=2),
            requested_by=self.owner, terms_version='qa',
        )
        self.reviewer = get_user_model().objects.create_user(nombre='Revisora QA 045', phone='+12025550845',
                                                             phone_verified=True)
        self.reviewer_link = Vinculo.objects.create(
            user=self.reviewer, scope_type='ASSOCIATION', association=self.affiliation.association,
            profile='ASSOCIATION_ADMIN', permissions=[PermissionCode.CORRECTION_RESOLVE.value],
            valid_from=timezone.now() - timedelta(days=1),
        )
        self.reviewer_client = APIClient()
        authenticate_client(self.reviewer_client, self.reviewer)
        self.collection = f'{self.root}/correction-requests/'

    def request(self, death, kind, status=201, client=None, **data):
        data.setdefault('sin_evidencia_motivo', 'No hay documento adicional disponible')
        return self.call('post', self.collection, status, client=client, kind=kind, resource_id=death['id'],
                         resource_version=AnimalFact.objects.get(pk=death['id']).version,
                         motivo='Solicitud documentada sobre la muerte', **data)

    def resolve(self, row, decision='APPROVE', status=200, client=None):
        return self.call('post', f"{self.collection}{row['id']}/resolve/", status, client=client or self.reviewer_client,
                         base_version=row['version'], decision=decision,
                         resource_version=AnimalFact.objects.get(pk=row['resource_id']).version,
                         motivo='Resolución institucional revisada')

    def test_direct_correction_and_annulment_conflict(self):
        death = self.death(causa='Causa capturada con error')['data']
        self.correct(death, status=409, causa=CAUSE)
        self.annul(death, status=409)
        fact = AnimalFact.objects.get(pk=death['id'])
        self.assertEqual((fact.reason, fact.annulled), ('Causa capturada con error', False))

    def test_association_approves_annulment_once(self):
        death = self.death()['data']
        row = self.request(death, 'DEATH_ANNULMENT')['data']
        self.assertEqual((row['kind'], row['status'], row['association_id']),
                         ('DEATH_ANNULMENT', 'PENDING', str(self.affiliation.association_id)))
        # Pendiente: el animal sigue muerto y no se acepta otra solicitud abierta.
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'DEAD')
        self.request(death, 'DEATH_ANNULMENT', status=409)
        result = self.resolve(row)['data']
        self.assertEqual((result['request']['status'], result['resource']['anulada']), ('APPROVED', True))
        self.assertEqual(result['resource']['anulada_por']['id'], str(self.reviewer.public_id))
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'ACTIVE')
        # Ni resolver otra vez ni pedir otra anulación reaniman dos veces.
        self.resolve({**row, 'version': row['version'] + 1}, status=409)
        self.request(death, 'DEATH_ANNULMENT', status=409)

    def test_association_approves_correction_limited_to_the_death(self):
        death = self.death(causa='Causa capturada con error')['data']
        new_day = DAY - timedelta(days=1)
        self.request(death, 'DEATH_CORRECTION', status=400, proposed_changes={'sexo': 'MALE'})
        row = self.request(death, 'DEATH_CORRECTION', proposed_changes={'causa': CAUSE,
                                                                        'fecha_efectiva': new_day.isoformat()})['data']
        result = self.resolve(row)['data']['resource']
        self.assertEqual((result['causa'], result['fecha_efectiva']), (CAUSE, new_day.isoformat()))

    def test_rejection_leaves_death_untouched(self):
        death = self.death()['data']
        row = self.request(death, 'DEATH_ANNULMENT')['data']
        result = self.resolve(row, decision='REJECT')['data']
        self.assertEqual((result['request']['status'], result['resource']), ('REJECTED', None))
        self.assertFalse(AnimalFact.objects.get(pk=death['id']).annulled)

    def test_owner_cannot_resolve_and_requester_sees_only_own_requests(self):
        death = self.death()['data']
        row = self.request(death, 'DEATH_ANNULMENT')['data']
        response = self.client.post(f"{self.collection}{row['id']}/resolve/", {
            'operation_id': str(uuid4()), 'base_version': row['version'], 'decision': 'APPROVE',
            'resource_version': death['version'], 'motivo': 'Intento de autoaprobación'}, format='json')
        self.assertIn(response.status_code, (403, 404))
        self.assertFalse(AnimalFact.objects.get(pk=death['id']).annulled)
        listed = self.call('get', self.collection, 200, kind='DEATH_ANNULMENT')['data']
        self.assertEqual([item['id'] for item in listed], [row['id']])
        worklist = self.call('get', f'/api/v1/associations/{self.affiliation.association_id}/correction-requests/', 200,
                             client=self.reviewer_client, kind='DEATH_ANNULMENT')['data']
        self.assertEqual([item['id'] for item in worklist], [row['id']])

    def test_requester_cancels_pending_request(self):
        death = self.death()['data']
        row = self.request(death, 'DEATH_ANNULMENT')['data']
        result = self.call('post', f"{self.collection}{row['id']}/cancel/", 200, base_version=row['version'],
                           motivo='Ya no se requiere la anulación')['data']
        self.assertEqual(result['status'], 'CANCELLED')
        self.assertFalse(AnimalFact.objects.get(pk=death['id']).annulled)

    def test_pending_cause_is_completed_without_a_request(self):
        death = self.death()['data']
        result = self.correct(death, causa=CAUSE)['data']
        self.assertEqual((result['causa'], self.detail(self.animal)['estado_inventario']), (CAUSE, 'DEAD'))

    def test_death_from_before_the_affiliation_is_corrected_directly(self):
        death = self.death()['data']
        AnimalFact.objects.filter(pk=death['id']).update(created_at=self.affiliation.active_from - timedelta(days=1))
        self.request(death, 'DEATH_ANNULMENT', status=409)
        self.annul(death)
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'ACTIVE')

    def test_affiliation_end_closes_pending_request(self):
        from apps.associations.services import _remitir_tramites_productivos
        death = self.death()['data']
        row = self.request(death, 'DEATH_ANNULMENT')['data']
        _remitir_tramites_productivos(self.affiliation, timezone.now())
        self.assertEqual(DeathCorrectionRequest.objects.get(pk=row['id']).status, 'CANCELLED')
        self.assertFalse(AnimalFact.objects.get(pk=death['id']).annulled)

