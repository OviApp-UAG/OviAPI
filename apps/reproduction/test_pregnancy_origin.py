"""RF-06, RF-15 y RF-20: episodio de origen y regularización histórica (API-022)."""
from datetime import timedelta
from uuid import uuid4

from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import Parentage
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.synchronization.models import AutorizacionOffline, Operacion
from .models import EventoReproductivo, Gestacion, Parto
from .reservation_models import BirthReview
from .test_duplicados import BaseDuplicados
from .test_parto_atomico import ficha


class PregnancyOriginTests(BaseDuplicados, TestCase):
    def setUp(self):
        self.preparar()
        self.url = f'{self.raiz}/animals/{self.madre.pk}/pregnancies/'

    def ram(self, folio):
        ram, _ = seed_animal(self.duena, self.rancho, folio)
        ram.sex = 'MALE'
        ram.save(update_fields=['sex'])
        return ram

    def episode(self, *sires, certainty='DOCUMENTED', **event_data):
        event = EventoReproductivo.objects.create(ranch=self.rancho, type='BREEDING', responsible=self.duena,
            effective_date=self.hoy - timedelta(days=1), data={'madre_ids': [str(self.madre.pk)],
            'semental_ids': [str(ram.pk) for ram in sires], 'certeza': certainty, **event_data})
        return Gestacion.objects.create(mother=self.madre, ranch=self.rancho, status='CONFIRMED', breeding_event=event)

    def suggestions(self):
        response = self.client.get(self.url, {'status': 'CONFIRMED'})
        self.assertEqual(response.status_code, 200, response.content)
        return {row['id']: row['padre_sugerido'] for row in response.json()['data']}

    def test_origen_se_conserva_aunque_exista_otro_empadre(self):
        old = self.ram('QA-A')
        original = self.episode(old)
        later = self.episode(self.ram('QA-B'))
        suggestion = self.suggestions()[str(original.pk)]
        self.assertEqual(suggestion, {'tipo': 'PRESUMED', 'animal_id': str(old.pk), 'certeza': 'DOCUMENTED'})
        body = self.cuerpo([ficha('QA-CRIA-1', padre=suggestion)], gestacion_id=str(original.pk))
        response = self.enviar(body)
        self.assertEqual(response.status_code, 201, response.content)
        link = Parentage.objects.get(role='FATHER')
        self.assertEqual((link.parent, link.source_pregnancy, link.certainty), (old, original, 'DOCUMENTED'))
        self.assertEqual(self.enviar(body).json()['data'], response.json()['data'])
        self.assertEqual(set(self.suggestions()), {str(later.pk)})
        ended = self.client.get(self.url, {'status': 'ENDED_BY_BIRTH'}).json()['data']
        self.assertEqual([(row['id'], row['status']) for row in ended], [(str(original.pk), 'ENDED_BY_BIRTH')])

    def test_sugerencias_ambiguas_fuera_de_ambito_o_sin_prueba(self):
        first, second = self.ram('QA-A'), self.ram('QA-B')
        multiple = self.episode(first, second)
        other_owner, other_ranch = seed_owner()
        foreign, _ = seed_animal(other_owner, other_ranch, 'AJENO')
        foreign.sex = 'MALE'
        foreign.save(update_fields=['sex'])
        inaccessible = self.episode(foreign)
        unrelated = self.episode(first, madre_ids=[str(foreign.pk)])
        genetic = self.episode(first, certainty='GENETICALLY_VERIFIED')
        suggestions = self.suggestions()
        for row in (multiple, inaccessible, unrelated):
            self.assertIsNone(suggestions[str(row.pk)])
        self.assertEqual(suggestions[str(genetic.pk)]['certeza'], 'DECLARED')
        foreign_client = APIClient()
        authenticate_client(foreign_client, other_owner)
        self.assertEqual(foreign_client.get(self.url).status_code, 404)
        self.assertEqual(self.client.get(self.url, {'status': 'OTHER'}).status_code, 400)
        self.assertEqual(self.client.get(self.url, {'ordering': 'data'}).status_code, 400)

    def test_padre_declarado_distinto_no_hereda_la_procedencia_de_la_sugerencia(self):
        episode = self.episode(self.ram('QA-A'))
        declared = self.ram('QA-B')
        body = self.cuerpo([ficha('QA-CRIA', padre={'tipo': 'INTERNAL', 'animal_id': str(declared.pk),
                                                    'certeza': 'DECLARED'})], gestacion_id=str(episode.pk))
        response = self.enviar(body)
        self.assertEqual(response.status_code, 201, response.content)
        link = Parentage.objects.get(role='FATHER')
        self.assertEqual(link.parent_id, declared.pk)
        self.assertIsNone(link.source_pregnancy_id)
        self.assertEqual(Parto.objects.get().pregnancy_id, episode.pk)

    def test_regularizacion_sin_gestacion_ni_padre_conserva_los_dos_motivos(self):
        body = self.cuerpo([ficha('QA-CRIA')], motivo_historico='Digitalización del cuaderno anterior')
        response = self.enviar(body)
        self.assertEqual(response.status_code, 201, response.content)
        birth = Parto.objects.get()
        self.assertEqual(birth.registration_kind, 'HISTORICAL')
        self.assertIsNotNone(birth.captured_at)
        self.assertEqual(birth.historical_reason, body['motivo_historico'])
        self.assertEqual(birth.no_pregnancy_reason, body['motivo_sin_gestacion'])
        self.assertIsNone(Parentage.objects.get(role='FATHER').parent_id)
        self.assertEqual(response.json()['data']['fecha_efectiva'], body['fecha_efectiva'])

    def test_afiliado_revisa_historico_aun_con_gestacion_y_conserva_captura(self):
        self.afiliar()
        _, admin = self.administradora()
        episode = self.episode(self.ram('QA-A'))
        body = self.cuerpo([ficha('QA-CRIA')], gestacion_id=str(episode.pk),
                           motivo_historico='Captura histórica del expediente')
        response = self.enviar(body)
        self.assertEqual(response.status_code, 202, response.content)
        review = BirthReview.objects.get()
        self.assertFalse(Parto.objects.exists())
        original = review.captured_at
        self.assertIsNotNone(original)
        result = admin.post(f'{self.raiz}/birth-reviews/{review.pk}/resolve/', {
            'operation_id': str(uuid4()), 'base_version': review.version, 'motivo': 'Revisión del expediente',
            'decision': 'APPROVE'}, format='json')
        self.assertEqual(result.status_code, 200, result.content)
        birth = Parto.objects.get()
        self.assertEqual(birth.captured_at, original)
        self.assertLessEqual(birth.captured_at, birth.created_at)
        self.assertEqual(birth.registration_kind, 'HISTORICAL')
        self.assertEqual(self.enviar(body).json()['data']['motivo_historico'], body['motivo_historico'])

    def test_referencias_invalidas_no_entran_a_revision_institucional(self):
        self.afiliar()
        ram = self.ram('QA-A')
        episode = self.episode(ram)
        other_owner, other_ranch = seed_owner()
        other_mother, _ = seed_animal(other_owner, other_ranch)
        foreign = Gestacion.objects.create(mother=other_mother, ranch=other_ranch, status='CONFIRMED')
        episode.breeding_event.effective_date = self.hoy + timedelta(days=1)
        episode.breeding_event.save(update_fields=['effective_date'])
        for invalid in (foreign, episode):
            body = self.cuerpo([ficha('QA-CRIA')], gestacion_id=str(invalid.pk),
                               motivo_historico='Captura histórica del expediente')
            response = self.enviar(body)
            self.assertEqual(response.status_code, 400, response.content)
        self.assertFalse(BirthReview.objects.exists())

    def test_revision_legacy_offline_sin_instante_contrastado_no_inventa_la_captura(self):
        self.afiliar()
        _, admin = self.administradora()
        response = self.enviar(self.cuerpo([ficha('QA-CRIA')]))
        self.assertEqual(response.status_code, 202, response.content)
        review = BirthReview.objects.get()
        BirthReview.objects.filter(pk=review.pk).update(captured_at=None)
        session = self.duena.device_sessions.get()
        now = timezone.now()
        auth = AutorizacionOffline.objects.create(user=self.duena, session=session, device_id=session.device_id,
            server_reference_at=now, issued_at=now, expires_at=now + timedelta(days=1))
        Operacion.objects.filter(resource_id=review.pk).update(offline_authorization=auth)
        response = admin.post(f'{self.raiz}/birth-reviews/{review.pk}/resolve/', {
            'operation_id': str(uuid4()), 'base_version': review.version, 'motivo': 'Revisión del expediente',
            'decision': 'APPROVE'}, format='json')
        self.assertEqual(response.status_code, 200, response.content)
        birth = Parto.objects.get()
        self.assertIsNone(birth.captured_at)
        self.assertEqual(birth.registration_kind, 'HISTORICAL')
