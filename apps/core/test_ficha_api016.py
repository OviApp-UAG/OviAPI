"""API-016: ficha completa, compra con edad aproximada y padres desconocidos, foto fallida (RF-05, RF-15, RF-20; A-12, A-28).

La foto se sube por `POST files/` (API-020) contra un almacén en memoria; ninguna prueba toca S3."""

from datetime import date, timedelta
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.files.uploadedfile import SimpleUploadedFile
from django.test import TestCase, override_settings
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalCatalogValue, ExternalAncestor, Parentage
from apps.animals.models import Animal, EstanciaAnimal, Faltante, Medicion
from apps.core.test_integrated_domains import seed_owner
from apps.ranches.models import Vinculo
from apps.storage import almacen_memoria
from apps.storage.almacen_memoria import AlmacenMemoria
from apps.storage.models import EvidenceFile, EvidenceLink
from apps.storage.test_evidencias import RUTA_ARCHIVOS, huella, jpeg

ENTRY = date(2026, 11, 1)


class FichaCase(TestCase):
    def setUp(self):
        self.owner, self.ranch = seed_owner()
        AnimalCatalogValue.objects.create(kind='BREED', code='PELIBUEY', version='1.0', label='Raza sintética QA')
        AnimalCatalogValue.objects.create(kind='COLOR', code='BLANCO', version='1.0', label='Color sintético QA')
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.root = f'/api/v1/ranches/{self.ranch.pk}'

    def evidence(self, purpose='PURCHASE', ranch=None):
        return EvidenceFile.objects.create(
            ranch=ranch or self.ranch, uploader=self.owner, purpose=purpose, status='AVAILABLE',
            content_type='image/jpeg', size_bytes=1, input_sha256='0' * 64, stored_sha256='1' * 64,
            confirmed_at=timezone.now(), object_key=f'qa/{uuid4()}',
        )

    def worker(self):
        user = get_user_model().objects.create_user(nombre='Trabajador QA', phone='+13125550177', phone_verified=True)
        Vinculo.objects.create(
            user=user, ranch=self.ranch, scope_type='RANCH', profile='WORKER', status='ACTIVE',
            permissions=[p.value for p in PROFILE_CATALOG['1.0']['WORKER'].max_permissions],
            valid_from=timezone.now() - timedelta(days=1),
        )
        client = APIClient()
        authenticate_client(client, user)
        return client

    def purchase_payload(self, **overrides):
        data = {
            'folio': 'C-1', 'sexo': 'FEMALE', 'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO',
            'fecha_ingreso': ENTRY.isoformat(), 'propietario_id': str(self.owner.public_id), 'motivo_ingreso': 'PURCHASE',
            'edad_anios': 2, 'edad_meses': 3, 'fecha_estimacion': ENTRY.isoformat(),
            'peso_actual_kg': 41.5, 'fecha_peso': ENTRY.isoformat(), 'evidence_ids': [str(self.evidence().pk)],
        }
        data.update(overrides)
        return {key: value for key, value in data.items() if value is not ...}

    def missing(self, field):
        return {'field': field, 'motivo': 'No pudo obtenerse en la compra', 'responsable_id': str(self.owner.public_id)}

    def call(self, method, url, status, client=None, **data):
        client = client or self.client
        if method == 'get':
            response = client.get(url)
        else:
            data.setdefault('operation_id', str(uuid4()))
            response = client.post(url, data, format='json')
        self.assertEqual(response.status_code, status, response.content)
        return response.json()

    def buy(self, status=201, **overrides):
        return self.call('post', f'{self.root}/animals/', status, **self.purchase_payload(**overrides))

    def complete(self, animal_id, values, status=200, client=None, **extra):
        extra.setdefault('base_version', Animal.objects.get(pk=animal_id).version)
        return self.call('post', f'{self.root}/animals/{animal_id}/completions/', status, client=client,
                         values=values, motivo='Completar la ficha con datos obtenidos', **extra)


