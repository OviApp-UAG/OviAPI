from datetime import timedelta
from uuid import uuid4

from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.core.domain import ranch_today
from apps.core.test_integrated_domains import seed_animal, seed_owner
from .models import HealthApplication, HealthProduct


class TreatmentBatchTests(TestCase):
    def test_batch_detail_preserves_members_and_requires_access_to_its_ranch(self):
        owner, ranch = seed_owner()
        today = ranch_today(ranch)
        included, _ = seed_animal(owner, ranch, entry=today - timedelta(days=1))
        excluded, _ = seed_animal(owner, ranch, folio='QA-2', entry=today - timedelta(days=1))
        product = HealthProduct.objects.create(name='Producto QA', kind='MEDICATION', unit='mL')
        client = APIClient()
        authenticate_client(client, owner)
        base = f'/api/v1/ranches/{ranch.pk}/treatment-batches/'
        reason = 'Animal excluido del tratamiento de ensayo'
        created = client.post(base, {
            'operation_id': str(uuid4()), 'fecha_efectiva': today.isoformat(),
            'hora_efectiva': '23:00:00-06:00',
            'responsable_id': str(owner.public_id), 'producto_id': str(product.identity),
            'producto_version': 1, 'cantidad': 1.5, 'unidad': 'mL', 'via': 'IM',
            'motivo': 'Aplicación sanitaria de ensayo', 'animal_ids': [str(included.pk)],
            'excluded_animal_ids': [{'animal_id': str(excluded.pk), 'motivo': reason}],
        }, format='json')
        self.assertEqual(created.status_code, 201, created.content)
        batch_id = created.json()['data']['id']
        url = f'{base}{batch_id}/'
        response = client.get(url)
        self.assertEqual(response.status_code, 200, response.content)
        batch = response.json()['data']
        self.assertEqual(batch['animal_ids'], [str(included.pk)])
        self.assertEqual(batch['excluded_animal_ids'], [{'animal_id': str(excluded.pk), 'motivo': reason}])
        self.assertEqual(batch['responsable_id'], str(owner.public_id))
        self.assertEqual(batch['hora_efectiva'], '23:00:00-06:00')
        self.assertEqual(batch['actor_id'], str(owner.public_id))
        self.assertEqual(created.json()['data']['resultados'], batch['resultados'])
        self.assertEqual(created.json()['data']['hora_efectiva'], batch['hora_efectiva'])
        treatment = HealthApplication.objects.get()
        self.assertEqual(treatment.animal_id, included.pk)
        by_animal = {item['animal_id']: item for item in batch['resultados']}
        self.assertEqual(by_animal[str(included.pk)]['tratamiento_id'], str(treatment.pk))
        self.assertIsNone(by_animal[str(excluded.pk)]['tratamiento_id'])

        outsider, other_ranch = seed_owner()
        other_client = APIClient()
        authenticate_client(other_client, outsider)
        self.assertEqual(other_client.get(url).status_code, 404)
        other_base = f'/api/v1/ranches/{other_ranch.pk}/treatment-batches/'
        self.assertEqual(other_client.get(f'{other_base}{batch_id}/').status_code, 404)
