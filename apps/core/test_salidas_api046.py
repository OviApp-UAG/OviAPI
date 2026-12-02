"""API-046: otras salidas, extravío y comprador sin cuenta (RF-05, RF-16, RF-17, RNF-08; REGLAS 7.2–7.4; A-27)."""

from datetime import date, timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalCatalogValue, AnimalFact
from apps.animals.models import Animal, EstanciaAnimal
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo
from apps.storage.models import EvidenceFile, EvidenceLink

DAY = date(2026, 11, 20)


class SalidasCase(TestCase):
    def setUp(self):
        self.owner, self.ranch = seed_owner()
        AnimalCatalogValue.objects.create(kind='BREED', code='PELIBUEY', version='1.0', label='Raza sintética QA')
        AnimalCatalogValue.objects.create(kind='COLOR', code='BLANCO', version='1.0', label='Color sintético QA')
        self.animal, self.stay = seed_animal(self.owner, self.ranch, 'S-1')
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.root = f'/api/v1/ranches/{self.ranch.pk}'

    def animal_url(self, animal, suffix):
        return f'{self.root}/animals/{animal.pk}/{suffix}'

    def call(self, method, url, status, client=None, **data):
        client = client or self.client
        if method == 'get':
            response = client.get(url, data)
        else:
            data = {key: value for key, value in data.items() if value is not ...}
            data.setdefault('operation_id', str(uuid4()))
            response = client.post(url, data, format='json')
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def worker(self):
        user = get_user_model().objects.create_user(nombre='Trabajador QA', phone='+13125550188', phone_verified=True)
        Vinculo.objects.create(
            user=user, ranch=self.ranch, scope_type='RANCH', profile='WORKER', status='ACTIVE',
            permissions=[p.value for p in PROFILE_CATALOG['1.0']['WORKER'].max_permissions],
            valid_from=timezone.now() - timedelta(days=1),
        )
        client = APIClient()
        authenticate_client(client, user)
        return user, client

    def fact(self, animal, route, status=201, client=None, day=DAY, **data):
        data.setdefault('motivo', 'Registro factual del ensayo')
        return self.call('post', self.animal_url(animal, f'{route}/'), status, client=client,
                         fecha_efectiva=day.isoformat(), responsable_id=str(self.owner.public_id), **data)

    def resolve(self, animal, report, decision, status=200, day=DAY, **data):
        data.setdefault('base_version', report['version'])
        return self.call('post', self.animal_url(animal, f"missing-reports/{report['id']}/resolve/"), status,
                         decision=decision, fecha_efectiva=day.isoformat(), responsable_id=str(self.owner.public_id),
                         motivo='Resolución documentada del extravío', **data)

    def exit(self, animals, tipo, status=201, day=DAY, **data):
        data.setdefault('motivo', 'Salida externa documentada')
        animals = [Animal.objects.get(pk=animal.pk) for animal in animals]
        return self.call('post', f'{self.root}/external-exits/', status, animal_ids=[str(a.pk) for a in animals],
                         versiones_origen=[{'animal_id': str(a.pk), 'version': a.version} for a in animals],
                         tipo=tipo, fecha_efectiva=day.isoformat(), responsable_id=str(self.owner.public_id), **data)

    def detail(self, animal):
        return self.call('get', self.animal_url(animal, ''), 200)['data']

    def inventory(self, cut):
        return self.call('get', f'{self.root}/inventory/', 200, fecha_corte=cut.isoformat())['data']

    def document(self, animal, purpose='MOVEMENT'):
        file = EvidenceFile.objects.create(
            ranch=self.ranch, uploader=self.owner, purpose=purpose, status='AVAILABLE', content_type='application/pdf',
            size_bytes=1, input_sha256='0' * 64, stored_sha256='1' * 64, confirmed_at=timezone.now(), object_key=f'qa/{uuid4()}',
        )
        EvidenceLink.objects.create(file=file, ranch=self.ranch, purpose=purpose, animal=animal, linked_at=timezone.now())
        return file