class CompraTests(FichaCase):
    def test_complete_purchase_keeps_estimated_age_without_fabricating_birth_date(self):
        data = self.buy()['data']
        animal = Animal.objects.get(pk=data['id'])
        self.assertEqual(data['estado_registro'], 'COMPLETE')
        self.assertIsNone(animal.birth_date)
        self.assertIsNone(data['fecha_nacimiento'])
        self.assertEqual(data['edad']['precision'], 'ESTIMATED')
        self.assertEqual(data['edad_estimada'], {'edad_anios': 2, 'edad_meses': 3, 'fecha_estimacion': ENTRY.isoformat()})
        self.assertEqual((data['faltantes'], data['evidencia_pendiente']), ([], False))

    def test_purchase_requires_explicit_missing_data_and_writes_nothing_otherwise(self):
        body = self.buy(400, peso_actual_kg=..., fecha_peso=...)
        self.assertEqual(body['error']['code'], 'VALIDATION_ERROR')
        self.assertEqual([item['field'] for item in body['error']['details']], ['faltantes'])
        self.assertFalse(Animal.objects.exists())
        self.assertFalse(Faltante.objects.exists())

    def test_purchase_with_missing_age_must_declare_it_not_invent_it(self):
        self.buy(400, edad_anios=..., edad_meses=..., fecha_estimacion=...)
        data = self.buy(edad_anios=..., edad_meses=..., fecha_estimacion=..., faltantes=[self.missing('edad')])['data']
        self.assertEqual(data['estado_registro'], 'PROVISIONAL')
        self.assertEqual(data['edad']['precision'], 'UNKNOWN')
        self.assertEqual([item['campo'] for item in data['faltantes']], ['edad'])

    def test_missing_data_declarations_must_match_what_is_really_missing(self):
        # Declarar faltante un dato aportado, uno desconocido o repetido se rechaza sin escribir.
        self.buy(400, faltantes=[self.missing('peso_actual_kg')])
        self.buy(400, faltantes=[self.missing('raza_codigo')])
        self.buy(400, evidence_ids=[], faltantes=[self.missing('evidence_ids'), self.missing('evidence_ids')])
        self.assertFalse(Animal.objects.exists())

    def test_exact_birth_and_estimate_cannot_be_mixed(self):
        self.buy(400, fecha_nacimiento='2024-01-01')
        self.buy(400, edad_meses=...)
        self.assertFalse(Animal.objects.exists())

    def test_purchase_with_photo_and_weight_missing_is_provisional_with_visible_gaps(self):
        data = self.buy(evidence_ids=[], peso_actual_kg=..., fecha_peso=...,
                        faltantes=[self.missing('evidence_ids'), self.missing('peso_actual_kg')])['data']
        self.assertEqual(data['estado_registro'], 'PROVISIONAL')
        self.assertEqual([item['campo'] for item in data['faltantes']], ['evidence_ids', 'peso_actual_kg'])
        self.assertTrue(all(item['motivo'] for item in data['faltantes']))
        self.assertTrue(data['evidencia_pendiente'])


