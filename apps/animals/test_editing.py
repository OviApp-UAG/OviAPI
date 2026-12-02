from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PermissionCode as P
from apps.accounts.test_helpers import authenticate_client
from apps.associations.models import Afiliacion, Association
from apps.auditing.models import Auditoria
from apps.core.test_integrated_domains import seed_animal
from apps.ranches.models import Vinculo
from apps.reproduction.models import CriaParto, Parto

from .domain_models import AnimalCatalogValue, AnimalFact
from .models import Medicion
from .test_pesos_hitos import NACIMIENTO, sembrar_animal, sembrar_dueno
from .weaning_config_models import WeaningDetail


class AnimalEditingTests(TestCase):
    def setUp(self):
        self.owner, self.ranch = sembrar_dueno()
        self.animal, self.stay = sembrar_animal(self.owner, self.ranch, 'QA-EDICION')
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.url = f'/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/'
        AnimalCatalogValue.objects.get_or_create(kind='BREED', code='DORPER', version='1.0', defaults={'label': 'Dorper'})

    def test_animal_list_uses_normalized_folios_and_stable_entry_dates_at_cut(self):
        first, _ = seed_animal(self.owner, self.ranch, 'a-1', entry=date(2026, 11, 1))
        second, _ = seed_animal(self.owner, self.ranch, 'Z-1', entry=date(2026, 11, 1))
        last, last_stay = seed_animal(self.owner, self.ranch, 'N-1', entry=date(2026, 11, 14))
        folio = last_stay.folios.get()
        # La hora de semilla está en UTC y el corte cierra en la zona del rancho.
        folio.valid_from += timedelta(days=3)
        folio.save(update_fields=['valid_from'])
        url = self.url.split(f'{self.animal.pk}/')[0]
        filters = {'fecha_corte': '2026-11-15', 'folio': 'a-1'}
        response = self.client.get(url, filters)
        self.assertEqual(response.status_code, 200, response.content)
        self.assertEqual([row['id'] for row in response.json()['data']], [str(first.pk)])
        self.assertEqual(response.json()['meta']['fecha_corte'], '2026-11-15')

        def rows(**query):
            response = self.client.get(url, {'fecha_corte': '2026-11-15', **query})
            self.assertEqual(response.status_code, 200, response.content)
            return [row for row in response.json()['data'] if row['id'] != str(self.animal.pk)]

        self.assertEqual([row['id'] for row in rows()], [str(first.pk), str(second.pk), str(last.pk)])
        self.assertEqual([row['id'] for row in rows(ordering='-folio')], [str(second.pk), str(first.pk), str(last.pk)])
        ordered = rows(ordering='-fecha_ingreso')
        self.assertEqual([row['id'] for row in ordered], [str(last.pk), *sorted([str(first.pk), str(second.pk)])])
        self.assertEqual(ordered[0]['fecha_ingreso'], '2026-11-14')

    def patch(self, **fields):
        return self.client.patch(self.url, {'operation_id': str(uuid4()), 'base_version': 1, **fields}, format='json')

    def weight(self, *, birth=False):
        return Medicion.objects.create(animal=self.animal, stay=self.stay, type='WEIGHT', unit='kg',
                                      value=Decimal('12.50'), effective_date=NACIMIENTO + timedelta(days=10),
                                      responsible=self.owner, created_by=self.owner,
                                      created_by_rule='create_birth_atomic' if birth else '')

    def correction(self, row, **fields):
        payload = {'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Se cotejó con el registro original.', **fields}
        return self.client.post(f'{self.url}weights/{row.pk}/corrections/', payload, format='json')

    def test_edits_only_allowed_fields_and_returns_full_record(self):
        self.assertEqual(self.patch(folio='OTRO').status_code, 400)
        self.assertEqual(self.patch(raza_codigo='NO-VALIDA').status_code, 400)
        payload = {'operation_id': str(uuid4()), 'base_version': 1, 'raza_codigo': 'DORPER',
                   'observaciones': '  Nota de inventario  '}
        response = self.client.patch(self.url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data']
        self.assertEqual((data['version'], data['folio'], data['raza_codigo'], data['observaciones'], data['estado_registro']),
                         (2, 'QA-EDICION', 'DORPER', 'Nota de inventario', 'PROVISIONAL'))
        self.assertEqual(self.client.patch(self.url, payload, format='json').json()['data'], data)
        self.assertEqual(self.patch(observaciones='Versión vieja').status_code, 409)
        self.assertEqual(Auditoria.objects.filter(resource_id=self.animal.pk, action='UPDATE').count(), 1)
        cleared = self.patch(observaciones='', base_version=2)
        self.assertEqual(cleared.status_code, 200, cleared.content)
        self.assertEqual(self.client.get(self.url).json()['data']['observaciones'], '')

    def test_does_not_edit_birth_classification_while_affiliation_is_active(self):
        association = Association.objects.create(name='Asociación QA ficha')
        now = timezone.now()
        Afiliacion.objects.create(ranch=self.ranch, association=association, status='ACTIVE',
                                  requested_by=self.owner, terms_version='1.0', shared_sections=['BIRTHS', 'IDENTIFICATION'],
                                  requested_at=now - timedelta(days=3), active_from=now - timedelta(days=2))
        mother, _ = sembrar_animal(self.owner, self.ranch, 'QA-MADRE', nacimiento=None)
        birth = Parto.objects.create(mother=mother, ranch=self.ranch, effective_date=NACIMIENTO, responsible=self.owner)
        CriaParto.objects.create(birth=birth, animal=self.animal, client_ref=uuid4(), birth_condition='LIVE')
        response = self.patch(raza_codigo='DORPER', observaciones='Una nota también fue enviada')
        self.assertEqual(response.status_code, 409, response.content)
        self.animal.refresh_from_db()
        self.assertEqual((self.animal.breed_code, self.animal.observations, self.animal.version), ('PELIBUEY', '', 1))

        self.animal.breed_code = 'NO_IDENTIFICADA'
        self.animal.save(update_fields=['breed_code'])
        completed = self.client.post(f'{self.url}completions/', {
            'operation_id': str(uuid4()), 'base_version': 1, 'motivo': 'Se identificó la raza después del registro.',
            'values': [{'field': 'raza_codigo', 'value': 'DORPER'}],
        }, format='json')
        self.assertEqual(completed.status_code, 409, completed.content)
        self.animal.refresh_from_db()
        self.assertEqual((self.animal.breed_code, self.animal.version), ('NO_IDENTIFICADA', 1))

    def test_purchase_declares_catalog_gaps_and_completes_them_on_the_same_record(self):
        now = timezone.now()
        association = Association.objects.create(name='Asociación QA compra')
        Afiliacion.objects.create(ranch=self.ranch, association=association, status='ACTIVE',
                                  requested_by=self.owner, terms_version='1.0', shared_sections=['BIRTHS', 'IDENTIFICATION'],
                                  requested_at=now - timedelta(days=3), active_from=now - timedelta(days=2))
        AnimalCatalogValue.objects.get_or_create(kind='COLOR', code='BLANCO', version='1.0', defaults={'label': 'Blanco'})
        reason = 'No se obtuvo el dato durante la compra.'
        missing = [{'field': field, 'motivo': reason, 'responsable_id': str(self.owner.public_id)}
                   for field in ('raza_codigo', 'color_codigo', 'evidence_ids')]
        collection = f'/api/v1/ranches/{self.ranch.pk}/animals/'
        purchase = {'operation_id': str(uuid4()), 'folio': 'QA-COMPRA', 'sexo': 'FEMALE',
                    'raza_codigo': 'NO_IDENTIFICADA', 'color_codigo': 'NO_IDENTIFICADO', 'peso_actual_kg': 25,
                    'propietario_id': str(self.owner.public_id), 'motivo_ingreso': 'PURCHASE',
                    'fecha_nacimiento': '2025-09-01', 'fecha_ingreso': '2026-01-01', 'fecha_peso': '2026-01-01'}
        self.assertEqual(self.client.post(collection, purchase, format='json').status_code, 400)
        response = self.client.post(collection, {**purchase, 'faltantes': missing}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        data = response.json()['data']
        self.assertEqual(data['estado_registro'], 'PROVISIONAL')
        self.assertEqual({item['field'] for item in data['faltantes']}, {'raza_codigo', 'color_codigo', 'evidence_ids'})
        self.assertTrue(all(item['responsable_id'] == str(self.owner.public_id) and item['recorded_at']
                            for item in data['faltantes']))
        detail = f"{collection}{data['id']}/"
        edit = self.client.patch(detail, {'operation_id': str(uuid4()), 'base_version': 1, 'raza_codigo': 'DORPER'},
                                 format='json')
        self.assertEqual(edit.status_code, 400, edit.content)
        completion = {'operation_id': str(uuid4()), 'base_version': 1,
                      'motivo': 'Se verificó la raza y el color después de la compra.'}
        values = [{'field': 'raza_codigo', 'value': 'DORPER'}, {'field': 'color_codigo', 'value': 'BLANCO'}]
        self.assertEqual(self.client.post(f'{detail}completions/', {**completion, 'values': values + values[:1]},
                                          format='json').status_code, 400)
        result = self.client.post(f'{detail}completions/', {**completion, 'values': values}, format='json')
        self.assertEqual(result.status_code, 200, result.content)
        changed = result.json()['data']
        self.assertEqual((changed['id'], changed['version'], changed['estado_registro']), (data['id'], 2, 'EVIDENCE_PENDING'))
        self.assertEqual([item['field'] for item in changed['faltantes']], ['evidence_ids'])
        stay = Medicion.objects.get(animal_id=data['id']).stay
        self.assertEqual((stay.animal.breed_code, stay.animal.color_code), ('DORPER', 'BLANCO'))
        self.assertEqual(stay.animal.faltantes.filter(status='RESOLVED').count(), 2)

    def test_edit_receipt_obeys_current_section_permissions(self):
        payload = {'operation_id': str(uuid4()), 'base_version': 1, 'observaciones': 'Nota de inventario'}
        response = self.client.patch(self.url, payload, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        self.assertIn('sanidad', response.json()['data'])
        link = Vinculo.objects.get(user=self.owner, ranch=self.ranch)
        link.permissions = [permission for permission in link.permissions if permission != P.HEALTH_READ]
        link.save(update_fields=['permissions'])
        replay = self.client.patch(self.url, payload, format='json')
        self.assertEqual(replay.status_code, 200, replay.content)
        self.assertNotIn('sanidad', replay.json()['data'])

    def test_weight_correction_versions_event_and_preserves_audit(self):
        row = self.weight()
        day = NACIMIENTO + timedelta(days=11)
        response = self.correction(row, peso_kg=13.5, fecha_efectiva=day.isoformat())
        self.assertEqual(response.status_code, 200, response.content)
        data = response.json()['data']
        self.assertEqual((data['id'], data['peso_kg'], data['fecha_efectiva'], data['version']),
                         (str(row.pk), 13.5, day.isoformat(), 2))
        audit = Auditoria.objects.get(resource_id=row.pk, action='CORRECT')
        self.assertEqual((audit.before_version, audit.after_version, audit.reason), (1, 2, 'Se cotejó con el registro original.'))
        self.assertIn({'field': 'peso_kg', 'before': '12.50', 'after': '13.50'}, audit.changes)
        self.assertEqual(self.correction(row, peso_kg=14.5).status_code, 409)
        self.assertEqual(self.correction(row, fecha_efectiva=(NACIMIENTO - timedelta(days=1)).isoformat(),
                                         base_version=2).status_code, 400)
        self.assertEqual(self.correction(row, peso_kg=14.5, motivo='Breve', base_version=2).status_code, 400)

    def test_weight_correction_checks_scope_permission_and_birth_provenance(self):
        row = self.weight(birth=True)
        self.assertEqual(self.correction(row, peso_kg=13.5).status_code, 409)
        other_owner, other_ranch = sembrar_dueno()
        other, other_stay = sembrar_animal(other_owner, other_ranch, 'QA-EN-OTRO-RANCHO')
        other_weight = Medicion.objects.create(animal=other, stay=other_stay, type='WEIGHT', unit='kg',
                                               effective_date=NACIMIENTO, value=Decimal('12.50'), responsible=other_owner)
        self.assertEqual(self.correction(other_weight, peso_kg=13.5).status_code, 404)
        Vinculo.objects.create(user=other_owner, ranch=self.ranch, scope_type='RANCH', profile='WORKER',
                              profile_version='1.1', permissions=[P.ANIMAL_READ, P.MEASUREMENT_CAPTURE],
                              valid_from=timezone.now() - timedelta(days=1))
        authenticate_client(self.client, other_owner)
        self.assertEqual(self.correction(self.weight(), peso_kg=13.5).status_code, 403)
        self.assertEqual(self.patch(observaciones='Nota sin permiso').status_code, 403)

    def test_weaning_measurement_can_change_weight_but_keeps_weaning_date(self):
        row = self.weight()
        fact = AnimalFact.objects.create(animal=self.animal, stay=self.stay, kind='WEANING',
                                         effective_date=row.effective_date, responsible=self.owner)
        WeaningDetail.objects.create(fact=fact, measurement=row, corral_declared=False)
        day = row.effective_date + timedelta(days=1)
        self.assertEqual(self.correction(row, fecha_efectiva=day.isoformat()).status_code, 400)
        response = self.correction(row, peso_kg=13.5)
        self.assertEqual(response.status_code, 200, response.content)
