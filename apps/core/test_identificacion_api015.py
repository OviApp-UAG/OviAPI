"""API-015: identidad, folio e identificación oficial (RF-05, RF-15, RNF-07; REGLAS 5.1 y 5.2)."""

from datetime import timedelta
from io import StringIO
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.core.management import call_command
from django.db import IntegrityError, transaction
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalCatalogValue
from apps.animals.models import EstanciaAnimal, IdentificadorAnimal
from apps.core.models import Auditoria
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo
from apps.reproduction.services import IdentifierConflictError, ValidationError, create_identifier


class CatalogoInicialTests(TestCase):
    def load(self):
        out = StringIO()
        call_command('load_animal_catalog', stdout=out)
        return out.getvalue()

    def test_command_loads_only_the_documented_examples_and_is_idempotent(self):
        self.assertIn('4 creados', self.load())
        self.assertIn('0 creados', self.load())
        values = set(AnimalCatalogValue.objects.filter(version='1.0').values_list('kind', 'code'))
        self.assertEqual(values, {('BREED', 'PELIBUEY'), ('BREED', 'KATAHDIN'), ('COLOR', 'BLANCO'), ('COLOR', 'NEGRO')})

    def test_command_does_not_overwrite_existing_values_or_other_versions(self):
        AnimalCatalogValue.objects.create(kind='BREED', code='PELIBUEY', version='1.0', label='Etiqueta previa', active=False)
        AnimalCatalogValue.objects.create(kind='BREED', code='PELIBUEY', version='2.0', label='Versión posterior')
        self.load()
        previous = AnimalCatalogValue.objects.get(kind='BREED', code='PELIBUEY', version='1.0')
        self.assertEqual((previous.label, previous.active), ('Etiqueta previa', False))
        self.assertEqual(AnimalCatalogValue.objects.filter(code='PELIBUEY').count(), 2)


class IdentificacionOficialTests(TestCase):
    def setUp(self):
        self.owner, self.ranch = seed_owner()

    def animal(self, folio):
        return seed_animal(self.owner, self.ranch, folio)[0]

    def identifier(self, animal, tipo, valor, emisor, **extra):
        return create_identifier(
            author=self.owner, animal=animal, ranch=self.ranch, tipo=tipo, valor=valor, emisor=emisor,
            valid_from=timezone.now(), **extra,
        )

    def test_siniiga_cannot_repeat_between_animals_even_with_another_issuer(self):
        first, second = self.animal('A-1'), self.animal('B-2')
        self.identifier(first, 'SINIIGA', '000123', 'SINIIGA')
        with self.assertRaises(IdentifierConflictError):
            self.identifier(second, 'SINIIGA', '000123', 'OTRO EMISOR')
        self.assertEqual(IdentificadorAnimal.objects.filter(tipo='SINIIGA', valor='000123').count(), 1)

    def test_other_official_identifier_still_distinguishes_issuers(self):
        first, second = self.animal('A-1'), self.animal('B-2')
        self.identifier(first, 'OFFICIAL', 'A-77', 'EMISOR UNO')
        self.identifier(second, 'OFFICIAL', 'A-77', 'EMISOR DOS')
        self.assertEqual(IdentificadorAnimal.objects.filter(tipo='OFFICIAL', valor='A-77').count(), 2)

    def test_retired_siniiga_stays_reserved_for_other_animals_with_any_issuer(self):
        first, second = self.animal('A-1'), self.animal('B-2')
        retired = self.identifier(first, 'SINIIGA', '000555', 'SINIIGA')
        retired.status = 'RETIRED'
        retired.retired_at = timezone.now()
        retired.save(update_fields=['status', 'retired_at'])
        with self.assertRaises(IdentifierConflictError):
            self.identifier(second, 'SINIIGA', '000555', 'OTRO EMISOR')

    def test_leading_zeros_are_preserved_and_not_confused_with_the_number(self):
        first, second = self.animal('A-1'), self.animal('B-2')
        self.assertEqual(self.identifier(first, 'SINIIGA', '000123', 'SINIIGA').valor, '000123')
        self.identifier(second, 'SINIIGA', '123', 'SINIIGA')
        self.assertEqual(
            set(IdentificadorAnimal.objects.values_list('valor', flat=True)), {'000123', '123'},
        )

    def test_database_blocks_siniiga_with_another_issuer_even_without_the_service(self):
        first, second = self.animal('A-1'), self.animal('B-2')
        now = timezone.now()
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                IdentificadorAnimal.objects.bulk_create([
                    IdentificadorAnimal(animal=first, ranch=self.ranch, tipo='SINIIGA', valor='000888', emisor='UNO', valid_from=now),
                    IdentificadorAnimal(animal=second, ranch=self.ranch, tipo='SINIIGA', valor='000888', emisor='DOS', valid_from=now),
                ])
        self.assertFalse(IdentificadorAnimal.objects.filter(valor='000888').exists())

    def test_new_identifier_is_declared_and_cannot_be_created_as_verified(self):
        identifier = self.identifier(self.animal('A-1'), 'SINIIGA', '000321', 'SINIIGA')
        self.assertEqual(identifier.verification_status, 'DECLARED')
        self.assertIsNone(identifier.verified_at)
        self.assertIsNone(identifier.verified_by)
        with self.assertRaises(ValidationError):
            self.identifier(self.animal('B-2'), 'SINIIGA', '000322', 'SINIIGA', verification_status='VERIFIED')
        self.assertFalse(IdentificadorAnimal.objects.filter(valor='000322').exists())

    def test_verification_fields_must_match_the_verification_status(self):
        identifier = self.identifier(self.animal('A-1'), 'SINIIGA', '000400', 'SINIIGA')
        query = IdentificadorAnimal.objects.filter(pk=identifier.pk)
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                query.update(verification_status='VERIFIED')
        with self.assertRaises(IntegrityError):
            with transaction.atomic():
                query.update(verified_at=timezone.now())
        query.update(verification_status='VERIFIED', verified_at=timezone.now(), verified_by=self.owner)
        identifier.refresh_from_db()
        self.assertEqual(identifier.verification_status, 'VERIFIED')


