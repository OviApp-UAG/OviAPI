"""API-054: oferta comercial y disponibilidad vinculada (RF-21, RF-05, RNF-02; A-29).

Pruebas con PostgreSQL y las rutas reales, con datos y archivos sintéticos.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from itertools import count
from threading import Barrier
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.db import IntegrityError, connection, connections, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import resolve
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalFact
from apps.animals.models import Animal, EstanciaAnimal
from apps.animals.movement_models import TransferProposal, TransferProposalMember
from apps.animals.projections import state_input
from apps.associations.models import Afiliacion, Association
from apps.associations.services import REGLA_VENCIMIENTO, fecha_limite_baja, vencer_si_corresponde
from apps.auditing.models import Auditoria
from apps.core.domain import ranch_today
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo
from apps.ranches.services import OWNER_PERMISSIONS
from apps.storage.almacen_memoria import AlmacenMemoria, RUTA
from apps.storage.models import EvidenceFile, EvidenceLink
from apps.storage.test_evidencias import huella, jpeg
from apps.synchronization.models import Operacion

from . import availability, serializers as inputs
from .models import Offer

PUBLIC_KEYS = {'id', 'version', 'status', 'descripcion', 'photo_ids', 'precio_mxn', 'municipio',
               'visibilidad', 'association_id', 'published_at', 'animal'}


class OfferContractTests(SimpleTestCase):
    def test_documented_routes_resolve_and_require_authentication(self):
        ranch, offer = uuid4(), uuid4()
        root = f'/api/v1/ranches/{ranch}/offers/'
        for path in ['/api/v1/offers/', f'/api/v1/offers/{offer}/', root, f'{root}{offer}/',
                     *(f'{root}{offer}/{step}/' for step in ('publish', 'pause', 'reserve', 'close'))]:
            with self.subTest(path=path):
                self.assertIsNotNone(resolve(path).func)
                self.assertIn(APIClient().get(path).status_code, (401, 403))

    def draft(self, **changes):
        return {'operation_id': str(uuid4()), 'animal_id': str(uuid4()), 'descripcion': 'Borrega de registro, dócil',
                'photo_ids': [], 'municipio': 'Zapopan', 'visibilidad': 'ASSOCIATION',
                'contacto_autorizado': {'canal': 'PHONE', 'valor': '+12025550199', 'consentimiento': True}, **changes}

    def test_offer_input_is_strict(self):
        parsed = inputs.OfferInput(data=self.draft())
        self.assertTrue(parsed.is_valid(), parsed.errors)
        self.assertNotIn('precio_mxn', parsed.validated_data)
        self.assertIsNone(inputs.OfferInput(data=self.draft(precio_mxn=None)).run_validation(self.draft(precio_mxn=None))['precio_mxn'])
        photo = str(uuid4())
        for bad in [
            {'status': 'PUBLISHED'}, {'direccion': 'Calle 1'}, {'visibilidad': 'PUBLIC'}, {'precio_mxn': 0},
            {'precio_mxn': '1500'}, {'precio_mxn': 10.555}, {'photo_ids': [photo, photo]}, {'photo_ids': 'x'},
            {'contacto_autorizado': {'canal': 'PHONE', 'valor': '+12025550199', 'consentimiento': False}},
            {'contacto_autorizado': {'canal': 'PHONE', 'valor': '3312345678', 'consentimiento': True}},
            {'contacto_autorizado': {'canal': 'EMAIL', 'valor': 'sin-arroba', 'consentimiento': True}},
            {'contacto_autorizado': {'canal': 'PHONE', 'valor': '+12025550199', 'consentimiento': True, 'nombre': 'x'}},
            {'descripcion': 'Informes al 33 1234 5678 con el encargado'},
            {'descripcion': 'Escribe a encargado@example.com'},
        ]:
            with self.subTest(bad=bad):
                self.assertFalse(inputs.OfferInput(data=self.draft(**bad)).is_valid())

    def test_patch_never_assigns_status_or_animal(self):
        base = {'operation_id': str(uuid4()), 'base_version': 1}
        self.assertTrue(inputs.OfferPatchInput(data={**base, 'municipio': 'Tala'}).is_valid())
        for bad in [{}, {'status': 'PUBLISHED'}, {'animal_id': str(uuid4())}, {'ranch_id': str(uuid4())}]:
            with self.subTest(bad=bad):
                self.assertFalse(inputs.OfferPatchInput(data={**base, **bad}).is_valid())
        self.assertFalse(inputs.OfferPatchInput(data={'operation_id': str(uuid4()), 'municipio': 'Tala'}).is_valid())

    def test_transitions_require_their_confirmations(self):
        base = {'operation_id': str(uuid4()), 'base_version': 1}
        audience = {'visibilidad': 'ASSOCIATION', 'association_id': str(uuid4())}
        self.assertTrue(inputs.PublishInput(data={**base, 'campos_publicos_confirmados': ['sexo'], 'audiencia_confirmada': audience}).is_valid())
        self.assertFalse(inputs.PublishInput(data={**base, 'audiencia_confirmada': audience}).is_valid())
        self.assertFalse(inputs.PublishInput(data={**base, 'campos_publicos_confirmados': ['observaciones'], 'audiencia_confirmada': audience}).is_valid())
        self.assertFalse(inputs.PublishInput(data={**base, 'campos_publicos_confirmados': [], 'audiencia_confirmada': True}).is_valid())
        self.assertFalse(inputs.PauseInput(data=base).is_valid())
        self.assertTrue(inputs.ReserveInput(data=base).is_valid())
        self.assertFalse(inputs.ReserveInput(data={**base, 'nota_reserva': 'Apartada, llamar al 3312345678'}).is_valid())
        self.assertFalse(inputs.CloseInput(data=base).is_valid())
        self.assertFalse(inputs.CloseInput(data={**base, 'motivo_cierre': 'Retiro de la oferta', 'movement_id': 'x'}).is_valid())


def seed_photo(ranch, owner, animal, purpose='COMMERCIAL', status='AVAILABLE'):
    now = timezone.now()
    photo = EvidenceFile.objects.create(ranch=ranch, uploader=owner, purpose=purpose, status=status,
        content_type='image/jpeg', size_bytes=1, input_size_bytes=1, input_sha256='0' * 64,
        stored_sha256='0' * 64 if status == 'AVAILABLE' else '',
        confirmed_at=now if status == 'AVAILABLE' else None, object_key=f'ensayo/{uuid4()}')
    if status == 'AVAILABLE':
        EvidenceLink.objects.create(file=photo, ranch=ranch, animal=animal, purpose=purpose, linked_at=now)
    return photo


def affiliate(ranch, association, owner, status='ACTIVE'):
    return Afiliacion.objects.create(ranch=ranch, association=association, status=status, shared_sections=[],
        terms_version='1.0', requested_by=owner, requested_at=timezone.now(), active_from=timezone.now())


_phones = count(1000)


def seed_user(nombre):
    # Sin contacto verificado la sesión no entra a rutas de producto (API-005).
    return get_user_model().objects.create_user(nombre=nombre, phone=f'+1202556{next(_phones):04d}', phone_verified=True)


def client_for(user):
    client = APIClient()
    authenticate_client(client, user)
    return client


class OfferBase:
    def seed(self):
        self.owner, self.ranch = seed_owner()
        self.animal, self.stay = seed_animal(self.owner, self.ranch)
        self.association = Association.objects.create(name='Asociación sintética QA')
        self.affiliation = affiliate(self.ranch, self.association, self.owner)
        self.photo = seed_photo(self.ranch, self.owner, self.animal)
        self.client = client_for(self.owner)
        self.root = f'/api/v1/ranches/{self.ranch.pk}'
        self.offers = f'{self.root}/offers/'
        self.today = str(ranch_today(self.ranch))

    def buyer(self):
        buyer, ranch = seed_owner()
        affiliate(ranch, self.association, buyer)
        return buyer, client_for(buyer)

    def worker(self, permissions=('ranch.read', 'animal.read', 'movement.read', 'movement.draft')):
        worker = seed_user('Trabajador QA')
        Vinculo.objects.create(user=worker, ranch=self.ranch, scope_type='RANCH', profile='WORKER', status='ACTIVE',
            permissions=list(permissions), valid_from=timezone.now() - timedelta(days=1))
        return worker, client_for(worker)

    def send(self, method, url, data, expected, client=None):
        response = getattr(client or self.client, method)(url, {'operation_id': str(uuid4()), **data}, format='json')
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    def draft_data(self, **changes):
        return {'animal_id': str(self.animal.pk), 'descripcion': 'Borrega Pelibuey de registro, dócil',
                'photo_ids': [str(self.photo.pk)], 'precio_mxn': 4500.5, 'municipio': 'Zapopan', 'visibilidad': 'ASSOCIATION',
                'contacto_autorizado': {'canal': 'PHONE', 'valor': self.owner.phone, 'consentimiento': True}, **changes}

    def draft(self, client=None, **changes):
        return self.send('post', self.offers, self.draft_data(**changes), 201, client)['data']

    def step(self, offer, name, data=None, expected=200, client=None):
        return self.send('post', f'{self.offers}{offer["id"]}/{name}/', {'base_version': offer['version'], **(data or {})}, expected, client)

    def confirmation(self, fields=('raza_codigo', 'sexo', 'edad', 'folio')):
        return {'campos_publicos_confirmados': list(fields),
                'audiencia_confirmada': {'visibilidad': 'ASSOCIATION', 'association_id': str(self.association.pk)}}

    def published(self, **changes):
        return self.step(self.draft(**changes), 'publish', self.confirmation())['data']

    def listed(self, client, query=''):
        response = client.get('/api/v1/offers/' + query)
        self.assertEqual(response.status_code, 200, response.content)
        return response.json()['data']

    def kill(self):
        return self.send('post', f'{self.root}/animals/{self.animal.pk}/deaths/',
            {'fecha_efectiva': self.today, 'responsable_id': str(self.owner.public_id), 'causa': 'Causa pendiente'}, 201)

    def exit(self, kind, expected=201):
        self.animal.refresh_from_db()
        return self.send('post', f'{self.root}/external-exits/', {
            'animal_ids': [str(self.animal.pk)], 'versiones_origen': [{'animal_id': str(self.animal.pk), 'version': self.animal.version}],
            'fecha_efectiva': self.today, 'responsable_id': str(self.owner.public_id), 'tipo': kind,
            'motivo': 'Salida documentada de ensayo', 'alertas_reconocidas': [],
            'destinatario_externo': {'nombre': 'Destinatario externo QA'}}, expected)


class OfferLifecycleTests(OfferBase, TestCase):
    def setUp(self):
        self.seed()

    def test_me_advertises_only_applicable_commercial_capabilities(self):
        worker, worker_client = self.worker()
        owner_membership, = self.client.get('/api/v1/auth/me/').json()['data']['memberships']
        worker_membership, = worker_client.get('/api/v1/auth/me/').json()['data']['memberships']
        self.assertIn('movement.confirm', owner_membership['permissions'])
        self.assertIn('commercial.publish', owner_membership['permissions'])
        self.assertIn('commercial.prepare', worker_membership['permissions'])
        self.assertNotIn('commercial.publish', worker_membership['permissions'])
        self.assertNotIn('commercial.prepare', Vinculo.objects.get(user=worker, ranch=self.ranch).permissions)

    def test_revoking_publish_permission_closes_the_offer_in_member_patch(self):
        coowner = seed_user('Codueña QA')
        permissions = list(OWNER_PERMISSIONS)
        link = Vinculo.objects.create(user=coowner, ranch=self.ranch, scope_type='RANCH', profile='OWNER',
            status='ACTIVE', permissions=permissions, valid_from=timezone.now() - timedelta(days=1))
        publisher = client_for(coowner)
        draft = self.draft(client=publisher, contacto_autorizado={
            'canal': 'PHONE', 'valor': coowner.phone, 'consentimiento': True,
        })
        offer = self.step(draft, 'publish', self.confirmation(), client=publisher)['data']

        self.send('patch', f'{self.root}/members/{link.pk}/permissions/', {
            'base_version': link.version, 'permissions': [p for p in permissions if p != 'movement.confirm'],
            'motivo': 'Revocación de la facultad de publicación de prueba',
        }, 200)

        persisted = Offer.objects.get(pk=offer['id'])
        self.assertEqual(persisted.status, 'CLOSED')
        self.assertEqual(persisted.closure_kind, 'PERMISSION_WITHDRAWN')
        self.assertEqual(Auditoria.objects.get(resource_id=persisted.pk, action='CLOSE').actor_id, self.owner.pk)
        membership, = publisher.get('/api/v1/auth/me/').json()['data']['memberships']
        self.assertNotIn('commercial.publish', membership['permissions'])

    def test_draft_is_private_and_idempotent(self):
        data = {'operation_id': str(uuid4()), **self.draft_data()}
        first = self.client.post(self.offers, data, format='json')
        self.assertEqual(first.status_code, 201, first.content)
        body = first.json()
        self.assertEqual(body['data']['status'], 'DRAFT')
        self.assertFalse(body['data']['disponible'])
        self.assertEqual(body['data']['contacto_autorizado']['consentimiento'], False)
        receipt = body['meta']['receipt']
        self.assertEqual((receipt['operation_id'], receipt['status'], receipt['resource_id'], receipt['resource_version']),
                         (data['operation_id'], 'CONFIRMED', body['data']['id'], 1))
        again = self.client.post(self.offers, data, format='json')
        # El reintento devuelve el resultado guardado; el acuse durable no conserva el teléfono.
        stored = {**body['data'], 'contacto_autorizado': {'canal': 'PHONE', 'consentimiento': False}}
        self.assertEqual((again.status_code, again.json()['data'], again.json()['meta']['receipt']), (201, stored, receipt))
        self.assertNotIn(self.owner.phone, str(list(Operacion.objects.values_list('response_data', flat=True))))
        changed = self.client.post(self.offers, {**data, 'municipio': 'Tala'}, format='json')
        self.assertEqual((changed.status_code, changed.json()['error']['code']), (409, 'IDEMPOTENCY_CONFLICT'))
        self.assertEqual(Offer.objects.count(), 1)
        self.assertEqual(Auditoria.objects.filter(resource_type='Offer', action='CREATE').count(), 1)
        # Preparar no publica: la audiencia no lo encuentra ni por identificador.
        _, buyer = self.buyer()
        self.assertEqual(self.listed(buyer), [])
        self.assertEqual(buyer.get(f'/api/v1/offers/{body["data"]["id"]}/').status_code, 404)
        self.assertEqual([row['id'] for row in self.listed(self.client)], [body['data']['id']])

    def test_one_open_offer_per_animal_and_only_own_active_animals(self):
        self.draft()
        self.assertEqual(self.send('post', self.offers, self.draft_data(), 409)['error']['code'], 'STATE_CONFLICT')
        other_owner, other_ranch = seed_owner()
        foreign, _ = seed_animal(other_owner, other_ranch, folio='AJ-1')
        self.send('post', self.offers, self.draft_data(animal_id=str(foreign.pk)), 404)
        self.send('post', self.offers, self.draft_data(animal_id=str(uuid4())), 404)
        second, _ = seed_animal(self.owner, self.ranch, folio='QA-2')
        foreign_photo = seed_photo(other_ranch, other_owner, foreign)
        clinical = seed_photo(self.ranch, self.owner, second, purpose='CLINICAL')
        pending = seed_photo(self.ranch, self.owner, second, status='UPLOADING')
        for photo in (foreign_photo, clinical, pending, self.photo):
            self.send('post', self.offers, self.draft_data(animal_id=str(second.pk), photo_ids=[str(photo.pk)]), 400)
        self.assertEqual(Offer.objects.count(), 1)

    def test_worker_prepares_but_only_owner_publishes(self):
        worker, client = self.worker()
        offer = self.draft(client=client)
        offer = self.send('patch', f'{self.offers}{offer["id"]}/', {'base_version': 1, 'municipio': 'Tala'}, 200, client)['data']
        self.assertEqual((offer['municipio'], offer['version']), ('Tala', 2))
        self.assertEqual(self.step(offer, 'publish', self.confirmation(), 403, client)['error']['code'], 'PERMISSION_DENIED')
        published = self.step(offer, 'publish', self.confirmation())['data']
        for name, data in (('pause', {'motivo': 'Pausa pedida por el trabajador'}), ('reserve', {}),
                           ('close', {'motivo_cierre': 'Cierre pedido por el trabajador'})):
            self.step(published, name, data, 403, client)
        _, reader = self.worker(permissions=('ranch.read', 'animal.read', 'movement.read'))
        self.send('post', self.offers, self.draft_data(), 403, reader)
        self.send('patch', f'{self.offers}{offer["id"]}/', {'base_version': published['version'], 'municipio': 'Ameca'}, 403, reader)
        outsider, _ = seed_owner()
        self.send('post', self.offers, self.draft_data(), 404, client_for(outsider))
        self.assertEqual(Offer.objects.get().status, 'PUBLISHED')

    @override_settings(EVIDENCE_STORAGE_BACKEND=RUTA)
    def test_commercial_photo_upload_and_download_follow_offer_visibility(self):
        AlmacenMemoria.reiniciar()
        self.addCleanup(AlmacenMemoria.reiniciar)
        file_id, image = uuid4(), jpeg()
        response = self.client.post('/api/v1/files/', {
            'file_id': str(file_id), 'operation_id': str(uuid4()), 'resource_id': str(self.animal.pk),
            'purpose': 'COMMERCIAL', 'sha256': huella(image),
            'file': SimpleUploadedFile('animal.jpg', image, content_type='image/jpeg'),
        }, format='multipart')
        self.assertEqual(response.status_code, 201, response.content)
        _, buyer = self.buyer()
        outsider, _ = seed_owner()
        link = f'/api/v1/files/{file_id}/download/'
        self.assertEqual(buyer.post(link, {}, format='json').status_code, 404)
        offer = self.published(photo_ids=[str(file_id)])
        self.assertEqual(buyer.post(link, {}, format='json').status_code, 200)
        self.assertEqual(client_for(outsider).post(link, {}, format='json').status_code, 404)
        self.step(offer, 'pause', {'motivo': 'Retiro temporal de publicación'})
        self.assertEqual(buyer.post(link, {}, format='json').status_code, 404)

    def test_publication_checks_photos_audience_consent_and_active_animal(self):
        offer = self.draft(photo_ids=[])
        self.assertIn('photo_ids', str(self.step(offer, 'publish', self.confirmation(), 400)['error']))
        offer = self.send('patch', f'{self.offers}{offer["id"]}/', {'base_version': 1, 'photo_ids': [str(self.photo.pk)],
            'contacto_autorizado': {'canal': 'PHONE', 'valor': '+12025550999', 'consentimiento': True}}, 200)['data']
        # El teléfono de otra persona no se publica aunque el borrador diga que hay consentimiento.
        self.assertIn('contacto_autorizado', str(self.step(offer, 'publish', self.confirmation(), 400)['error']))
        offer = self.send('patch', f'{self.offers}{offer["id"]}/', {'base_version': offer['version'],
            'contacto_autorizado': {'canal': 'PHONE', 'valor': self.owner.phone, 'consentimiento': True}}, 200)['data']
        wrong = {**self.confirmation(), 'audiencia_confirmada': {'visibilidad': 'ASSOCIATION', 'association_id': str(uuid4())}}
        self.step(offer, 'publish', wrong, 400)
        self.step({**offer, 'version': offer['version'] + 1}, 'publish', self.confirmation(), 409)
        Afiliacion.objects.filter(pk=self.affiliation.pk).update(status='ENDED', ended_at=timezone.now())
        self.assertEqual(self.step(offer, 'publish', self.confirmation(), 409)['error']['code'], 'STATE_CONFLICT')
        Afiliacion.objects.filter(pk=self.affiliation.pk).update(status='ACTIVE', ended_at=None)
        report = self.send('post', f'{self.root}/animals/{self.animal.pk}/missing-reports/',
            {'fecha_efectiva': self.today, 'responsable_id': str(self.owner.public_id), 'motivo': 'No apareció en el conteo'}, 201)['data']
        self.assertEqual(self.step(offer, 'publish', self.confirmation(), 409)['error']['code'], 'STATE_CONFLICT')
        self.send('post', f'{self.root}/animals/{self.animal.pk}/missing-reports/{report["id"]}/resolve/',
            {'base_version': 1, 'decision': 'RECOVERED', 'fecha_efectiva': self.today,
             'responsable_id': str(self.owner.public_id), 'motivo': 'Apareció en el potrero vecino'}, 200)
        published = self.step(offer, 'publish', self.confirmation())
        self.assertEqual(published['data']['status'], 'PUBLISHED')
        # La auditoría anota que el contacto cambió, sin copiar el teléfono.
        changes = [change for event in Auditoria.objects.filter(resource_type='Offer') for change in event.changes]
        self.assertIn({'field': 'contacto_valor', 'changed': True, 'redacted': 'SENSITIVE'}, changes)
        self.assertNotIn(self.owner.phone, str(changes))
        self.assertNotIn('+12025550999', str(changes))
        self.assertEqual(published['meta']['receipt']['resource_version'], published['data']['version'])
        row = Offer.objects.get()
        self.assertEqual((row.published_by, row.contact_consent_by, row.association), (self.owner, self.owner, self.association))

    def test_audience_sees_only_chosen_public_fields(self):
        offer = self.step(self.draft(), 'publish', self.confirmation(fields=('sexo', 'edad')))['data']
        buyer_user, buyer = self.buyer()
        rows = self.listed(buyer)
        self.assertEqual(len(rows), 1)
        self.assertEqual(set(rows[0]), PUBLIC_KEYS)
        self.assertEqual(rows[0]['animal'], {'sexo': 'FEMALE', 'edad': {'meses': rows[0]['animal']['edad']['meses'], 'precision': 'EXACT'}})
        self.assertEqual((rows[0]['precio_mxn'], rows[0]['municipio'], rows[0]['photo_ids']), (4500.5, 'Zapopan', [str(self.photo.pk)]))
        detail = buyer.get(f'/api/v1/offers/{offer["id"]}/').json()['data']
        self.assertEqual(set(detail), PUBLIC_KEYS | {'contacto_autorizado'})
        self.assertEqual(detail['contacto_autorizado'], {'canal': 'PHONE', 'valor': self.owner.phone})
        # Nada de la ficha, del rancho ni de su ubicación sale por la oferta.
        text = str(detail)
        for private in (str(self.animal.pk), str(self.ranch.pk), self.ranch.name, self.ranch.descriptive_location,
                        self.ranch.locality, 'QA-1', 'PELIBUEY', str(self.animal.birth_date)):
            self.assertNotIn(private, text)
        # La ficha del animal sigue cerrada para quien solo es audiencia.
        self.assertEqual(buyer.get(f'{self.root}/animals/{self.animal.pk}/').status_code, 404)
        # No son audiencia: un vínculo institucional sin consulta de movimientos (catálogo 1.0),
        # un rancho sin afiliar ni un rancho de otra asociación.
        admin = seed_user('Administración QA')
        Vinculo.objects.create(user=admin, association=self.association, scope_type='ASSOCIATION', profile='ASSOCIATION_ADMIN',
            status='ACTIVE', permissions=['affiliation.read_shared'], valid_from=timezone.now() - timedelta(days=1))
        independent, _ = seed_owner()
        elsewhere, other_ranch = seed_owner()
        affiliate(other_ranch, Association.objects.create(name='Otra asociación QA'), elsewhere)
        for user in (admin, independent, elsewhere):
            client = client_for(user)
            self.assertEqual(self.listed(client), [])
            self.assertEqual(client.get(f'/api/v1/offers/{offer["id"]}/').status_code, 404)
        # Sin permiso de consulta de movimientos en su rancho, un trabajador afiliado tampoco es audiencia.
        _, hand = self.worker(permissions=('ranch.read', 'animal.read'))
        self.assertEqual(self.listed(hand), [])

    def test_price_to_consult_and_filters_never_read_the_private_record(self):
        offer = self.step(self.draft(precio_mxn=None), 'publish', self.confirmation(fields=('sexo',)))['data']
        _, buyer = self.buyer()
        self.assertIsNone(self.listed(buyer)[0]['precio_mxn'])
        for query, found in [('?sexo=FEMALE', True), ('?sexo=MALE', False), ('?raza_codigo=PELIBUEY', False),
                             ('?municipio=zapopan', True), ('?municipio=Tala', False), ('?status=PUBLISHED', True),
                             ('?status=DRAFT', False), (f'?association_id={self.association.pk}', True),
                             (f'?association_id={uuid4()}', False)]:
            with self.subTest(query=query):
                self.assertEqual([row['id'] for row in self.listed(buyer, query)], [offer['id']] if found else [])
        # El rancho publicador busca lo publicado igual que la audiencia, y sus borradores por la ficha.
        self.assertEqual(self.listed(self.client, '?raza_codigo=PELIBUEY'), [])
        second, _ = seed_animal(self.owner, self.ranch, folio='QA-2')
        photo = seed_photo(self.ranch, self.owner, second)
        draft = self.draft(animal_id=str(second.pk), photo_ids=[str(photo.pk)])
        self.assertEqual([row['id'] for row in self.listed(self.client, '?raza_codigo=PELIBUEY')], [draft['id']])
        for query in ('?precio=1', '?status=SOLD', '?sexo=', '?association_id=1', '?sexo=FEMALE&sexo=MALE'):
            with self.subTest(query=query):
                self.assertEqual(buyer.get('/api/v1/offers/' + query).status_code, 400)

    def test_patch_only_while_draft_or_paused_and_with_current_version(self):
        offer = self.draft()
        url = f'{self.offers}{offer["id"]}/'
        self.assertEqual(self.send('patch', url, {'base_version': 7, 'municipio': 'Tala'}, 409)['error']['code'], 'VERSION_CONFLICT')
        same = self.send('patch', url, {'base_version': 1, 'municipio': 'Zapopan'}, 200)['data']
        self.assertEqual(same['version'], 1)  # Sin cambio efectivo no hay versión ni auditoría nuevas.
        self.assertFalse(Auditoria.objects.filter(resource_type='Offer', action='UPDATE').exists())
        self.send('patch', url, {'base_version': 1, 'status': 'PUBLISHED'}, 400)
        self.send('patch', url, {'base_version': 1, 'animal_id': str(uuid4())}, 400)
        published = self.step(offer, 'publish', self.confirmation())['data']
        self.assertEqual(self.send('patch', url, {'base_version': published['version'], 'precio_mxn': 1.0}, 409)['error']['code'], 'STATE_CONFLICT')
        paused = self.step(published, 'pause', {'motivo': 'Se revisa el precio con el dueño'})['data']
        edited = self.send('patch', url, {'base_version': paused['version'], 'precio_mxn': 5000}, 200)['data']
        self.assertEqual((edited['status'], edited['precio_mxn'], edited['motivo_pausa']), ('PAUSED', 5000.0, 'Se revisa el precio con el dueño'))
        other, _ = seed_owner()
        self.assertEqual(client_for(other).patch(url, {'operation_id': str(uuid4()), 'base_version': 1, 'municipio': 'X'}, format='json').status_code, 404)

    def test_reservation_does_not_award_property_or_charge(self):
        offer = self.published()
        before = (EstanciaAnimal.objects.values_list('status', 'custodian_id', 'ranch_id', 'version').get(pk=self.stay.pk),
                  Animal.objects.get(pk=self.animal.pk).version, AnimalFact.objects.count())
        reserved = self.step(offer, 'reserve', {'nota_reserva': 'Apartada hasta el viernes'})['data']
        self.assertEqual((reserved['status'], reserved['nota_reserva'], reserved['disponible']), ('RESERVED', 'Apartada hasta el viernes', True))
        after = (EstanciaAnimal.objects.values_list('status', 'custodian_id', 'ranch_id', 'version').get(pk=self.stay.pk),
                 Animal.objects.get(pk=self.animal.pk).version, AnimalFact.objects.count())
        self.assertEqual(before, after)
        _, buyer = self.buyer()
        row = self.listed(buyer)[0]
        self.assertEqual(row['status'], 'RESERVED')
        self.assertNotIn('nota_reserva', row)
        self.assertEqual(self.step(reserved, 'reserve', {}, 409)['error']['code'], 'STATE_CONFLICT')
        # La reserva se deshace pasando a Pausada con motivo; republicar vuelve a comprobar.
        self.step(reserved, 'pause', {}, 400)
        paused = self.step(reserved, 'pause', {'motivo': 'El interesado no confirmó la compra'})['data']
        self.assertEqual((paused['status'], paused['nota_reserva'], paused['reserved_at']), ('PAUSED', None, None))
        self.assertEqual(self.listed(buyer), [])
        again = self.step(paused, 'publish', self.confirmation(fields=()))['data']
        self.assertEqual((again['status'], again['animal'], again['motivo_pausa']), ('PUBLISHED', {}, None))
        self.assertEqual(self.listed(buyer)[0]['animal'], {})

    def test_commercial_close_and_sale_needs_a_real_movement(self):
        offer = self.published()
        refused = self.step(offer, 'close', {'motivo_cierre': 'Vendida por fuera de la app', 'movement_id': str(uuid4())}, 400)
        self.assertIn('movement_id', str(refused['error']))
        annulled = AnimalFact.objects.create(animal=self.animal, stay=self.stay, kind='EXIT', exit_reason='VENTA',
            effective_date=self.today, responsible=self.owner, reason='Venta registrada por error', annulled=True)
        self.step(offer, 'close', {'motivo_cierre': 'Vendida por fuera de la app', 'movement_id': str(annulled.pk)}, 400)
        self.assertEqual(Offer.objects.get().status, 'PUBLISHED')
        self.step(offer, 'close', {'motivo_cierre': 'corto'}, 400)
        closed = self.step(offer, 'close', {'motivo_cierre': 'El dueño retira la oferta'})['data']
        self.assertEqual(closed['cierre'], {'tipo': 'COMMERCIAL', 'motivo': 'El dueño retira la oferta',
                                            'closed_at': closed['cierre']['closed_at'], 'movement_id': None})
        self.assertFalse(closed['disponible'])
        audit = Auditoria.objects.get(resource_type='Offer', action='CLOSE')
        self.assertEqual((audit.reason, audit.actor_id), ('El dueño retira la oferta', self.owner.pk))
        for name, data in (('publish', self.confirmation()), ('pause', {'motivo': 'Intento sobre una cerrada'}),
                           ('reserve', {}), ('close', {'motivo_cierre': 'Segundo cierre indebido'})):
            self.assertEqual(self.step(closed, name, data, 409)['error']['code'], 'STATE_CONFLICT')
        # Cerrada es historial del rancho: otra oferta del mismo animal es una oferta nueva.
        self.assertEqual(self.draft()['status'], 'DRAFT')
        self.assertEqual(len(self.listed(self.client)), 2)

    def test_manual_sale_close_links_the_confirmed_movement(self):
        offer = self.published()
        # Venta confirmada por una ruta que todavía no avisa a la oferta (p. ej. transferencia aceptada).
        sale = AnimalFact.objects.create(animal=self.animal, stay=self.stay, kind='EXIT', exit_reason='VENTA',
            effective_date=self.today, responsible=self.owner, reason='Venta documentada de ensayo')
        other_owner, other_ranch = seed_owner()
        other_animal, other_stay = seed_animal(other_owner, other_ranch, folio='AJ-9')
        foreign = AnimalFact.objects.create(animal=other_animal, stay=other_stay, kind='EXIT', exit_reason='VENTA',
            effective_date=self.today, responsible=other_owner, reason='Venta de otro rancho')
        self.step(offer, 'close', {'motivo_cierre': 'Venta confirmada al comprador', 'movement_id': str(foreign.pk)}, 400)
        closed = self.step(offer, 'close', {'motivo_cierre': 'Venta confirmada al comprador', 'movement_id': str(sale.pk)})['data']
        self.assertEqual((closed['cierre']['tipo'], closed['cierre']['movement_id']), ('SALE', str(sale.pk)))

    def test_only_a_verified_own_contact_is_published(self):
        # El teléfono de la cuenta está sin verificar: puede ser de otra persona y no se publica.
        get_user_model().objects.filter(pk=self.owner.pk).update(
            email='dueno.qa@example.com', email_verified=True, phone_verified=False)
        offer = self.draft()
        self.assertIn('contacto_autorizado', str(self.step(offer, 'publish', self.confirmation(), 400)['error']))
        self.assertEqual(Offer.objects.get().status, 'DRAFT')
        offer = self.send('patch', f'{self.offers}{offer["id"]}/', {'base_version': 1,
            'contacto_autorizado': {'canal': 'EMAIL', 'valor': 'dueno.qa@example.com', 'consentimiento': True}}, 200)['data']
        published = self.step(offer, 'publish', self.confirmation())['data']
        self.assertEqual(published['contacto_autorizado'], {'canal': 'EMAIL', 'valor': 'dueno.qa@example.com', 'consentimiento': True})

    @override_settings(CONTACT_VERIFICATION_REQUIRED=False)
    def test_demo_without_contact_verification_accepts_the_account_contact(self):
        get_user_model().objects.filter(pk=self.owner.pk).update(phone_verified=False)
        self.assertEqual(self.published()['status'], 'PUBLISHED')

    def test_contact_rectification_requires_new_confirmation(self):
        old_email = 'viejo.qa@example.com'
        new_email = 'actual.qa@example.com'
        owner = get_user_model().objects.filter(pk=self.owner.pk)
        owner.update(email=old_email, email_verified=True)
        old_contact = {'canal': 'EMAIL', 'valor': old_email, 'consentimiento': True}
        draft = self.draft(contacto_autorizado=old_contact)
        self.assertEqual(draft['contacto_autorizado']['valor'], old_email)
        offer = self.step(draft, 'publish', self.confirmation())['data']
        _, buyer = self.buyer()
        url = f'/api/v1/offers/{offer["id"]}/'
        self.assertEqual(buyer.get(url).json()['data']['contacto_autorizado']['valor'], old_email)

        owner.update(email=new_email, email_verified=True)
        self.assertNotIn('contacto_autorizado', buyer.get(url).json()['data'])
        self.assertEqual(self.client.get(url).json()['data']['contacto_autorizado'],
                         {'canal': 'EMAIL', 'valor': None, 'consentimiento': False})
        paused = self.step(offer, 'pause', {'motivo': 'Actualizar contacto de la oferta'})['data']
        corrected = self.send('patch', f'{self.offers}{offer["id"]}/', {
            'base_version': paused['version'],
            'contacto_autorizado': {'canal': 'EMAIL', 'valor': new_email, 'consentimiento': True},
        }, 200)['data']
        self.assertEqual(buyer.get(url).status_code, 404)
        self.step(corrected, 'publish', self.confirmation())
        self.assertEqual(buyer.get(url).json()['data']['contacto_autorizado']['valor'], new_email)

    def test_retry_after_losing_access_gets_no_stored_result(self):
        worker, client = self.worker()
        data = {'operation_id': str(uuid4()), **self.draft_data()}
        self.assertEqual(client.post(self.offers, data, format='json').status_code, 201)
        Vinculo.objects.filter(user=worker).update(permissions=['ranch.read'])
        self.assertEqual(client.post(self.offers, data, format='json').status_code, 403)
        Vinculo.objects.filter(user=worker).update(status='REVOKED', valid_until=timezone.now())
        denied = client.post(self.offers, data, format='json')
        self.assertEqual(denied.status_code, 404)
        self.assertNotIn('data', denied.json())

    def test_reads_never_write(self):
        offer = self.published()
        _, buyer = self.buyer()

        def state():
            return (list(Offer.objects.values_list('version', 'updated_at', 'status')), Operacion.objects.count(),
                    Auditoria.objects.count(), AnimalFact.objects.count())
        before = state()
        for client in (buyer, self.client):
            self.listed(client)
            self.assertEqual(client.get(f'/api/v1/offers/{offer["id"]}/').status_code, 200)
        self.assertEqual(state(), before)
        for method in ('post', 'patch', 'put', 'delete'):
            self.assertEqual(getattr(buyer, method)('/api/v1/offers/', {}, format='json').status_code, 405)
            self.assertEqual(getattr(buyer, method)(f'/api/v1/offers/{offer["id"]}/', {}, format='json').status_code, 405)
        self.assertEqual(self.client.get(self.offers).status_code, 405)

    def test_listing_does_not_query_once_per_offer(self):
        from django.test.utils import CaptureQueriesContext
        self.published()
        _, buyer = self.buyer()
        with CaptureQueriesContext(connection) as one:
            self.listed(buyer)
        for number in range(3):
            animal, _ = seed_animal(self.owner, self.ranch, folio=f'QB-{number}')
            photo = seed_photo(self.ranch, self.owner, animal)
            self.step(self.draft(animal_id=str(animal.pk), photo_ids=[str(photo.pk)]), 'publish', self.confirmation())
        with CaptureQueriesContext(connection) as many:
            self.assertEqual(len(self.listed(buyer)), 4)
        self.assertLessEqual(len(many), len(one) + 1)


class LinkedAvailabilityTests(OfferBase, TestCase):
    """A-29: la oferta deja de estar disponible cuando el animal muere o sale, sin pulsar cerrar."""

    def setUp(self):
        self.seed()
        self.offer = self.published()
        _, self.buyer_client = self.buyer()
        self.assertEqual(len(self.listed(self.buyer_client)), 1)

    def closed(self):
        row = Offer.objects.get(pk=self.offer['id'])
        return row.status, row.closure_kind, row.movement_id

    def assert_withdrawn(self):
        self.assertEqual(self.listed(self.buyer_client), [])
        self.assertEqual(self.buyer_client.get(f'/api/v1/offers/{self.offer["id"]}/').status_code, 404)

    def test_death_closes_the_offer_in_the_same_record(self):
        self.kill()
        self.assertEqual(self.closed(), ('CLOSED', 'DEATH', None))
        self.assert_withdrawn()
        audit = Auditoria.objects.get(resource_type='Offer', action='CLOSE')
        self.assertEqual((audit.actor_id, audit.reason), (self.owner.pk, availability.CLOSURE_REASONS['DEATH']))
        mine = self.client.get(f'/api/v1/offers/{self.offer["id"]}/').json()['data']
        self.assertEqual((mine['status'], mine['disponible'], mine['cierre']['tipo']), ('CLOSED', False, 'DEATH'))
        # Muerte bloquea nueva publicación: ni borrador nuevo ni transición sobre la cerrada.
        self.assertEqual(self.send('post', self.offers, self.draft_data(), 409)['error']['code'], 'STATE_CONFLICT')
        self.step(mine, 'publish', self.confirmation(), 409)

    def test_external_sale_closes_and_links_the_movement(self):
        movement = self.exit('EXTERNAL_SALE')['data']
        self.assertEqual(self.closed(), ('CLOSED', 'SALE', AnimalFact.objects.get(kind='EXIT').pk))
        self.assertEqual(str(self.closed()[2]), movement['id'])
        self.assert_withdrawn()
        mine = self.client.get(f'/api/v1/offers/{self.offer["id"]}/').json()['data']
        self.assertEqual(mine['cierre']['movement_id'], movement['id'])
        # La app no cobra: la oferta no crea importes ni asientos por cerrarse.
        self.assertIsNone(AnimalFact.objects.get(kind='EXIT').amount)
        self.assertEqual(self.send('post', self.offers, self.draft_data(), 409)['error']['code'], 'STATE_CONFLICT')

    def test_slaughter_and_donation_close_without_inventing_a_sale(self):
        self.exit('SLAUGHTER')
        self.assertEqual(self.closed(), ('CLOSED', 'SLAUGHTER', None))
        self.assert_withdrawn()

    def test_donation_closes_as_exit_and_a_draft_is_never_closed(self):
        second, _ = seed_animal(self.owner, self.ranch, folio='QA-2')
        photo = seed_photo(self.ranch, self.owner, second)
        draft = self.draft(animal_id=str(second.pk), photo_ids=[str(photo.pk)])
        self.exit('DONATION')
        self.assertEqual(self.closed(), ('CLOSED', 'EXIT', None))
        self.animal = second
        self.exit('DONATION')
        # El diagrama no tiene DRAFT → CLOSED: el borrador queda, pero ya no puede publicarse.
        row = Offer.objects.get(pk=draft['id'])
        self.assertEqual((row.status, row.closure_kind), ('DRAFT', ''))
        self.assertEqual(self.step(draft, 'publish', self.confirmation(), 409)['error']['code'], 'STATE_CONFLICT')
        edit = self.send('patch', f'{self.offers}{draft["id"]}/', {'base_version': draft['version'], 'municipio': 'Tala'}, 409)
        self.assertEqual(edit['error']['code'], 'STATE_CONFLICT')
        self.assertEqual(Offer.objects.get(pk=draft['id']).version, draft['version'])

    def test_paused_offer_also_closes_when_the_animal_dies(self):
        self.step(self.offer, 'pause', {'motivo': 'Se revisa el precio con el dueño'})
        self.kill()
        self.assertEqual(self.closed(), ('CLOSED', 'DEATH', None))

    def test_closed_missing_report_closes_the_offer(self):
        report = self.send('post', f'{self.root}/animals/{self.animal.pk}/missing-reports/',
            {'fecha_efectiva': self.today, 'responsable_id': str(self.owner.public_id), 'motivo': 'No apareció en el conteo'}, 201)['data']
        self.assertEqual(self.closed(), ('PUBLISHED', '', None))
        self.send('post', f'{self.root}/animals/{self.animal.pk}/missing-reports/{report["id"]}/resolve/',
            {'base_version': 1, 'decision': 'CLOSED', 'fecha_efectiva': self.today,
             'responsable_id': str(self.owner.public_id), 'motivo': 'Se da por perdido tras la búsqueda'}, 200)
        self.assertEqual(self.closed(), ('CLOSED', 'EXIT', None))
        self.assertEqual(Offer.objects.get().closure_reason, availability.CLOSURE_REASONS['MISSING_CLOSED'])
        self.assert_withdrawn()

    def test_pending_transfer_keeps_the_offer_but_blocks_a_new_reservation(self):
        _, destination = seed_owner()
        proposal = TransferProposal.objects.create(origin=self.ranch, destination=destination, status='PENDING_ACCEPTANCE',
            proposed_at=timezone.now() - timedelta(hours=1), expires_at=timezone.now() + timedelta(days=7))
        TransferProposalMember.objects.create(proposal=proposal, animal=self.animal, origin_stay=self.stay, origin_resource_version=1)
        self.assertEqual(len(self.listed(self.buyer_client)), 1)
        mine = self.client.get(f'/api/v1/offers/{self.offer["id"]}/').json()['data']
        self.assertEqual(self.step(mine, 'reserve', {}, 409)['error']['code'], 'STATE_CONFLICT')

    def test_requested_withdrawal_stops_new_publications_but_keeps_the_confirmed_one(self):
        now = timezone.now()
        Afiliacion.objects.filter(pk=self.affiliation.pk).update(
            status='WITHDRAWAL_PENDING', withdrawal_requested_at=now, withdrawal_due_at=fecha_limite_baja(now),
        )
        self.assertEqual(len(self.listed(self.buyer_client)), 1)
        mine = self.client.get(f'/api/v1/offers/{self.offer["id"]}/').json()['data']
        paused = self.step(mine, 'pause', {'motivo': 'Se pidió la baja de la asociación'})['data']
        # Pedir la baja detiene nuevas comparticiones opcionales (REGLAS §2.4).
        self.assertEqual(self.step(paused, 'publish', self.confirmation(), 409)['error']['code'], 'STATE_CONFLICT')
        self.assertEqual(Offer.objects.get().status, 'PAUSED')

    def test_expired_withdrawal_hides_offer_and_photo_before_materialization(self):
        reader_affiliation = Afiliacion.objects.exclude(pk=self.affiliation.pk).get()
        photo_url = f'/api/v1/files/{self.photo.pk}/'
        now = timezone.now()
        requested = now - timedelta(days=14)
        for affiliation in (self.affiliation, reader_affiliation):
            with self.subTest(ranch=affiliation.ranch_id):
                self.assertEqual(self.buyer_client.get(photo_url).status_code, 200)
                rows = Afiliacion.objects.filter(pk=affiliation.pk)
                rows.update(status='WITHDRAWAL_PENDING', active_from=requested - timedelta(days=1),
                            withdrawal_requested_at=requested, withdrawal_due_at=fecha_limite_baja(requested))
                self.assert_withdrawn()
                self.assertEqual(self.buyer_client.get(photo_url).status_code, 404)
                self.assertEqual(rows.get().status, 'WITHDRAWAL_PENDING')
                rows.update(status='ACTIVE', active_from=affiliation.active_from,
                            withdrawal_requested_at=None, withdrawal_due_at=None)

    def test_suspended_association_hides_offers_and_prevents_publication(self):
        Association.objects.filter(pk=self.association.pk).update(status='SUSPENDED')
        self.assert_withdrawn()
        paused = self.step(self.offer, 'pause', {'motivo': 'La asociación se suspendió'})['data']
        self.step(paused, 'publish', self.confirmation(), 409)

    def test_animal_under_review_is_not_eligible_for_offers(self):
        Animal.objects.filter(pk=self.animal.pk).update(registry_status='UNDER_REVIEW')
        self.assert_withdrawn()
        self.step(self.offer, 'reserve', {}, 409)
        paused = self.step(self.offer, 'pause', {'motivo': 'La ficha está en revisión'})['data']
        self.step(paused, 'publish', self.confirmation(), 409)
        self.step(paused, 'close', {'motivo_cierre': 'Retiro por ficha en revisión'})
        self.send('post', self.offers, self.draft_data(), 409)

    def test_a_withdrawn_offer_does_not_come_back_by_itself(self):
        link = Vinculo.objects.get(user=self.owner, ranch=self.ranch)
        Vinculo.objects.filter(pk=link.pk).update(permissions=['ranch.read', 'movement.read'], access_revision=link.access_revision + 1)
        self.assert_withdrawn()
        # Devolver el permiso no vuelve a publicar lo que se retiró.
        Vinculo.objects.filter(pk=link.pk).update(permissions=link.permissions, access_revision=link.access_revision + 2)
        self.assert_withdrawn()
        # Terminar la afiliación y afiliarse otra vez tampoco.
        Afiliacion.objects.filter(pk=self.affiliation.pk).update(status='ENDED', ended_at=timezone.now())
        affiliate(self.ranch, self.association, self.owner)
        self.assert_withdrawn()
        mine = self.client.get(f'/api/v1/offers/{self.offer["id"]}/').json()['data']
        self.assertEqual((mine['status'], mine['no_disponible_por']), ('PUBLISHED', ['PUBLISHER_PERMISSION', 'AUDIENCE']))
        self.assertEqual(self.step(mine, 'reserve', {}, 409)['error']['code'], 'STATE_CONFLICT')
        # Solo una nueva confirmación del dueño la restablece.
        paused = self.step(mine, 'pause', {'motivo': 'Se vuelve a confirmar la publicación'})['data']
        self.step(paused, 'publish', self.confirmation())
        self.assertEqual(len(self.listed(self.buyer_client)), 1)

    def test_failed_exit_does_not_close_the_offer(self):
        self.animal.refresh_from_db()
        self.send('post', f'{self.root}/external-exits/', {
            'animal_ids': [str(self.animal.pk)], 'versiones_origen': [{'animal_id': str(self.animal.pk), 'version': self.animal.version + 5}],
            'fecha_efectiva': self.today, 'responsable_id': str(self.owner.public_id), 'tipo': 'EXTERNAL_SALE',
            'motivo': 'Salida con versión vieja', 'alertas_reconocidas': [],
            'destinatario_externo': {'nombre': 'Destinatario externo QA'}}, 409)
        self.assertEqual(self.closed(), ('PUBLISHED', '', None))
        self.assertEqual(len(self.listed(self.buyer_client)), 1)

    def test_missing_animal_is_hidden_without_closing_and_returns_when_recovered(self):
        report = self.send('post', f'{self.root}/animals/{self.animal.pk}/missing-reports/',
            {'fecha_efectiva': self.today, 'responsable_id': str(self.owner.public_id), 'motivo': 'No apareció en el conteo'}, 201)['data']
        self.assertEqual(self.closed(), ('PUBLISHED', '', None))
        self.assert_withdrawn()
        mine = self.client.get(f'/api/v1/offers/{self.offer["id"]}/').json()['data']
        self.assertEqual((mine['disponible'], mine['no_disponible_por']), (False, ['ANIMAL_NOT_AVAILABLE']))
        self.assertEqual(self.step(mine, 'reserve', {}, 409)['error']['code'], 'STATE_CONFLICT')
        self.send('post', f'{self.root}/animals/{self.animal.pk}/missing-reports/{report["id"]}/resolve/',
            {'base_version': 1, 'decision': 'RECOVERED', 'fecha_efectiva': self.today,
             'responsable_id': str(self.owner.public_id), 'motivo': 'Apareció en el potrero vecino'}, 200)
        self.assertEqual(len(self.listed(self.buyer_client)), 1)

    def test_sql_availability_matches_the_inventory_projection(self):
        def both():
            row = availability.with_availability(Offer.objects.select_related('animal', 'stay')).get(pk=self.offer['id'])
            stay = EstanciaAnimal.objects.select_related('animal', 'ranch').get(pk=self.stay.pk)
            # Una transferencia pendiente no retira la oferta ya publicada.
            projected = state_input(stay, ranch_today(self.ranch))['estado_inventario'] in ('ACTIVE', 'TRANSFER_PENDING')
            return 'ANIMAL_NOT_AVAILABLE' not in availability.unavailable_reasons(row), projected
        self.assertEqual(both(), (True, True))
        Animal.objects.filter(pk=self.animal.pk).update(registry_status='ANNULLED')
        self.assertEqual(both(), (False, False))
        Animal.objects.filter(pk=self.animal.pk).update(registry_status='PROVISIONAL')
        report = AnimalFact.objects.create(animal=self.animal, stay=self.stay, kind='MISSING', effective_date=self.today,
            responsible=self.owner, reason='Extravío de ensayo')
        self.assertEqual(both(), (False, False))
        AnimalFact.objects.create(animal=self.animal, stay=self.stay, kind='RECOVERED', resolves=report,
            effective_date=self.today, responsible=self.owner, reason='Recuperación de ensayo')
        self.assertEqual(both(), (True, True))
        dead = AnimalFact.objects.create(animal=self.animal, stay=self.stay, kind='DEATH', effective_date=self.today, responsible=self.owner)
        self.assertEqual(both(), (False, False))
        AnimalFact.objects.filter(pk=dead.pk).update(annulled=True)
        self.assertEqual(both(), (True, True))

    def test_annulled_record_is_never_offered(self):
        # Con un extravío recuperado la proyección de inventario vuelve a decir ACTIVE aunque la
        # ficha esté anulada; la oferta mira la anulación por su cuenta.
        report = AnimalFact.objects.create(animal=self.animal, stay=self.stay, kind='MISSING', effective_date=self.today,
            responsible=self.owner, reason='Extravío de ensayo')
        AnimalFact.objects.create(animal=self.animal, stay=self.stay, kind='RECOVERED', resolves=report,
            effective_date=self.today, responsible=self.owner, reason='Recuperación de ensayo')
        Animal.objects.filter(pk=self.animal.pk).update(registry_status='ANNULLED')
        self.assert_withdrawn()
        mine = self.client.get(f'/api/v1/offers/{self.offer["id"]}/').json()['data']
        self.assertEqual(self.step(mine, 'reserve', {}, 409)['error']['code'], 'STATE_CONFLICT')
        paused = self.step(mine, 'pause', {'motivo': 'La ficha fue anulada por error de alta'})['data']
        self.assertEqual(self.step(paused, 'publish', self.confirmation(), 409)['error']['code'], 'STATE_CONFLICT')

    def test_withdrawn_permission_hides_at_once_and_closes(self):
        Vinculo.objects.filter(user=self.owner, ranch=self.ranch).update(status='REVOKED', valid_until=timezone.now())
        self.assert_withdrawn()  # En línea el retiro surte efecto en la siguiente lectura.
        successor, _ = seed_owner()
        Vinculo.objects.create(user=successor, ranch=self.ranch, scope_type='RANCH', profile='OWNER', status='ACTIVE',
            permissions=['ranch.read', 'movement.read', 'movement.draft', 'movement.confirm'], valid_from=timezone.now() - timedelta(days=1))
        mine = client_for(successor).get(f'/api/v1/offers/{self.offer["id"]}/').json()['data']
        self.assertEqual((mine['status'], mine['disponible'], mine['no_disponible_por']), ('PUBLISHED', False, ['PUBLISHER_PERMISSION']))
        with transaction.atomic():
            closed = availability.on_permission_withdrawn(self.ranch.pk, self.owner, successor)
        self.assertEqual([str(row.pk) for row in closed], [self.offer['id']])
        self.assertEqual(self.closed(), ('CLOSED', 'PERMISSION_WITHDRAWN', None))
        self.assertEqual(Auditoria.objects.get(resource_type='Offer', action='CLOSE').actor_id, successor.pk)

    def test_losing_the_publish_grant_also_hides_the_offer(self):
        Vinculo.objects.filter(user=self.owner, ranch=self.ranch).update(permissions=['ranch.read', 'movement.read'])
        self.assert_withdrawn()

    def test_ended_affiliation_removes_the_audience(self):
        Afiliacion.objects.filter(pk=self.affiliation.pk).update(status='ENDED', ended_at=timezone.now())
        self.assert_withdrawn()
        mine = self.client.get(f'/api/v1/offers/{self.offer["id"]}/').json()['data']
        self.assertEqual(mine['no_disponible_por'], ['AUDIENCE'])
        with transaction.atomic():
            availability.on_audience_ended(self.affiliation, self.owner)
        self.assertEqual(self.closed(), ('CLOSED', 'PERMISSION_WITHDRAWN', None))

    def test_withdrawal_deadline_closes_published_offer_and_preserves_system_actor(self):
        self.send('post', f'{self.root}/affiliations/{self.affiliation.pk}/withdraw/', {
            'base_version': self.affiliation.version, 'motivo': 'Solicitud de retiro de afiliación de prueba',
        }, 202)
        ended_at = timezone.now() - timedelta(seconds=1)
        Afiliacion.objects.filter(pk=self.affiliation.pk).update(
            withdrawal_requested_at=ended_at - timedelta(hours=1), withdrawal_due_at=ended_at,
        )

        self.assertTrue(vencer_si_corresponde(self.affiliation.pk))
        self.assertFalse(vencer_si_corresponde(self.affiliation.pk))
        self.assert_withdrawn()
        offer = Offer.objects.get(pk=self.offer['id'])
        self.assertEqual((offer.status, offer.closed_at, offer.closed_by_id), ('CLOSED', ended_at, None))
        event = Auditoria.objects.get(resource_id=offer.pk, action='CLOSE')
        self.assertEqual(event.actor_type, 'SYSTEM')
        self.assertEqual(event.system_rule, REGLA_VENCIMIENTO)

    def test_published_data_is_not_replaced_by_later_changes(self):
        Animal.objects.filter(pk=self.animal.pk).update(breed_code='DORPER', sex='MALE')
        shown = self.listed(self.buyer_client)[0]['animal']
        self.assertEqual((shown['raza_codigo'], shown['sexo'], shown['folio']), ('PELIBUEY', 'FEMALE', 'QA-1'))
        self.exit('EXTERNAL_SALE')
        # Tras la venta el historial queda en el rancho que publicó, con lo que él confirmó.
        mine = self.client.get(f'/api/v1/offers/{self.offer["id"]}/').json()['data']
        self.assertEqual((mine['animal']['raza_codigo'], mine['status']), ('PELIBUEY', 'CLOSED'))
        # Sus filtros tampoco leen la ficha que ahora corrige otro dueño.
        self.assertEqual(self.listed(self.client, '?raza_codigo=DORPER'), [])
        self.assertEqual(len(self.listed(self.client, '?raza_codigo=PELIBUEY')), 1)
        new_owner, new_ranch = seed_owner()
        affiliate(new_ranch, self.association, new_owner)
        EstanciaAnimal.objects.create(animal=self.animal, ranch=new_ranch, custodian=new_owner,
            entry_date=ranch_today(new_ranch), entry_reason='PURCHASE')
        client = client_for(new_owner)
        # El nuevo dueño no hereda la oferta, su foto ni su contacto; prepara la suya con datos propios.
        self.assertEqual(client.get(f'/api/v1/offers/{self.offer["id"]}/').status_code, 404)
        self.assertEqual(self.listed(client), [])
        reuse = {**self.draft_data(), 'contacto_autorizado': {'canal': 'PHONE', 'valor': new_owner.phone, 'consentimiento': True}}
        self.send('post', f'/api/v1/ranches/{new_ranch.pk}/offers/', reuse, 400, client)
        own = self.send('post', f'/api/v1/ranches/{new_ranch.pk}/offers/', {**reuse, 'photo_ids': []}, 201, client)['data']
        self.assertEqual((own['status'], own['ranch_id']), ('DRAFT', str(new_ranch.pk)))
        # Y el rancho anterior ya no puede ofrecer un animal que salió.
        self.send('post', self.offers, self.draft_data(), 409)


class OfferDatabaseRuleTests(OfferBase, TestCase):
    def setUp(self):
        self.seed()

    def row(self, **changes):
        return {'ranch': self.ranch, 'animal': self.animal, 'stay': self.stay, 'description': 'Oferta directa de ensayo',
                'municipality': 'Zapopan', 'contact_channel': 'PHONE', 'contact_value': self.owner.phone, **changes}

    def assert_rejected(self, **changes):
        with self.assertRaises(IntegrityError), transaction.atomic():
            Offer.objects.create(**self.row(**changes))
            with connection.cursor() as cursor:
                cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')

    def test_database_keeps_the_offer_rules(self):
        other_owner, other_ranch = seed_owner()
        other_animal, other_stay = seed_animal(other_owner, other_ranch, folio='AJ-1')
        self.assert_rejected(status='SOLD')
        self.assert_rejected(visibility='PUBLIC')
        self.assert_rejected(contact_channel='WHATSAPP')
        self.assert_rejected(price_mxn=0)
        self.assert_rejected(description='')
        self.assert_rejected(status='PUBLISHED')  # Sin publicación, audiencia ni consentimiento.
        self.assert_rejected(status='CLOSED')  # Sin instante ni tipo de cierre.
        self.assert_rejected(status='CLOSED', closed_at=timezone.now(), closure_kind='SALE')  # Venta sin movimiento.
        self.assert_rejected(closure_kind='COMMERCIAL')  # Cierre sin estado cerrado.
        self.assert_rejected(animal=other_animal)  # El animal no es el de la estancia.
        self.assert_rejected(ranch=other_ranch)  # El rancho no es el de la estancia.
        Offer.objects.create(**self.row())
        self.assert_rejected()  # Segunda oferta abierta de la misma estancia.
        Offer.objects.update(status='CLOSED', closed_at=timezone.now(), closure_kind='COMMERCIAL')
        Offer.objects.create(**self.row())
        self.assertEqual(Offer.objects.count(), 2)


class OfferConcurrencyTests(OfferBase, TransactionTestCase):
    def race(self, attempt):
        barrier = Barrier(2)

        def run(index):
            try:
                barrier.wait(timeout=10)
                return attempt(index)
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=2) as executor:
            return sorted(executor.map(run, range(2)))

    def test_two_simultaneous_drafts_leave_one_offer(self):
        self.seed()
        clients = [client_for(self.owner), client_for(self.owner)]
        outcomes = self.race(lambda index: clients[index].post(
            self.offers, {'operation_id': str(uuid4()), **self.draft_data()}, format='json').status_code)
        self.assertEqual(outcomes, [201, 409])
        self.assertEqual(Offer.objects.count(), 1)

    def test_same_operation_sent_twice_at_once_applies_once(self):
        self.seed()
        clients = [client_for(self.owner), client_for(self.owner)]
        data = {'operation_id': str(uuid4()), **self.draft_data()}
        outcomes = self.race(lambda index: clients[index].post(self.offers, data, format='json').status_code)
        self.assertEqual(outcomes, [201, 201])
        self.assertEqual((Offer.objects.count(), Operacion.objects.filter(kind='OFFER_CREATE').count()), (1, 1))

    def test_close_and_death_at_once_close_exactly_once(self):
        self.seed()
        offer = self.published()
        clients = [client_for(self.owner), client_for(self.owner)]

        def attempt(index):
            if index == 0:
                return clients[0].post(f'{self.offers}{offer["id"]}/close/', {'operation_id': str(uuid4()),
                    'base_version': offer['version'], 'motivo_cierre': 'El dueño retira la oferta'}, format='json').status_code
            return clients[1].post(f'{self.root}/animals/{self.animal.pk}/deaths/', {'operation_id': str(uuid4()),
                'fecha_efectiva': self.today, 'responsable_id': str(self.owner.public_id), 'causa': 'Causa pendiente'}, format='json').status_code
        outcomes = self.race(attempt)
        row = Offer.objects.get()
        # La muerte siempre se registra; el cierre manual gana o encuentra la oferta ya cerrada.
        self.assertIn(outcomes, ([200, 201], [201, 409]))
        self.assertEqual((row.status, row.closure_kind), ('CLOSED', 'COMMERCIAL' if outcomes == [200, 201] else 'DEATH'))
        self.assertEqual(Auditoria.objects.filter(resource_type='Offer', action='CLOSE').count(), 1)
        self.assertEqual(row.version, offer['version'] + 1)