class ExtravioTests(SalidasCase):
    """Extravío se distingue de muerte; recuperación y cierre conservan sus fechas."""

    def test_missing_is_not_death_and_leaves_live_inventory_from_its_date(self):
        report = self.fact(self.animal, 'missing-reports')['data']
        self.assertEqual(report['tipo'], 'MISSING')
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'MISSING')
        before, after = self.inventory(DAY - timedelta(days=1)), self.inventory(DAY)
        self.assertIn(str(self.animal.pk), before['animales'])
        self.assertNotIn(str(self.animal.pk), after['animales'])
        self.assertIn(str(self.animal.pk), after['extraviados'])
        self.assertNotIn(str(self.animal.pk), after['muertos'])
        self.assertFalse(AnimalFact.objects.filter(kind='DEATH').exists())

    def test_recovery_keeps_report_and_recovery_dates_and_returns_to_inventory(self):
        report = self.fact(self.animal, 'missing-reports')['data']
        found = DAY + timedelta(days=3)
        result = self.resolve(self.animal, report, 'RECOVERED', day=found)['data']
        self.assertEqual((result['decision'], result['fecha_efectiva'], result['report_id']), ('RECOVERED', found.isoformat(), report['id']))
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'ACTIVE')
        self.assertIn(str(self.animal.pk), self.inventory(DAY - timedelta(days=1))['animales'])
        self.assertIn(str(self.animal.pk), self.inventory(DAY + timedelta(days=1))['extraviados'])
        self.assertIn(str(self.animal.pk), self.inventory(found)['animales'])
        facts = dict(AnimalFact.objects.filter(animal=self.animal).values_list('kind', 'effective_date'))
        self.assertEqual(facts, {'MISSING': DAY, 'RECOVERED': found})

    def test_closure_keeps_dates_and_does_not_declare_death(self):
        report = self.fact(self.animal, 'missing-reports')['data']
        closed = DAY + timedelta(days=5)
        self.resolve(self.animal, report, 'CLOSED', day=closed)
        detail = self.detail(self.animal)
        self.assertEqual(detail['estado_inventario'], 'MISSING')
        cut = self.inventory(closed)
        self.assertIn(str(self.animal.pk), cut['extraviados'])
        self.assertNotIn(str(self.animal.pk), cut['muertos'] + cut['animales'])
        facts = dict(AnimalFact.objects.filter(animal=self.animal).values_list('kind', 'effective_date'))
        self.assertEqual(facts, {'MISSING': DAY, 'MISSING_CLOSED': closed})

    def test_report_can_be_resolved_only_once_and_not_before_it_happened(self):
        report = self.fact(self.animal, 'missing-reports')['data']
        self.resolve(self.animal, report, 'RECOVERED', 400, day=DAY - timedelta(days=1))
        self.resolve(self.animal, report, 'RECOVERED')
        self.resolve(self.animal, report, 'CLOSED', 409)

    def test_cannot_report_missing_twice_or_for_an_animal_that_already_left(self):
        self.fact(self.animal, 'missing-reports')
        self.fact(self.animal, 'missing-reports', 409, day=DAY + timedelta(days=1))
        dead, _ = seed_animal(self.owner, self.ranch, 'S-2')
        self.fact(dead, 'deaths', causa=None, motivo=...)
        self.fact(dead, 'missing-reports', 409, day=DAY + timedelta(days=1))
        self.assertEqual(AnimalFact.objects.filter(kind='MISSING').count(), 1)

    def test_missing_report_requires_reason_and_no_future_date(self):
        self.fact(self.animal, 'missing-reports', 400, motivo=...)
        self.fact(self.animal, 'missing-reports', 400, day=timezone.localdate() + timedelta(days=2))
        self.assertFalse(AnimalFact.objects.exists())

    def test_recovered_animal_can_go_missing_again(self):
        report = self.fact(self.animal, 'missing-reports')['data']
        self.resolve(self.animal, report, 'RECOVERED', day=DAY + timedelta(days=1))
        self.fact(self.animal, 'missing-reports', day=DAY + timedelta(days=2))
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'MISSING')

    def test_missing_animal_cannot_exit_or_be_reported_dead_without_resolution_conflict(self):
        self.fact(self.animal, 'missing-reports')
        self.exit([self.animal], 'EXTERNAL_SALE', 409, day=DAY + timedelta(days=1),
                  destinatario_externo={'nombre': 'Comprador externo QA'})
        self.assertEqual(EstanciaAnimal.objects.get(pk=self.stay.pk).status, 'OPEN')

    def test_worker_can_report_missing_but_not_resolve_it(self):
        _, client = self.worker()
        report = self.fact(self.animal, 'missing-reports', client=client)['data']
        self.call('post', self.animal_url(self.animal, f"missing-reports/{report['id']}/resolve/"), 403, client=client,
                  base_version=report['version'], decision='RECOVERED', fecha_efectiva=DAY.isoformat(),
                  responsable_id=str(self.owner.public_id), motivo='Resolución documentada del extravío')


