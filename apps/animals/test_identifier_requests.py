from datetime import timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.accounts.credentials import ProfessionalAccreditation
from apps.associations.models import Afiliacion, Association
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo


class IdentifierRequestsTests(TestCase):
    def setUp(self):
        self.owner, self.ranch = seed_owner()
        self.animal, self.stay = seed_animal(self.owner, self.ranch)
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.root = f'/api/v1/ranches/{self.ranch.pk}'
        self.animal_root = f'{self.root}/animals/{self.animal.pk}'

    def post(self, url, values, expected):
        response = self.client.post(url, {'operation_id': str(uuid4()), **values}, format='json')
        self.assertEqual(response.status_code, expected, response.data)
        return response.json().get('data')

    def request_for(self, action, value, **extra):
        return self.post(f'{self.animal_root}/identifier-requests/', {
            'tipo': 'MANEJO', 'accion': action, 'valor_nuevo': value,
            'motivo': 'Trámite sintético de identificación', **extra,
        }, 201)

    def resolve(self, row, expected):
        return self.post(f'{self.root}/identifier-requests/{row["id"]}/resolve/', {
            'base_version': row['version'], 'decision': 'APPROVE',
            'motivo': 'Resolución sintética de identificación',
        }, expected)

    def test_management_replacement_retires_and_preserves_the_previous_identifier(self):
        initial = self.request_for('ALTA', '0001')
        first = self.resolve(initial, 200)
        self.assertEqual(first['status'], 'APPROVED')
        replacement = self.request_for('REPOSICION', '0002')
        second = self.resolve(replacement, 200)

        response = self.client.get(f'{self.animal_root}/identifiers/')
        self.assertEqual(response.status_code, 200, response.data)
        rows = {row['id']: row for row in response.json()['data']}
        self.assertEqual((rows[first['identificador_id']]['valor'], rows[first['identificador_id']]['status']),
                         ('0001', 'RETIRED'))
        self.assertEqual((rows[second['identificador_id']]['valor'], rows[second['identificador_id']]['status']),
                         ('0002', 'ACTIVE'))

    def test_owner_cannot_approve_own_official_identifier(self):
        row = self.request_for('ALTA', '00001234', tipo='SINIIGA', emisor='Institución QA',
                               sin_evidencia_motivo='Motivo sintético de ausencia de evidencia')
        self.resolve(row, 403)

    def test_delegated_accredited_reviewer_can_approve_siniiga(self):
        row = self.request_for('ALTA', '00001234', tipo='SINIIGA', emisor='Institución QA',
                               sin_evidencia_motivo='Motivo sintético de ausencia de evidencia')
        now = timezone.now() - timedelta(days=1)
        association = Association.objects.create(name='Asociación sintética QA')
        Afiliacion.objects.create(ranch=self.ranch, association=association, status='ACTIVE', terms_version='1',
                                 requested_by=self.owner, requested_at=now, active_from=now)
        reviewer = get_user_model().objects.create_user(nombre='Técnica sintética QA', phone='+12025550194', phone_verified=True)
        grant = Vinculo.objects.create(user=reviewer, association=association, scope_type='ASSOCIATION',
            profile='EVALUATOR_TECH', profile_version='1.1', permissions=['correction.resolve'], valid_from=now)
        grant.delegated_ranches.add(self.ranch)
        authenticate_client(self.client, reviewer)
        self.resolve(row, 403)
        ProfessionalAccreditation.objects.create(user=reviewer, ranch=self.ranch, verified_by=self.owner,
                                                  reference='Acreditación sintética QA', valid_from=now)
        approved = self.resolve(row, 200)
        self.assertEqual(approved['status'], 'APPROVED')
        authenticate_client(self.client, self.owner)
        response = self.client.get(f'{self.animal_root}/identifiers/?tipo=SINIIGA')
        identifier, = response.json()['data']
        self.assertEqual((identifier['valor'], identifier['estado_verificacion']), ('00001234', 'VERIFIED'))

    def test_cannot_approve_against_a_closed_stay(self):
        row = self.request_for('ALTA', '0001')
        self.stay.status = 'CLOSED'
        self.stay.exit_date = self.stay.entry_date
        self.stay.save(update_fields=['status', 'exit_date', 'updated_at'])
        self.resolve(row, 409)