class ApiCase(TestCase):
    def setUp(self):
        self.owner, self.ranch = seed_owner()
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.root = f'/api/v1/ranches/{self.ranch.pk}'

    def animal_url(self, animal, suffix='', ranch=None):
        return f'/api/v1/ranches/{(ranch or self.ranch).pk}/animals/{animal.pk}/{suffix}'

    def stranger(self):
        owner, ranch = seed_owner()
        client = APIClient()
        authenticate_client(client, owner)
        return owner, ranch, client

    def reader(self):
        user = get_user_model().objects.create_user(nombre='Consulta QA', phone='+13125550142', phone_verified=True)
        Vinculo.objects.create(
            user=user, ranch=self.ranch, scope_type='RANCH', profile='OWNER', status='ACTIVE',
            permissions=['ranch.read', 'animal.read'], valid_from=timezone.now() - timedelta(days=1),
        )
        client = APIClient()
        authenticate_client(client, user)
        return client

    def call(self, method, url, status, client=None, **data):
        client = client or self.client
        if method == 'get':
            response = client.get(url)
        else:
            data.setdefault('operation_id', str(uuid4()))
            response = getattr(client, method)(url, data, format='json')
        self.assertEqual(response.status_code, status, response.content)
        return response.json()


class FolioCorrectionApiTests(ApiCase):
    def correct(self, animal, folio, status=200, client=None, ranch=None, **data):
        data.setdefault('base_version', animal.__class__.objects.get(pk=animal.pk).version)
        return self.call(
            'post', self.animal_url(animal, 'folio-corrections/', ranch), status, client=client,
            folio=folio, motivo='Corrección de captura', **data,
        )

    def test_correction_changes_the_folio_without_changing_identity_and_audits(self):
        animal, stay = seed_animal(self.owner, self.ranch, 'A-1')
        operation_id = str(uuid4())
        data = self.correct(animal, '000124', operation_id=operation_id)['data']
        self.assertEqual((data['id'], data['folio'], data['version']), (str(animal.pk), '000124', 2))
        self.assertEqual(dict(stay.folios.values_list('folio_normalizado', 'status')), {'A-1': 'RETIRED', '000124': 'EFFECTIVE'})
        self.assertEqual(Auditoria.objects.filter(operation__operation_id=operation_id).count(), 1)
        self.assertEqual(self.call('get', self.animal_url(animal), 200)['data']['folio'], '000124')

    def test_retired_folio_stays_reserved_for_other_animals(self):
        first, _ = seed_animal(self.owner, self.ranch, 'A-1')
        second, _ = seed_animal(self.owner, self.ranch, 'B-2')
        self.correct(first, 'A-9')
        self.assertEqual(self.correct(second, 'a-1', 409)['error']['code'], 'ANIMAL_FOLIO_CONFLICT')

    def test_conflict_ignores_case_and_leaves_the_animal_untouched(self):
        seed_animal(self.owner, self.ranch, 'A-1')
        animal, stay = seed_animal(self.owner, self.ranch, 'B-2')
        self.assertEqual(self.correct(animal, 'a-1', 409)['error']['code'], 'ANIMAL_FOLIO_CONFLICT')
        animal.refresh_from_db()
        self.assertEqual(animal.version, 1)
        self.assertEqual(list(stay.folios.values_list('folio', 'status')), [('B-2', 'EFFECTIVE')])

    def test_same_folio_can_exist_in_another_ranch(self):
        seed_animal(self.owner, self.ranch, 'A-1')
        owner, ranch, client = self.stranger()
        foreign, _ = seed_animal(owner, ranch, 'Q-1')
        data = self.correct(foreign, 'a-1', client=client, ranch=ranch)['data']
        self.assertEqual(data['folio'], 'a-1')

    def test_same_normalized_folio_is_not_a_correction(self):
        animal, _ = seed_animal(self.owner, self.ranch, 'B-2')
        self.assertEqual(self.correct(animal, 'b-2', 400)['error']['code'], 'VALIDATION_ERROR')

    def test_folio_reason_and_fields_are_validated(self):
        animal, _ = seed_animal(self.owner, self.ranch, 'A-1')
        for folio in ('AB CD', 'X' * 21, '', 123, None, 'Ñ-1', ['A-2']):
            self.assertEqual(self.correct(animal, folio, 400)['error']['code'], 'VALIDATION_ERROR', folio)
        url = self.animal_url(animal, 'folio-corrections/')
        self.call('post', url, 400, base_version=1, folio='N-1', motivo='corto')
        self.call('post', url, 400, folio='N-1', motivo='Corrección de captura')
        self.call('post', url, 400, base_version=1, folio='N-1', motivo='Corrección de captura', sexo='MALE')
        self.assertEqual(self.correct(animal, 'N' * 20)['data']['folio'], 'N' * 20)

    def test_replay_returns_the_same_result_and_a_changed_payload_conflicts(self):
        animal, stay = seed_animal(self.owner, self.ranch, 'A-1')
        payload = {'operation_id': str(uuid4()), 'base_version': 1}
        first = self.correct(animal, 'N-1', **payload)
        second = self.correct(animal, 'N-1', **payload)
        self.assertEqual(first['data'], second['data'])
        self.assertEqual(stay.folios.count(), 2)
        self.assertEqual(self.correct(animal, 'N-2', 409, **payload)['error']['code'], 'IDEMPOTENCY_CONFLICT')

    def test_stale_version_conflicts(self):
        animal, _ = seed_animal(self.owner, self.ranch, 'A-1')
        self.correct(animal, 'N-1')
        self.assertEqual(self.correct(animal, 'N-2', 409, base_version=1)['error']['code'], 'VERSION_CONFLICT')

    def test_closed_stay_cannot_be_corrected(self):
        animal, _ = seed_animal(self.owner, self.ranch, 'A-1')
        EstanciaAnimal.objects.filter(animal=animal).update(status='CLOSED', exit_date='2026-10-05')
        self.assertEqual(self.correct(animal, 'N-1', 409)['error']['code'], 'STATE_CONFLICT')

    def test_edit_permission_is_required_and_foreign_ranches_do_not_exist(self):
        animal, _ = seed_animal(self.owner, self.ranch, 'A-1')
        self.correct(animal, 'N-1', 403, client=self.reader())
        _, _, outsider = self.stranger()
        self.correct(animal, 'N-1', 404, client=outsider)
        self.assertEqual(self.call('get', self.animal_url(animal), 200)['data']['folio'], 'A-1')


