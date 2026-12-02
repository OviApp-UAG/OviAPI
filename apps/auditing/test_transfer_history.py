from datetime import timedelta
from uuid import uuid4

from django.db import transaction
from django.test import TestCase
from rest_framework.test import APIClient

from apps.core.domain import ranch_today
from apps.core.test_integrated_domains import seed_animal
from apps.animals.domain_models import Parentage
from apps.animals.models import Medicion
from .services import ambito_rancho, recurso_de, registrar_auditoria
from apps.animals.models import FolioEstancia
from apps.animals.test_transfers import VerifiedTestContext, seed_owner
from apps.animals.transfers import act, prepare


class TransferredHistoryTests(TestCase):
    def setUp(self):
        self.seller, self.origin = seed_owner()
        self.buyer, self.destination = seed_owner()
        self.stranger, self.unrelated = seed_owner()
        self.animal, self.stay = seed_animal(self.seller, self.origin)
        self.parent, _ = seed_animal(self.seller, self.origin, 'PARENT')
        self.delivery = min(ranch_today(self.origin), ranch_today(self.destination))
        self.seller_client = APIClient()
        self.seller_client.force_authenticate(self.seller)
        self.buyer_client = APIClient()
        self.buyer_client.force_authenticate(self.buyer)

    def animal_url(self, ranch):
        return f'/api/v1/ranches/{ranch.pk}/animals/{self.animal.pk}/'

    def corrections_url(self, ranch):
        return f'/api/v1/ranches/{ranch.pk}/movement-corrections/'

    def transfer(self):
        versions = [{'animal_id': self.animal.pk, 'version': self.animal.version}]
        proposal = prepare(self.seller, self.origin.pk, {
            'operation_id': uuid4(), 'destino_ranch_id': self.destination.pk, 'animal_ids': [self.animal.pk],
            'fecha_entrega': self.delivery, 'versiones_origen': versions, 'motivo': 'Traspaso de pruebas',
        }, uuid4())
        act(self.seller, self.origin.pk, proposal['id'], 'confirm', {
            'operation_id': uuid4(), 'base_version': 1, 'versiones_origen': versions, 'alertas_reconocidas': [],
        }, uuid4(), context=VerifiedTestContext(self.seller))
        return act(self.buyer, self.destination.pk, proposal['id'], 'accept', {
            'operation_id': uuid4(), 'base_version': 2, 'versiones_origen': versions, 'alertas_reconocidas': [],
            'fecha_entrega': self.delivery, 'folios_destino': [{'animal_id': self.animal.pk, 'folio': 'DEST'}],
        }, uuid4(), context=VerifiedTestContext(self.buyer))

    def weight(self, client, ranch, owner, day, weight):
        response = client.post(self.animal_url(ranch) + 'weights/', {
            'operation_id': str(uuid4()), 'fecha_efectiva': day.isoformat(), 'responsable_id': str(owner.public_id),
            'peso_kg': weight, 'motivo': 'Texto privado de la captura',
        }, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        return response.json()['data']['id']

    def test_history_shares_only_whitelisted_fields_and_seller_cannot_see_new_weight(self):
        old = self.weight(self.seller_client, self.origin, self.seller, self.delivery - timedelta(days=1), 24.5)
        self.transfer()
        new = self.weight(self.buyer_client, self.destination, self.buyer, self.delivery, 25.5)
        result = self.buyer_client.get(self.animal_url(self.destination) + 'history/')
        self.assertEqual(result.status_code, 200, result.content)
        shared = next(row for row in result.json()['data'] if row['resource_id'] == old)
        self.assertTrue(shared['historial_transferido'])
        self.assertIsNone(shared['actor_id'])
        self.assertIsNone(shared['scope'])
        self.assertIn('peso_kg', {item['field'] for item in shared['changes']})
        self.assertNotIn('Texto privado', str(shared))
        seller_history = self.seller_client.get(self.animal_url(self.origin) + 'history/').json()['data']
        self.assertIn(old, {row['resource_id'] for row in seller_history})
        self.assertNotIn(new, {row['resource_id'] for row in seller_history})
        self.assertEqual(self.seller_client.get(self.animal_url(self.origin)).status_code, 404)

    def test_historical_weight_correction_is_versioned_and_visible_without_private_reason(self):
        weight_id = self.weight(self.seller_client, self.origin, self.seller, self.delivery - timedelta(days=1), 24.5)
        self.transfer()
        weight = Medicion.objects.get(pk=weight_id)
        with transaction.atomic():
            weight.value = 25
            weight.version += 1
            weight.save(update_fields=['value', 'version', 'updated_at'])
            registrar_auditoria(
                ambito=ambito_rancho(self.origin), recurso=recurso_de(weight), accion='CORRECT', actor=self.seller,
                version_antes=1, version_despues=2, antes={'peso_kg': 24.5}, despues={'peso_kg': 25},
                fecha_efectiva=weight.effective_date, motivo='Motivo histórico reservado',
            )
        response = self.buyer_client.get(self.animal_url(self.destination) + 'history/?tipo=CORRECT')
        self.assertEqual(response.status_code, 200, response.content)
        notice = response.json()['data'][0]
        self.assertEqual((notice['before_version'], notice['after_version']), (1, 2))
        self.assertEqual(notice['resource_id'], weight_id)
        self.assertNotIn('reservado', str(notice))

    def test_seller_historical_inventory_uses_pre_transfer_identity(self):
        self.transfer()
        self.animal.breed_code = 'CAMBIO_PRIVADO_DESTINO'
        self.animal.save(update_fields=['breed_code'])
        day = (self.delivery - timedelta(days=1)).isoformat()
        response = self.seller_client.get(f'/api/v1/ranches/{self.origin.pk}/animals/?fecha_corte={day}')
        self.assertEqual(response.status_code, 200, response.content)
        animal = next(row for row in response.json()['data'] if row['id'] == str(self.animal.pk))
        self.assertEqual(animal['raza_codigo'], 'PELIBUEY')

    def test_buyer_sees_link_without_other_ranch_ancestor_details(self):
        Parentage.objects.create(animal=self.animal, ranch=self.origin, role='MOTHER', kind='INTERNAL',
                                 parent=self.parent, certainty='DECLARED', reason='Nota privada original')
        self.transfer()
        result = self.buyer_client.get(self.animal_url(self.destination) + 'genealogy/')
        self.assertEqual(result.status_code, 200, result.content)
        self.assertEqual(result.json()['data']['nodos'], [{'id': str(self.parent.pk), 'accesible': False}])
        self.assertNotIn('Nota privada', str(result.json()))

    def test_seller_cannot_complete_parentage_after_transfer(self):
        self.transfer()
        self.animal.refresh_from_db()
        response = self.seller_client.post(self.animal_url(self.origin) + 'completions/', {
            'operation_id': str(uuid4()), 'base_version': self.animal.version,
            'motivo': 'Completar filiación de prueba',
            'values': {'madre': {'tipo': 'INTERNAL', 'animal_id': str(self.parent.pk), 'certeza': 'DECLARED'}},
        }, format='json')
        self.assertEqual(response.status_code, 404, response.content)
        self.assertFalse(Parentage.objects.filter(animal=self.animal).exists())

    def test_folio_correction_requires_both_ranches_and_preserves_old_folio(self):
        movement = self.transfer()
        request = self.seller_client.post(self.corrections_url(self.origin), {
            'operation_id': str(uuid4()), 'movement_id': movement['id'], 'movement_version': movement['version'],
            'proposed_changes': {'folios_destino': [{'animal_id': str(self.animal.pk), 'folio': 'CORRECTO'}]},
            'motivo': 'Rectificar el folio de entrega',
        }, format='json')
        self.assertEqual(request.status_code, 201, request.content)
        row = request.json()['data']
        self.assertEqual(self.buyer_client.get(self.corrections_url(self.destination)).json()['data'][0]['id'], row['id'])
        values = {'operation_id': str(uuid4()), 'base_version': row['version'], 'movement_version': movement['version'],
                  'decision': 'APPROVE', 'motivo': 'Conforme con el folio rectificado'}
        resolution = row['id'] + '/resolve/'
        denied = self.seller_client.post(self.corrections_url(self.origin) + resolution, values, format='json')
        self.assertEqual(denied.status_code, 403, denied.content)
        self.assertEqual(FolioEstancia.objects.get(ranch=self.destination, folio='DEST').status, 'EFFECTIVE')
        approved = self.buyer_client.post(self.corrections_url(self.destination) + resolution,
                                          {**values, 'operation_id': str(uuid4())}, format='json')
        self.assertEqual(approved.status_code, 200, approved.content)
        self.assertEqual(FolioEstancia.objects.get(ranch=self.destination, folio='DEST').status, 'RETIRED')
        self.assertEqual(FolioEstancia.objects.get(ranch=self.destination, folio='CORRECTO').status, 'EFFECTIVE')