class SalidaExternaTests(SalidasCase):
    """Venta externa, donación y sacrificio: tipo, fecha, responsable, destino y documentación."""

    buyer = {'nombre': 'Comprador sin cuenta QA', 'referencia': 'Factura simple 77'}

    def test_external_sale_keeps_type_date_responsible_destination_and_documents_per_animal(self):
        second, _ = seed_animal(self.owner, self.ranch, 'S-2')
        documents = [self.document(self.animal), self.document(second)]
        result = self.exit([self.animal, second], 'EXTERNAL_SALE', destinatario_externo=self.buyer,
                           evidence_ids=[str(file.pk) for file in documents])['data']
        self.assertEqual(len(result['movimientos']), 2)
        for animal, file in zip([self.animal, second], documents):
            fact = AnimalFact.objects.get(animal=animal, kind='EXIT')
            self.assertEqual((fact.exit_reason, fact.effective_date, fact.responsible_id), ('VENTA', DAY, self.owner.pk))
            self.assertEqual(fact.counterparty, self.buyer)
            self.assertEqual(list(fact.evidence.values_list('pk', flat=True)), [file.pk])
        self.assertTrue({str(self.animal.pk), str(second.pk)} <= set(self.inventory(DAY - timedelta(days=1))['animales']))
        cut = self.inventory(DAY)
        self.assertEqual(set(cut['salidos']) & {str(self.animal.pk), str(second.pk)}, {str(self.animal.pk), str(second.pk)})

    def test_sale_requires_a_minimal_external_recipient_and_donation_does_not(self):
        self.exit([self.animal], 'EXTERNAL_SALE', 400)
        self.exit([self.animal], 'EXTERNAL_SALE', 400, destinatario_externo={'nombre': 'X'})
        self.exit([self.animal], 'EXTERNAL_SALE', 400, destinatario_externo={'nombre': 'Comprador', 'user_id': str(uuid4())})
        self.assertEqual(EstanciaAnimal.objects.get(pk=self.stay.pk).status, 'OPEN')
        result = self.exit([self.animal], 'DONATION')['data']
        self.assertEqual((result['tipo'], result['destinatario_externo']), ('DONATION', None))

    def test_buyer_without_account_gets_no_account_link_or_signature(self):
        users, links = get_user_model().objects.count(), Vinculo.objects.count()
        result = self.exit([self.animal], 'EXTERNAL_SALE', destinatario_externo=self.buyer)['data']
        self.assertEqual((get_user_model().objects.count(), Vinculo.objects.count()), (users, links))
        self.assertFalse(result['autorizacion_sanitaria'])
        self.assertNotIn('aceptado_por', result)
        self.assertIsNone(result['destino_ranch_id'])
        self.assertEqual((result['tipo'], result['status'], result['destinatario_externo']), ('EXTERNAL_SALE', 'CONFIRMED', self.buyer))
        self.assertIn('no expide', result['aviso'])

    def test_slaughter_keeps_destination_without_requiring_a_photo_and_is_terminal(self):
        result = self.exit([self.animal], 'SLAUGHTER', destinatario_externo={'nombre': 'Rastro municipal QA'})['data']
        fact = AnimalFact.objects.get(kind='EXIT')
        self.assertEqual((fact.exit_reason, fact.counterparty['nombre']), ('SACRIFICIO', 'Rastro municipal QA'))
        self.assertEqual(result['tipo'], 'SLAUGHTER')
        self.assertEqual(self.detail(self.animal)['estado_inventario'], 'SLAUGHTERED')
        # Terminal: después de la salida el animal ya no está en el rancho para nuevos hechos.
        self.fact(self.animal, 'missing-reports', 404, day=DAY + timedelta(days=1))
        self.exit([self.animal], 'EXTERNAL_SALE', 404, day=DAY + timedelta(days=1), destinatario_externo=self.buyer)
        self.assertEqual(AnimalFact.objects.count(), 1)

    def test_slaughter_requires_its_destination(self):
        self.exit([self.animal], 'SLAUGHTER', 400)

    def test_animal_cannot_leave_twice_and_stale_version_is_rejected(self):
        """A-27: la versión central impide el doble movimiento."""
        stale = Animal.objects.get(pk=self.animal.pk).version
        self.exit([self.animal], 'EXTERNAL_SALE', destinatario_externo=self.buyer)
        response = self.call('post', f'{self.root}/external-exits/', 409, animal_ids=[str(self.animal.pk)],
                             versiones_origen=[{'animal_id': str(self.animal.pk), 'version': stale}], tipo='DONATION',
                             fecha_efectiva=DAY.isoformat(), responsable_id=str(self.owner.public_id),
                             motivo='Segunda salida del ensayo', destinatario_externo=self.buyer)
        self.assertIn(response['error']['code'], ('STATE_CONFLICT', 'VERSION_CONFLICT'))
        self.assertEqual(AnimalFact.objects.filter(kind='EXIT').count(), 1)

    def test_retry_returns_same_movement_without_duplicating(self):
        operation_id = str(uuid4())
        first = self.exit([self.animal], 'DONATION', destinatario_externo=self.buyer, operation_id=operation_id)
        again = self.call('post', f'{self.root}/external-exits/', 201, operation_id=operation_id,
                          animal_ids=[str(self.animal.pk)], versiones_origen=[{'animal_id': str(self.animal.pk), 'version': 1}],
                          tipo='DONATION', fecha_efectiva=DAY.isoformat(), responsable_id=str(self.owner.public_id),
                          motivo='Salida externa documentada', destinatario_externo=self.buyer)
        self.assertEqual(first['data'], again['data'])
        self.assertEqual(AnimalFact.objects.filter(kind='EXIT').count(), 1)

    def test_exit_is_recorded_in_the_animal_history_with_its_data(self):
        self.exit([self.animal], 'DONATION', destinatario_externo=self.buyer)
        rows = self.call('get', self.animal_url(self.animal, 'history/'), 200)['data']
        text = str(rows)
        self.assertIn('DONATION', text)
        self.assertIn(self.buyer['nombre'], text)
        self.assertIn(DAY.isoformat(), text)

    def test_future_date_and_worker_without_confirmation_are_rejected(self):
        self.exit([self.animal], 'DONATION', 400, day=timezone.localdate() + timedelta(days=2), destinatario_externo=self.buyer)
        _, client = self.worker()
        animal = Animal.objects.get(pk=self.animal.pk)
        self.call('post', f'{self.root}/external-exits/', 403, client=client, animal_ids=[str(animal.pk)],
                  versiones_origen=[{'animal_id': str(animal.pk), 'version': animal.version}], tipo='DONATION',
                  fecha_efectiva=DAY.isoformat(), responsable_id=str(self.owner.public_id),
                  motivo='Salida externa documentada', destinatario_externo=self.buyer)
        self.assertFalse(AnimalFact.objects.exists())


