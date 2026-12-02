from django.test import TestCase
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.core.test_integrated_domains import seed_owner

from .test_parto_atomico import BaseParto, ficha, mortinato


class BirthReadsTests(BaseParto, TestCase):
    def setUp(self):
        self.preparar()
        self.birth = self.confirmar(self.cuerpo([ficha('BR-001'), mortinato('BR-002')]))['data']
        self.path = f"{self.raiz}/births/{self.birth['id']}/"

    def test_list_filters_and_detail_include_effective_children(self):
        response = self.client.get(f'{self.raiz}/births/', {
            'madre_id': str(self.madre.pk), 'status': 'CONFIRMED', 'fecha_desde': self.birth['fecha_efectiva'],
        })
        self.assertEqual(response.status_code, 200, response.data)
        self.assertEqual([item['id'] for item in response.data['data']], [self.birth['id']])
        response = self.client.get(self.path)
        self.assertEqual(response.status_code, 200, response.data)
        detail = response.json()['data']
        self.assertEqual((detail['nacidos_vivos'], detail['mortinatos']), (1, 1))
        self.assertCountEqual([child['id'] for child in detail['crias']],
                              [item['animal_id'] for item in self.birth['client_refs']])
        self.assertTrue(detail['history'])
        self.assertTrue(all(event['resource_id'] == detail['id'] for event in detail['history']))
        self.assertEqual(self.client.get(f'{self.raiz}/births/', {
            'fecha_desde': '2026-11-12', 'fecha_hasta': '2026-11-11',
        }).status_code, 400)

    def test_ranch_scope_and_child_permissions(self):
        owner, other_ranch = seed_owner()
        client = APIClient()
        authenticate_client(client, owner)
        self.assertEqual(client.get(self.path).status_code, 404)
        self.assertEqual(client.get(f"/api/v1/ranches/{other_ranch.pk}/births/{self.birth['id']}/").status_code, 404)

        _, _, worker = self.trabajador(permisos=['ranch.read', 'birth.read'])
        response = worker.get(self.path)
        self.assertEqual(response.status_code, 200, response.data)
        detail = response.json()['data']
        self.assertEqual(detail['nacidos_vivos'], 1)
        self.assertNotIn('crias', detail)
        self.assertNotIn('client_refs', detail)
        self.assertNotIn('gestacion_id', detail)
        fields = {change['field'] for event in detail['history'] for change in event['changes']}
        self.assertNotIn('crias', fields)
