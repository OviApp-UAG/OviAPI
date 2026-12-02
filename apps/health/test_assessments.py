from datetime import timedelta
from decimal import Decimal
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG, PermissionCode as P
from apps.accounts.credentials import ProfessionalAccreditation
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import ReproductiveAssessment
from apps.animals.models import Medicion
from apps.auditing.models import Auditoria
from apps.core.domain import ranch_today
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo
from apps.storage.models import EvidenceFile, EvidenceLink


class ReproductiveAssessmentTests(TestCase):
    def setUp(self):
        self.owner, self.ranch = seed_owner()
        self.day = ranch_today(self.ranch) - timedelta(days=1)
        self.animal, self.stay = seed_animal(self.owner, self.ranch, entry=self.day - timedelta(days=3))
        self.vet = self.member('+12025550936', 'PRIVATE_VET', PROFILE_CATALOG['1.0']['PRIVATE_VET'].max_permissions)
        self.credential = ProfessionalAccreditation.objects.create(
            user=self.vet, ranch=self.ranch, verified_by=self.owner,
            reference='Acreditación sintética QA', valid_from=timezone.now() - timedelta(days=1),
        )
        self.clinical_client = APIClient()
        authenticate_client(self.clinical_client, self.vet)
        self.owner_client = APIClient()
        authenticate_client(self.owner_client, self.owner)
        self.animal_url = f'/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/'
        self.url = f'{self.animal_url}reproductive-evaluations/'

    def member(self, phone, profile, permissions):
        user = get_user_model().objects.create_user(nombre='Integrante QA', phone=phone, phone_verified=True)
        Vinculo.objects.create(user=user, scope_type='RANCH', ranch=self.ranch, profile=profile, status='ACTIVE',
                               permissions=[permission.value for permission in permissions],
                               valid_from=timezone.now() - timedelta(days=2))
        return user

    def payload(self, **fields):
        return {
            'operation_id': str(uuid4()), 'fecha_efectiva': self.day.isoformat(),
            'responsable_id': str(self.vet.public_id), 'resultado': 'UNFIT',
            'protocolo_ref': 'PROTOCOLO-QA', 'observaciones': 'Resultado explícito del profesional',
            **fields,
        }

    def measurement(self, **fields):
        return {
            'tipo': 'TESTICULAR_CIRCUMFERENCE', 'valor': 31.45, 'unidad': 'cm',
            'fecha_efectiva': self.day.isoformat(), 'responsable_id': str(self.vet.public_id),
            **fields,
        }

    def evidence(self, animal):
        file = EvidenceFile.objects.create(
            ranch=self.ranch, uploader=self.vet, purpose='REPRODUCTIVE_ASSESSMENT', status='AVAILABLE',
            size_bytes=32, input_sha256='a' * 64, stored_sha256='a' * 64,
            object_key=f'qa/{uuid4()}', confirmed_at=timezone.now(),
        )
        EvidenceLink.objects.create(
            file=file, ranch=self.ranch, animal=animal, purpose=file.purpose, linked_at=timezone.now(),
        )
        return file

    def post(self, payload, expected=201, *, client=None):
        client = client or self.clinical_client
        response = client.post(self.url, payload, format='json')
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def test_persists_evidence_measurements_and_authored_result_with_idempotent_receipt(self):
        evidence = self.evidence(self.animal)
        weight = Medicion.objects.create(
            animal=self.animal, stay=self.stay, type='WEIGHT', unit='kg',
            value=Decimal('42.50'), effective_date=self.day, responsible=self.owner,
        )
        next_review = (self.day + timedelta(days=10)).isoformat()
        payload = self.payload(evidence_ids=[str(evidence.pk)], proxima_revision=next_review,
                               hora_efectiva='23:35:12-05:00',
                               mediciones=[str(weight.pk), self.measurement()])
        first = self.post(payload)['data']
        self.assertEqual(self.post(payload)['data'], first)
        self.post({**payload, 'resultado': 'FIT'}, 409)
        self.assertEqual(ReproductiveAssessment.objects.count(), 1)
        self.assertEqual(Medicion.objects.count(), 2)
        self.assertEqual(Auditoria.objects.filter(resource_id=first['id'], resource_type__iexact='ReproductiveAssessment').count(), 1)
        self.assertEqual(first['resultado'], 'UNFIT')
        self.assertEqual(first['version'], 1)
        self.assertEqual(first['responsable_id'], str(self.vet.public_id))
        self.assertEqual(first['proxima_revision'], next_review)
        self.assertEqual(first['hora_efectiva'], '23:35:12-05:00')
        self.assertEqual(first['evidence_ids'], [str(evidence.pk)])
        measurements = {row['tipo']: row for row in first['mediciones']}
        self.assertEqual(measurements['WEIGHT']['id'], str(weight.pk))
        self.assertEqual(measurements['TESTICULAR_CIRCUMFERENCE']['valor'], 31.45)
        self.assertEqual(measurements['TESTICULAR_CIRCUMFERENCE']['unidad'], 'cm')
        listing = self.owner_client.get(self.url)
        self.assertEqual(listing.status_code, 200, listing.content)
        self.assertEqual(listing.json()['data'][0]['mediciones'], first['mediciones'])
        self.assertEqual(listing.json()['data'][0]['hora_efectiva'], first['hora_efectiva'])

    def test_retains_earlier_results_and_selects_latest_effective_time(self):
        prior = self.post(self.payload(
            resultado='NOT_EVALUATED', fecha_efectiva=(self.day - timedelta(days=1)).isoformat(),
        ))['data']
        later = self.post(self.payload(resultado='FIT', hora_efectiva='16:00:00Z'))['data']
        earlier = self.post(self.payload(resultado='REEVALUATION_REQUIRED', hora_efectiva='10:00:00Z'))['data']
        day = self.day.isoformat()
        response = self.owner_client.get(self.url, {'fecha_desde': day, 'fecha_hasta': day})
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([row['id'] for row in response.json()['data']], [earlier['id'], later['id']])
        self.assertTrue(ReproductiveAssessment.objects.filter(pk=prior['id'], result='NOT_EVALUATED').exists())
        response = self.owner_client.get(self.animal_url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data']['aptitud_reproductiva'], {'aptitud': 'FIT', 'evaluacion_id': later['id']})
        without_hour = self.post(self.payload(resultado='UNFIT'))['data']
        response = self.owner_client.get(self.animal_url)
        self.assertEqual(response.json()['data']['aptitud_reproductiva'],
                         {'aptitud': 'UNFIT', 'evaluacion_id': without_hour['id']})

    def test_age_and_measurement_alone_do_not_validate_and_worker_cannot_register(self):
        Medicion.objects.create(animal=self.animal, stay=self.stay, type='TESTICULAR_CIRCUMFERENCE', unit='cm',
                                value=Decimal('40.00'), effective_date=self.day, responsible=self.vet)
        response = self.owner_client.get(self.animal_url)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual(response.json()['data']['aptitud_reproductiva'],
                         {'aptitud': 'NOT_EVALUATED', 'evaluacion_id': None})
        worker = self.member('+12025550937', 'WORKER', [
            P.ANIMAL_READ, P.ISOLATION_CAPTURE, P.REPRODUCTION_READ, P.REPRODUCTION_VALIDATE_APTITUDE,
        ])
        worker_client = APIClient()
        authenticate_client(worker_client, worker)
        self.post(self.payload(), 403, client=worker_client)
        self.post(self.payload(responsable_id=str(worker.public_id)), 403)
        self.credential.active = False
        self.credential.save(update_fields=['active'])
        self.post(self.payload(), 403)
        self.assertFalse(ReproductiveAssessment.objects.exists())

    def test_rejects_other_ranch_animal_and_unrelated_evidence_or_measurement(self):
        foreign_owner, foreign_ranch = seed_owner()
        foreign_animal, foreign_stay = seed_animal(foreign_owner, foreign_ranch, entry=self.day)
        foreign_client = APIClient()
        authenticate_client(foreign_client, foreign_owner)
        self.assertEqual(foreign_client.get(self.url).status_code, 404)
        self.post(self.payload(), 404, client=foreign_client)
        other_animal, _ = seed_animal(self.owner, self.ranch, folio='QA-2', entry=self.day)
        self.post(self.payload(evidence_ids=[str(self.evidence(other_animal).pk)]), 400)
        measured = Medicion.objects.create(
            animal=foreign_animal, stay=foreign_stay, type='WEIGHT', unit='kg',
            value=Decimal('55.00'), effective_date=self.day, responsible=foreign_owner,
        )
        self.post(self.payload(mediciones=[str(measured.pk)]), 400)
        self.assertFalse(ReproductiveAssessment.objects.exists())

    def test_invalid_dates_and_measurements_leave_no_partial_writes(self):
        later = (self.day + timedelta(days=1)).isoformat()
        future = (self.day + timedelta(days=2)).isoformat()
        self.post(self.payload(fecha_efectiva=future), 400)
        self.post(self.payload(proxima_revision=(self.day - timedelta(days=1)).isoformat()), 400)
        self.post(self.payload(hora_efectiva='23:35:12'), 400)
        for fields in ({'unidad': 'kg'}, {'valor': 30.555}, {'valor': True}, {'valor': '31.45'}):
            self.post(self.payload(mediciones=[self.measurement(**fields)]), 400)
        self.post(self.payload(mediciones=[self.measurement(), self.measurement(fecha_efectiva=later)]), 400)
        self.assertFalse(Medicion.objects.exists())
        self.assertFalse(ReproductiveAssessment.objects.exists())
        response = self.owner_client.get(self.url, {'fecha_desde': later, 'fecha_hasta': self.day.isoformat()})
        self.assertEqual(response.status_code, 400, response.content)

    def test_creating_a_weight_still_requires_permission_to_capture_weights(self):
        payload = self.payload(mediciones=[self.measurement(tipo='WEIGHT', unidad='kg')])
        vinculo = Vinculo.objects.get(user=self.vet, ranch=self.ranch)
        permissions = vinculo.permissions
        vinculo.permissions = [permission for permission in permissions if permission != P.MEASUREMENT_CAPTURE.value]
        vinculo.save(update_fields=['permissions'])
        self.post(payload, 403)
        self.assertFalse(Medicion.objects.exists())
        vinculo.permissions = permissions
        vinculo.save(update_fields=['permissions'])
        self.post(payload)
        self.assertEqual(Medicion.objects.get().type, 'WEIGHT')