class AvisoSanitarioTests(SalidasCase):
    """Reconocer un aviso de retiro no equivale a un permiso de movilización (REGLAS 7.3, 7.4; API-035)."""

    def vet_client(self):
        from apps.accounts.credentials import ProfessionalAccreditation
        vet = get_user_model().objects.create_user(nombre='Veterinario QA', phone='+13125550199', phone_verified=True)
        Vinculo.objects.create(user=vet, ranch=self.ranch, scope_type='RANCH', profile='PRIVATE_VET', status='ACTIVE',
            permissions=[p.value for p in PROFILE_CATALOG['1.0']['PRIVATE_VET'].max_permissions],
            valid_from=timezone.now() - timedelta(days=1))
        ProfessionalAccreditation.objects.create(user=vet, ranch=self.ranch, reference='Verificación sintética QA',
            verified_by=self.owner, valid_from=timezone.now() - timedelta(days=1))
        client = APIClient()
        authenticate_client(client, vet)
        return vet, client

    def test_sale_under_withdrawal_needs_the_current_acknowledgement_and_grants_no_authorization(self):
        vet, client = self.vet_client()
        product = self.call('post', '/api/v1/health-products/', 201, client=client, nombre='Producto QA',
                            tipo='MEDICATION', unidad='mL', via='IM')['data']
        self.call('post', self.animal_url(self.animal, 'treatments/'), 201, client=client,
                  fecha_efectiva=(DAY - timedelta(days=2)).isoformat(), responsable_id=str(vet.public_id),
                  producto_id=product['id'], producto_version=1, cantidad=1.5, unidad='mL', via='IM',
                  motivo='Tratamiento documentado QA', retiro_carne_dias=30)
        alerts = self.call('get', f'{self.root}/alerts/', 200, animal_id=str(self.animal.pk))['data']
        self.assertTrue(alerts)
        buyer = {'nombre': 'Comprador sin cuenta QA'}
        self.exit([self.animal], 'EXTERNAL_SALE', 400, destinatario_externo=buyer)
        self.assertFalse(AnimalFact.objects.filter(kind='EXIT').exists())
        result = self.exit([self.animal], 'EXTERNAL_SALE', destinatario_externo=buyer,
                           alertas_reconocidas=[{'alerta_id': a['alerta_id'], 'version': a['version']} for a in alerts])['data']
        self.assertEqual(result['avisos_reconocidos'], len(alerts))
        self.assertFalse(result['autorizacion_sanitaria'])
        self.assertIn('permiso de movilización', result['aviso'])