@override_settings(EVIDENCE_STORAGE_BACKEND=almacen_memoria.RUTA)
class FotoFallidaTests(FichaCase):
    """A-12: la foto fallida deja la misma ficha Pendiente de evidencia; subirla después
    por `POST files/` (API-020) la completa sin otra alta ni cambio de inventario."""

    def setUp(self):
        super().setUp()
        AlmacenMemoria.reiniciar()

    def pending_purchase(self, **overrides):
        return self.buy(evidence_ids=[], faltantes=[self.missing('evidence_ids')], **overrides)['data']

    def upload(self, animal_id, client=None, purpose='PURCHASE', operation_id=None, file_id=None, content=None):
        content = content or jpeg()
        return (client or self.client).post(RUTA_ARCHIVOS, {
            'file_id': str(file_id or uuid4()), 'operation_id': str(operation_id or uuid4()),
            'resource_id': str(animal_id), 'purpose': purpose, 'sha256': huella(content),
            'file': SimpleUploadedFile('foto.jpg', content, content_type='image/jpeg'),
        }, format='multipart')

    def test_failed_photo_leaves_evidence_pending_and_is_visible_in_the_detail(self):
        data = self.pending_purchase()
        self.assertEqual(data['estado_registro'], 'EVIDENCE_PENDING')
        detail = self.call('get', f"{self.root}/animals/{data['id']}/", 200)['data']
        self.assertTrue(detail['evidencia_pendiente'])
        self.assertEqual(detail['faltantes'][0]['campo'], 'evidence_ids')
        self.assertEqual(detail['evidence_ids'], [])
        listed = self.call('get', f'{self.root}/animals/?estado_registro=EVIDENCE_PENDING', 200)['data']
        self.assertEqual([row['id'] for row in listed], [data['id']])

    def test_worker_uploads_photo_to_the_same_record_without_a_new_registration(self):
        data = self.pending_purchase()
        inventory = self.call('get', f'{self.root}/inventory/', 200)['data']['vivos']
        worker = self.worker()
        file_id, operation_id, content = uuid4(), uuid4(), jpeg()
        response = self.upload(data['id'], client=worker, file_id=file_id, operation_id=operation_id, content=content)
        self.assertEqual(response.status_code, 201, response.content)
        detail = self.call('get', f"{self.root}/animals/{data['id']}/", 200)['data']
        self.assertEqual((detail['id'], detail['version'], detail['estado_registro']), (data['id'], 2, 'COMPLETE'))
        self.assertEqual((detail['evidence_ids'], detail['faltantes'], detail['evidencia_pendiente']), ([str(file_id)], [], False))
        self.assertEqual((Animal.objects.count(), EstanciaAnimal.objects.count()), (1, 1))
        self.assertEqual(self.call('get', f'{self.root}/inventory/', 200)['data']['vivos'], inventory)
        self.assertEqual(Faltante.objects.get(field='evidence_ids').status, 'RESOLVED')
        # Reintento de la misma carga: mismo archivo, sin otro vínculo ni otra versión.
        again = self.upload(data['id'], client=worker, file_id=file_id, operation_id=operation_id, content=content)
        self.assertEqual(again.status_code, 201, again.content)
        self.assertEqual((EvidenceLink.objects.count(), Animal.objects.get(pk=data['id']).version), (1, 2))

    def test_photo_keeps_provisional_while_other_data_is_missing_until_completed(self):
        data = self.buy(evidence_ids=[], peso_actual_kg=..., fecha_peso=...,
                        faltantes=[self.missing('evidence_ids'), self.missing('peso_actual_kg')])['data']
        self.assertEqual(self.upload(data['id']).status_code, 201)
        detail = self.call('get', f"{self.root}/animals/{data['id']}/", 200)['data']
        self.assertEqual(detail['estado_registro'], 'PROVISIONAL')
        self.assertEqual([item['campo'] for item in detail['faltantes']], ['peso_actual_kg'])
        result = self.complete(data['id'], {'peso_actual_kg': 40.25, 'fecha_peso': ENTRY.isoformat()})['data']
        self.assertEqual((result['estado_registro'], result['faltantes']), ('COMPLETE', []))
        self.assertEqual(str(Medicion.objects.get(animal_id=data['id']).value), '40.25')

    def test_weight_completed_first_leaves_only_the_photo_pending(self):
        data = self.buy(evidence_ids=[], peso_actual_kg=..., fecha_peso=...,
                        faltantes=[self.missing('evidence_ids'), self.missing('peso_actual_kg')])['data']
        result = self.complete(data['id'], {'peso_actual_kg': 39, 'fecha_peso': ENTRY.isoformat()})['data']
        self.assertEqual(result['estado_registro'], 'EVIDENCE_PENDING')
        self.assertTrue(result['evidencia_pendiente'])

    def test_completions_does_not_accept_photos(self):
        data = self.pending_purchase()
        self.complete(data['id'], {'evidence_ids': [str(self.evidence().pk)]}, 400)
        self.assertEqual(Animal.objects.get(pk=data['id']).evidence.count(), 0)

    def test_worker_cannot_complete_data_that_needs_direct_edit(self):
        data = self.buy(peso_actual_kg=..., fecha_peso=..., faltantes=[self.missing('peso_actual_kg')])['data']
        self.complete(data['id'], {'peso_actual_kg': 40, 'fecha_peso': ENTRY.isoformat()}, 403, client=self.worker())
        self.assertFalse(Medicion.objects.exists())

    def test_completion_rejects_data_that_is_not_missing_and_annulled_records(self):
        data = self.buy()['data']
        self.complete(data['id'], {'sexo': 'MALE'}, 400)
        self.complete(data['id'], {'peso_actual_kg': 50, 'fecha_peso': ENTRY.isoformat()}, 400)
        self.assertEqual(Animal.objects.get(pk=data['id']).sex, 'FEMALE')
        pending = self.buy(folio='C-2', sexo='UNDETERMINED', faltantes=[self.missing('sexo')])['data']
        Animal.objects.filter(pk=pending['id']).update(registry_status='ANNULLED')
        self.complete(pending['id'], {'sexo': 'MALE'}, 409)

    def test_stale_version_is_rejected(self):
        data = self.buy(folio='C-3', sexo='UNDETERMINED', faltantes=[self.missing('sexo')])['data']
        self.complete(data['id'], {'sexo': 'MALE'}, 409, base_version=7)
        self.assertEqual(Animal.objects.get(pk=data['id']).sex, 'UNKNOWN')


