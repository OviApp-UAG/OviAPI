from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.credentials import ProfessionalAccreditation
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalFact
from apps.animals.projections import state_input
from apps.core.domain import ranch_today
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo

from .models import EventoReproductivo, Gestacion, Parto


class ReproductiveEventContractTests(TestCase):
    def setUp(self):
        self.owner, self.ranch = seed_owner()
        self.today = ranch_today(self.ranch)
        self.start = self.today - timedelta(days=3)
        self.diagnosis_day = self.today - timedelta(days=1)
        self.mother, self.stay = seed_animal(self.owner, self.ranch, entry=self.start - timedelta(days=1))
        self.sire, _ = seed_animal(self.owner, self.ranch, folio='SI-1', entry=self.start - timedelta(days=1))
        self.sire.sex = 'MALE'
        self.sire.save(update_fields=['sex'])
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.vet = get_user_model().objects.create_user(nombre='Veterinario QA', phone='+12025550142', phone_verified=True)
        since = timezone.now() - timedelta(days=2)
        Vinculo.objects.create(user=self.vet, ranch=self.ranch, scope_type='RANCH', profile='PRIVATE_VET',
            status='ACTIVE', valid_from=since,
            permissions=[permission.value for permission in PROFILE_CATALOG['1.0']['PRIVATE_VET'].max_permissions])
        ProfessionalAccreditation.objects.create(user=self.vet, ranch=self.ranch, verified_by=self.owner,
            reference='Acreditación QA', valid_from=since)
        self.vet_client = APIClient()
        authenticate_client(self.vet_client, self.vet)
        root = f'/api/v1/ranches/{self.ranch.pk}'
        self.breeding_url = f'{root}/breeding-events/'
        self.pregnancies_url = f'{root}/animals/{self.mother.pk}/pregnancies/'
        self.loss_url = f'{root}/animals/{self.mother.pk}/pregnancy-losses/'

    def breeding_values(self):
        return {'operation_id': str(uuid4()), 'madre_ids': [str(self.mother.pk)],
            'semental_ids': [str(self.sire.pk)], 'fecha_inicio': self.start.isoformat(),
            'responsable_id': str(self.owner.public_id), 'certeza': 'DECLARED'}

    def post_breeding(self):
        response = self.client.post(self.breeding_url, self.breeding_values(), format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()['data']

    def diagnosis_values(self, breeding_id=None, result='CONFIRMED'):
        return {'operation_id': str(uuid4()), 'breeding_event_id': breeding_id,
            'fecha_diagnostico': self.diagnosis_day.isoformat(), 'resultado': result,
            'responsable_id': str(self.vet.public_id)}

    def test_breeding_writes_exact_participants_and_exposure_and_replays(self):
        values = self.breeding_values()
        first = self.client.post(self.breeding_url, values, format='json')
        replay = self.client.post(self.breeding_url, values, format='json')
        self.assertEqual(first.status_code, 201, first.content)
        self.assertEqual(replay.status_code, 201, replay.content)
        event = first.json()['data']
        self.assertEqual(replay.json()['data'], event)
        self.assertEqual(event['semental_ids'], [str(self.sire.pk)])
        self.assertEqual(event['tipo'], 'BREEDING')
        self.assertEqual(EventoReproductivo.objects.count(), 1)
        episode = Gestacion.objects.get()
        self.assertEqual((episode.status, str(episode.cohort_id)), ('EXPOSED', event['id']))
        visible = self.client.get(self.breeding_url, {'madre_id': str(self.mother.pk), 'fecha_desde': self.start.isoformat()})
        self.assertEqual(visible.status_code, 200, visible.content)
        self.assertEqual([row['id'] for row in visible.json()['data']], [event['id']])

    def test_breeding_rejects_a_foreign_or_wrong_sex_participant_atomically(self):
        other_owner, other_ranch = seed_owner()
        foreign, _ = seed_animal(other_owner, other_ranch, entry=self.start - timedelta(days=1))
        foreign.sex = 'MALE'
        foreign.save(update_fields=['sex'])
        for invalid in (foreign.pk, self.mother.pk):
            command = {**self.breeding_values(), 'semental_ids': [str(invalid)]}
            response = self.client.post(self.breeding_url, command, format='json')
            self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(EventoReproductivo.objects.exists())
        self.assertFalse(Gestacion.objects.exists())

    def test_only_vet_confirms_diagnosis_and_historic_cut_retains_exposure(self):
        breeding = self.post_breeding()
        command = self.diagnosis_values(breeding['id'])
        self.assertEqual(self.client.post(self.pregnancies_url, command, format='json').status_code, 403)
        negative = {**self.diagnosis_values(breeding['id'], 'NOT_CONFIRMED'), 'fecha_diagnostico': self.start.isoformat()}
        denied_result = self.vet_client.post(self.pregnancies_url, negative, format='json')
        self.assertEqual(denied_result.status_code, 201, denied_result.content)
        self.assertEqual(Gestacion.objects.get().status, 'EXPOSED')
        confirmed = self.vet_client.post(self.pregnancies_url, command, format='json')
        self.assertEqual(confirmed.status_code, 201, confirmed.content)
        event = confirmed.json()['data']
        episode = Gestacion.objects.get()
        self.assertEqual(event['gestacion_id'], str(episode.pk))
        self.assertEqual(event['resultado'], 'CONFIRMED')
        self.assertEqual(episode.status, 'CONFIRMED')
        self.assertEqual(state_input(self.stay, self.start)['gestacion'], 'EXPOSED')
        self.assertEqual(state_input(self.stay, self.diagnosis_day)['gestacion'], 'CONFIRMED')

    def test_loss_without_verified_assessment_stays_in_review_and_does_not_create_mortality(self):
        diagnosed = self.vet_client.post(self.pregnancies_url, self.diagnosis_values(), format='json')
        self.assertEqual(diagnosed.status_code, 201, diagnosed.content)
        command = {'operation_id': str(uuid4()), 'gestacion_id': diagnosed.json()['data']['gestacion_id'],
            'fecha_efectiva': self.today.isoformat(), 'responsable_id': str(self.owner.public_id)}
        unknown_assessment = self.client.post(self.loss_url, {**command, 'valoracion_profesional_id': str(uuid4())}, format='json')
        self.assertEqual(unknown_assessment.status_code, 400, unknown_assessment.content)
        report = self.client.post(self.loss_url, command, format='json')
        self.assertEqual(report.status_code, 201, report.content)
        self.assertEqual(report.json()['data']['status'], 'UNDER_REVIEW')
        self.assertEqual(Gestacion.objects.get().status, 'CONFIRMED')
        self.assertEqual(EventoReproductivo.objects.filter(type='PREGNANCY_LOSS').count(), 1)
        self.assertFalse(Parto.objects.exists())
        self.assertFalse(AnimalFact.objects.filter(kind='DEATH').exists())

    def test_events_without_time_conflict_with_death_on_the_effective_date(self):
        breeding = self.post_breeding()
        AnimalFact.objects.create(animal=self.mother, stay=self.stay, kind='DEATH',
                                 effective_date=self.diagnosis_day, responsible=self.owner)
        diagnosis = self.vet_client.post(self.pregnancies_url, self.diagnosis_values(breeding['id']), format='json')
        self.assertEqual(diagnosis.status_code, 409, diagnosis.content)
        breeding_values = {**self.breeding_values(), 'fecha_inicio': self.diagnosis_day.isoformat()}
        active = self.client.post(self.breeding_url, breeding_values, format='json')
        self.assertEqual(active.status_code, 409, active.content)
        episode = Gestacion.objects.get()
        loss = self.client.post(self.loss_url, {'operation_id': str(uuid4()), 'gestacion_id': str(episode.pk),
            'fecha_efectiva': self.diagnosis_day.isoformat(), 'responsable_id': str(self.owner.public_id)}, format='json')
        self.assertEqual(loss.status_code, 409, loss.content)
        self.assertEqual(EventoReproductivo.objects.count(), 1)