class IdentifiersApiTests(ApiCase):
    def test_identifiers_keep_leading_zeros_and_show_declared_status(self):
        animal, _ = seed_animal(self.owner, self.ranch, 'A-1')
        now = timezone.now()
        create_identifier(author=self.owner, animal=animal, ranch=self.ranch, tipo='SINIIGA', valor='000123',
                          emisor='SINIIGA', valid_from=now)
        create_identifier(author=self.owner, animal=animal, ranch=self.ranch, tipo='OFFICIAL', valor='A-77',
                          emisor='EMISOR UNO', valid_from=now)
        url = self.animal_url(animal, 'identifiers/')
        result = self.call('get', url, 200)
        self.assertEqual({item['valor'] for item in result['data']}, {'000123', 'A-77'})
        self.assertTrue(all(
            item['estado_verificacion'] == 'DECLARED' and item['verificado_en'] is None for item in result['data']
        ))
        only = self.call('get', url + '?tipo=SINIIGA', 200)
        self.assertEqual([item['valor'] for item in only['data']], ['000123'])
        self.assertEqual(self.call('get', url + '?status=RETIRED', 200)['data'], [])
        for query in ('?status=OTRO', '?etapa=ADULT', '?tipo='):
            self.call('get', url + query, 400)

    def test_foreign_users_and_foreign_animals_do_not_exist_for_the_caller(self):
        animal, _ = seed_animal(self.owner, self.ranch, 'A-1')
        owner, ranch, outsider = self.stranger()
        theirs, _ = seed_animal(owner, ranch, 'A-1')
        self.call('get', self.animal_url(animal, 'identifiers/'), 404, client=outsider)
        self.call('get', self.animal_url(theirs, 'identifiers/'), 404)
        self.call('get', self.animal_url(animal, 'identifiers/', ranch), 404)

    def test_reader_can_list_identifiers(self):
        animal, _ = seed_animal(self.owner, self.ranch, 'A-1')
        self.call('get', self.animal_url(animal, 'identifiers/'), 200, client=self.reader())