class EdadTests(FichaCase):
    def test_age_completion_keeps_estimate_and_does_not_fabricate_birth_date(self):
        data = self.buy(edad_anios=..., edad_meses=..., fecha_estimacion=..., faltantes=[self.missing('edad')])['data']
        result = self.complete(data['id'], {'edad': {'edad_anios': 1, 'edad_meses': 6, 'fecha_estimacion': ENTRY.isoformat()}})['data']
        animal = Animal.objects.get(pk=data['id'])
        self.assertIsNone(animal.birth_date)
        self.assertEqual((animal.estimated_age_years, animal.estimated_age_months), (1, 6))
        self.assertEqual((result['edad']['precision'], result['estado_registro']), ('ESTIMATED', 'COMPLETE'))
        # Una vez estimada ya no es un faltante: no se reemplaza por una fecha exacta desde aquí.
        self.complete(data['id'], {'edad': {'fecha_nacimiento': '2025-05-01'}}, 400)

    def test_age_input_rejects_mixed_or_future_values(self):
        data = self.buy(edad_anios=..., edad_meses=..., fecha_estimacion=..., faltantes=[self.missing('edad')])['data']
        self.complete(data['id'], {'edad': {'fecha_nacimiento': '2025-01-01', 'edad_anios': 1, 'edad_meses': 0,
                                            'fecha_estimacion': ENTRY.isoformat()}}, 400)
        self.complete(data['id'], {'edad': {'fecha_nacimiento': (ENTRY + timedelta(days=1)).isoformat()}}, 400)
        self.assertEqual(Animal.objects.get(pk=data['id']).version, 1)


class PadresDesconocidosTests(FichaCase):
    """A-28: comprado sin padres es admisible; desconocido es explícito y no inventa un ancestro común."""

    unknown = {'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'El vendedor no conoce la filiación.'}

    def genealogy(self, animal_id):
        return self.call('get', f'{self.root}/animals/{animal_id}/genealogy/', 200)['data']

    def test_purchase_with_unknown_parents_does_not_merge_them_into_a_shared_ancestor(self):
        first = self.buy(madre=self.unknown, padre=self.unknown)['data']
        second = self.buy(folio='C-2', madre=self.unknown)['data']
        self.assertEqual(first['estado_registro'], 'COMPLETE')
        for animal_id in (first['id'], second['id']):
            tree = self.genealogy(animal_id)
            self.assertEqual(tree['nodos'], [])
            self.assertEqual([(edge['rol'], edge['tipo'], edge['progenitor_id']) for edge in tree['vinculos']],
                             [('MOTHER', 'UNKNOWN', None), ('FATHER', 'UNKNOWN', None)])
        self.assertFalse(ExternalAncestor.objects.exists())
        self.assertEqual(Parentage.objects.filter(kind='UNKNOWN', parent__isnull=True).count(), 3)

    def test_unknown_parent_without_reason_is_rejected(self):
        self.buy(400, madre={'tipo': 'UNKNOWN', 'certeza': 'DECLARED'})
        self.assertFalse(Animal.objects.exists())

    def test_self_parentage_and_cycles_are_rejected(self):
        mother = self.buy(folio='M-1')['data']
        child = self.buy(folio='H-1', madre={'tipo': 'INTERNAL', 'animal_id': mother['id'], 'certeza': 'DOCUMENTED'})['data']
        self.complete(mother['id'], {'madre': {'tipo': 'INTERNAL', 'animal_id': mother['id'], 'certeza': 'DECLARED'}}, 400)
        self.complete(mother['id'], {'madre': {'tipo': 'INTERNAL', 'animal_id': child['id'], 'certeza': 'DECLARED'}}, 400)
        self.assertFalse(Parentage.objects.filter(animal_id=mother['id']).exists())
        tree = self.genealogy(child['id'])
        self.assertEqual([node['id'] for node in tree['nodos']], [mother['id']])
