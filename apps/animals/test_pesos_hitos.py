"""Pruebas de API-037: registrar pesos y seleccionar hitos por fecha real (RF-08, RF-15; SRS §5.1 y §5.3).

Datos sintéticos de ensayo; no representan animales ni cuentas reales.
"""
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from itertools import count
from types import SimpleNamespace
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import connection
from django.test import SimpleTestCase, TestCase
from django.test.utils import CaptureQueriesContext
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.animals.capture_models import WeightCapture, WeightMilestone
from apps.animals.domain_models import AnimalCatalogValue, AnimalFact
from apps.animals.models import Animal, EstanciaAnimal, FolioEstancia, Medicion
from apps.animals.weight_milestones import (
    CAUSA_SIN_NACIMIENTO_EXACTO, NO_CALCULABLE, SELECCIONADO, SIN_MEDICION, age_at, select_milestone,
)
from apps.auditing.models import Auditoria
from apps.core.models import Operacion
from apps.reproduction.correction_models import AnimalConsolidationRequest, AnimalIdentityAlias
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import OWNER_PERMISSIONS

NACIMIENTO = date(2026, 1, 1)
_seq = count(1)


def medicion(dia, *, creada=0, pk=None, valor='10.00'):
    """Medición en memoria a `dia` días del nacimiento; `creada` ordena la captura."""
    return SimpleNamespace(pk=pk or uuid4(), effective_date=NACIMIENTO + timedelta(days=dia),
                           created_at=datetime(2026, 12, 1, tzinfo=dt_timezone.utc) + timedelta(minutes=creada),
                           value=Decimal(valor))


class SeleccionDeHitosTests(SimpleTestCase):
    """Ventanas y desempates literales de §5.3; solo se elige una medición real."""

    def test_sesenta_dias_admite_mas_menos_siete_y_excluye_lo_demas(self):
        for dia in (53, 67):
            seleccion, elegida = select_milestone([medicion(dia)], 'DIA_60', NACIMIENTO)
            self.assertEqual(seleccion['estado'], SELECCIONADO)
            self.assertEqual(seleccion['distancia_dias'], 7)
        for dia in (52, 68):
            seleccion, elegida = select_milestone([medicion(dia)], 'DIA_60', NACIMIENTO)
            self.assertEqual(seleccion['estado'], SIN_MEDICION)
            self.assertIsNone(elegida)
            self.assertIsNone(seleccion['peso_kg'])

    def test_ciento_veinte_y_ciento_cincuenta_admiten_mas_menos_quince(self):
        for codigo, objetivo in (('DIA_120', 120), ('DIA_150', 150)):
            self.assertEqual(select_milestone([medicion(objetivo - 15)], codigo, NACIMIENTO)[0]['estado'], SELECCIONADO)
            self.assertEqual(select_milestone([medicion(objetivo + 15)], codigo, NACIMIENTO)[0]['estado'], SELECCIONADO)
            self.assertEqual(select_milestone([medicion(objetivo - 16)], codigo, NACIMIENTO)[0]['estado'], SIN_MEDICION)
            self.assertEqual(select_milestone([medicion(objetivo + 16)], codigo, NACIMIENTO)[0]['estado'], SIN_MEDICION)

    def test_gana_la_menor_distancia(self):
        cerca, lejos = medicion(61), medicion(58)
        seleccion, elegida = select_milestone([lejos, cerca], 'DIA_60', NACIMIENTO)
        self.assertIs(elegida, cerca)
        self.assertEqual(seleccion['distancia_dias'], 1)
        self.assertEqual(seleccion['fecha_objetivo'], date(2026, 3, 2))
        self.assertEqual(seleccion['fecha_efectiva'], date(2026, 3, 3))

    def test_empate_de_distancia_elige_la_mas_temprana(self):
        antes, despues = medicion(55), medicion(65)
        _, elegida = select_milestone([despues, antes], 'DIA_60', NACIMIENTO)
        self.assertIs(elegida, antes)

    def test_misma_fecha_elige_la_primera_registrada(self):
        primera, segunda = medicion(60, creada=1), medicion(60, creada=2)
        _, elegida = select_milestone([segunda, primera], 'DIA_60', NACIMIENTO)
        self.assertIs(elegida, primera)

    def test_captura_tardia_compite_por_su_fecha_real(self):
        """Se decide por la fecha efectiva, no por cuándo llegó la captura."""
        a_tiempo = medicion(64, creada=0)
        tardia = medicion(60, creada=60 * 24 * 30)
        _, elegida = select_milestone([a_tiempo, tardia], 'DIA_60', NACIMIENTO)
        self.assertIs(elegida, tardia)

    def test_sin_nacimiento_exacto_no_se_calcula(self):
        seleccion, elegida = select_milestone([medicion(60)], 'DIA_60', None)
        self.assertEqual(seleccion['estado'], NO_CALCULABLE)
        self.assertEqual(seleccion['causa'], CAUSA_SIN_NACIMIENTO_EXACTO)
        self.assertIsNone(seleccion['fecha_objetivo'])
        self.assertIsNone(elegida)

    def test_una_medicion_puede_representar_dos_hitos_sin_alterarse(self):
        unica = medicion(135, valor='31.25')
        a, elegida_a = select_milestone([unica], 'DIA_120', NACIMIENTO)
        b, elegida_b = select_milestone([unica], 'DIA_150', NACIMIENTO)
        self.assertIs(elegida_a, unica)
        self.assertIs(elegida_b, unica)
        self.assertEqual(a['peso_kg'], Decimal('31.25'))
        self.assertEqual(b['peso_kg'], Decimal('31.25'))

    def test_edad_real_y_estimada(self):
        exacto = SimpleNamespace(birth_date=NACIMIENTO, estimation_date=None, estimated_age_years=None, estimated_age_months=None)
        self.assertEqual(age_at(exacto, date(2026, 3, 2)), {'dias': 60, 'meses': 2, 'precision': 'EXACT', 'fecha_estimacion': None})
        estimado = SimpleNamespace(birth_date=None, estimation_date=date(2026, 6, 1), estimated_age_years=1, estimated_age_months=2)
        self.assertEqual(age_at(estimado, date(2026, 9, 1))['meses'], 17)
        # Antes de la fecha de estimación no se extrapola hacia atrás.
        self.assertEqual(age_at(estimado, date(2026, 4, 1)), {'dias': None, 'meses': None, 'precision': 'ESTIMATED',
                                                              'fecha_estimacion': date(2026, 6, 1)})
        self.assertIsNone(age_at(estimado, date(2026, 9, 1))['dias'])
        self.assertEqual(age_at(estimado, date(2026, 9, 1))['precision'], 'ESTIMATED')
        desconocido = SimpleNamespace(birth_date=None, estimation_date=None, estimated_age_years=None, estimated_age_months=None)
        self.assertEqual(age_at(desconocido, date(2026, 9, 1))['precision'], 'UNKNOWN')


def sembrar_dueno():
    user = get_user_model().objects.create_user(nombre='Dueño QA pesos', phone=f'+1202556{next(_seq):04d}', phone_verified=True)
    ranch = Ranch.objects.create(name='Rancho QA pesos', country='MX', state='Jalisco', municipality='QA', locality='QA',
        descriptive_location='Predio sintético de pruebas', official_owner=user, timezone='America/Mexico_City')
    Vinculo.objects.create(user=user, ranch=ranch, scope_type='RANCH', profile='OWNER', status='ACTIVE',
        permissions=OWNER_PERMISSIONS, valid_from=timezone.now() - timedelta(days=365))
    return user, ranch


def sembrar_animal(owner, ranch, folio, *, nacimiento=NACIMIENTO, ingreso=NACIMIENTO, estimada=None):
    extra = {}
    if estimada:
        extra = {'estimated_age_years': estimada[0], 'estimated_age_months': estimada[1], 'estimation_date': estimada[2]}
    animal = Animal.objects.create(sex='FEMALE', breed_code='PELIBUEY', color_code='BLANCO', registered_at=timezone.now(),
        birth_date=nacimiento, registry_status='PROVISIONAL', **extra)
    stay = EstanciaAnimal.objects.create(animal=animal, ranch=ranch, custodian=owner, entry_date=ingreso,
        entry_reason='BIRTH' if nacimiento else 'PURCHASE')
    FolioEstancia.objects.create(estancia=stay, ranch=ranch, folio=folio, folio_normalizado=folio,
        valid_from=datetime.combine(ingreso, datetime.min.time(), dt_timezone.utc))
    return animal, stay


class PesosEHitosApiTests(TestCase):
    def setUp(self):
        self.owner, self.ranch = sembrar_dueno()
        AnimalCatalogValue.objects.create(kind='BREED', code='PELIBUEY', version='1.0', label='Raza sintética QA')
        AnimalCatalogValue.objects.create(kind='COLOR', code='BLANCO', version='1.0', label='Color sintético QA')
        self.animal, self.stay = sembrar_animal(self.owner, self.ranch, 'QA-PESO-1')
        self.client = APIClient()
        authenticate_client(self.client, self.owner)
        self.url = f'/api/v1/ranches/{self.ranch.pk}/animals/{self.animal.pk}/weights/'

    def pesar(self, dia, peso='12.50', expected=201, **extra):
        data = {'operation_id': str(uuid4()), 'fecha_efectiva': (NACIMIENTO + timedelta(days=dia)).isoformat(),
                'responsable_id': str(self.owner.public_id), 'peso_kg': float(peso), **extra}
        response = self.client.post(self.url, data, format='json')
        self.assertEqual(response.status_code, expected, response.content)
        return response

    def listar(self, query='', expected=200, client=None, url=None):
        response = (client or self.client).get((url or self.url) + query)
        self.assertEqual(response.status_code, expected, response.content)
        return response.json()

    # Registro (POST existente): se comprueba el contrato, no se modifica.

    def test_peso_positivo_con_dos_decimales_fecha_y_responsable(self):
        data = self.pesar(60, '12.25').json()['data']
        self.assertEqual(data['peso_kg'], 12.25)
        row = Medicion.objects.get(pk=data['id'])
        self.assertEqual((row.value, row.unit, row.effective_date, row.responsible_id),
                         (Decimal('12.25'), 'kg', NACIMIENTO + timedelta(days=60), self.owner.pk))

    def test_cero_negativo_texto_y_tres_decimales_no_crean_medicion(self):
        for peso in (0, '0.00', '-1.00', '12.345', '10000.00'):
            self.pesar(60, peso, expected=400)
        for peso in ('12.50', None, True):
            response = self.client.post(self.url, {'operation_id': str(uuid4()), 'fecha_efectiva': '2026-03-02',
                'responsable_id': str(self.owner.public_id), 'peso_kg': peso}, format='json')
            self.assertEqual(response.status_code, 400, peso)
        self.assertFalse(Medicion.objects.filter(animal=self.animal).exists())

    def test_sin_peso_no_se_captura_cero(self):
        response = self.client.post(self.url, {'operation_id': str(uuid4()), 'fecha_efectiva': '2026-03-02',
            'responsable_id': str(self.owner.public_id)}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(Medicion.objects.filter(animal=self.animal).exists())

    def test_fecha_futura_o_anterior_a_la_estancia_no_crean_medicion(self):
        futura = (timezone.now() + timedelta(days=3)).date().isoformat()
        response = self.client.post(self.url, {'operation_id': str(uuid4()), 'fecha_efectiva': futura,
            'responsable_id': str(self.owner.public_id), 'peso_kg': 12.0}, format='json')
        self.assertEqual(response.status_code, 400, response.content)
        self.pesar(-1, expected=404)
        self.assertFalse(Medicion.objects.filter(animal=self.animal).exists())

    def test_peso_posterior_a_la_muerte_es_conflicto(self):
        AnimalFact.objects.create(animal=self.animal, stay=self.stay, kind='DEATH', effective_date=NACIMIENTO + timedelta(days=30),
                                  responsible=self.owner)
        self.pesar(60, expected=409)
        self.assertFalse(Medicion.objects.filter(animal=self.animal).exists())

    def test_repetir_la_operacion_devuelve_el_mismo_resultado_y_otro_contenido_es_conflicto(self):
        data = {'operation_id': str(uuid4()), 'fecha_efectiva': '2026-03-02', 'responsable_id': str(self.owner.public_id),
                'peso_kg': 12.5}
        first = self.client.post(self.url, data, format='json')
        second = self.client.post(self.url, data, format='json')
        self.assertEqual(first.status_code, 201)
        self.assertEqual(second.json()['data'], first.json()['data'])
        changed = self.client.post(self.url, {**data, 'peso_kg': 13.5}, format='json')
        self.assertEqual(changed.status_code, 409)
        self.assertEqual(changed.json()['error']['code'], 'IDEMPOTENCY_CONFLICT')
        self.assertEqual(Medicion.objects.filter(animal=self.animal).count(), 1)
        self.assertEqual(Medicion.objects.get(animal=self.animal).value, Decimal('12.50'))

    # Consulta (GET nuevo de API-037).

    def test_lista_con_fecha_y_edad_reales_sin_escribir(self):
        WeightMilestone.objects.create(code='DIA_60', label='60 días (catálogo sintético de prueba)')
        self.pesar(62, '18.40', hito='DIA_60')
        operaciones, auditorias, mediciones = Operacion.objects.count(), Auditoria.objects.count(), Medicion.objects.count()
        with CaptureQueriesContext(connection) as consultas:
            body = self.listar()
            self.listar('?hito=DIA_60')
        escrituras = [q['sql'] for q in consultas.captured_queries
                      if q['sql'].lstrip().upper().startswith(('INSERT', 'UPDATE', 'DELETE'))]
        self.assertEqual(escrituras, [])
        self.assertEqual((Operacion.objects.count(), Auditoria.objects.count(), Medicion.objects.count()),
                         (operaciones, auditorias, mediciones))
        [item] = body['data']
        self.assertEqual(item['tipo'], 'WEIGHT')
        self.assertEqual(item['peso_kg'], 18.4)
        self.assertEqual(item['unidad'], 'kg')
        self.assertEqual(item['fecha_efectiva'], '2026-03-04')
        self.assertEqual(item['hito'], 'DIA_60')
        self.assertEqual(item['responsable_id'], str(self.owner.public_id))
        self.assertEqual(item['actor_id'], str(self.owner.public_id))
        self.assertEqual(item['edad'], {'dias': 62, 'meses': 2, 'precision': 'EXACT', 'fecha_estimacion': None})
        self.assertIsNone(item['motivo'])
        self.assertIsNone(item['hora_efectiva'])
        hitos = {h['hito']: h for h in body['meta']['hitos']}
        self.assertEqual(set(hitos), {'DIA_60', 'DIA_120', 'DIA_150'})
        self.assertEqual(hitos['DIA_60']['estado'], 'SELECTED')
        self.assertEqual(hitos['DIA_60']['medicion_id'], item['id'])
        self.assertEqual(hitos['DIA_60']['distancia_dias'], 2)
        self.assertEqual(hitos['DIA_120']['estado'], 'NO_MEASUREMENT')
        self.assertIsNone(hitos['DIA_120']['peso_kg'])
        self.assertEqual(hitos['DIA_120']['fecha_desde'], '2026-04-16')
        self.assertEqual(hitos['DIA_120']['fecha_hasta'], '2026-05-16')

    def test_filtro_de_hito_devuelve_solo_la_medicion_real_elegible(self):
        self.pesar(55, '15.00')
        cercana = self.pesar(58, '16.00').json()['data']['id']
        self.pesar(75, '20.00')
        body = self.listar('?hito=DIA_60')
        [item] = body['data']
        self.assertEqual(item['id'], cercana)
        self.assertEqual(item['peso_kg'], 16.0)
        self.assertEqual(item['seleccion_hito'], {'hito': 'DIA_60', 'dias_objetivo': 60, 'ventana_dias': 7,
                                                  'fecha_objetivo': '2026-03-02', 'distancia_dias': 2})
        self.assertEqual([h['hito'] for h in body['meta']['hitos']], ['DIA_60'])
        vacio = self.listar('?hito=DIA_150')
        self.assertEqual(vacio['data'], [])
        self.assertEqual(vacio['meta']['hitos'][0]['estado'], 'NO_MEASUREMENT')

    def test_el_hito_capturado_no_sustituye_la_fecha_real(self):
        WeightMilestone.objects.create(code='DIA_60', label='60 días (catálogo sintético de prueba)')
        self.pesar(90, '25.00', hito='DIA_60')
        body = self.listar('?hito=DIA_60')
        self.assertEqual(body['data'], [])
        self.assertEqual(body['meta']['hitos'][0]['estado'], 'NO_MEASUREMENT')

    def test_filtro_por_hito_de_catalogo_y_por_fechas(self):
        WeightMilestone.objects.create(code='DESTETE', label='Destete (catálogo sintético de prueba)')
        marcada = self.pesar(80, '22.00', hito='DESTETE').json()['data']['id']
        self.pesar(81, '22.50')
        self.assertEqual([i['id'] for i in self.listar('?hito=DESTETE')['data']], [marcada])
        fechas = self.listar('?fecha_desde=2026-03-22&fecha_hasta=2026-03-22')['data']
        self.assertEqual([i['id'] for i in fechas], [marcada])

    def test_filtros_invalidos(self):
        self.listar('?hito=DIA_90', expected=400)
        self.listar('?hito=', expected=400)
        self.listar('?fecha_desde=2026-02-30', expected=400)
        self.listar('?fecha_desde=2026-05-01&fecha_hasta=2026-04-01', expected=400)
        self.listar('?hito=DIA_60&hito=DIA_120', expected=400)
        self.listar('?otro=1', expected=400)

    def test_edad_estimada_no_se_presenta_como_exacta(self):
        animal, _ = sembrar_animal(self.owner, self.ranch, 'QA-PESO-EST', nacimiento=None, ingreso=date(2026, 6, 1),
                                   estimada=(1, 0, date(2026, 6, 1)))
        url = f'/api/v1/ranches/{self.ranch.pk}/animals/{animal.pk}/weights/'
        response = self.client.post(url, {'operation_id': str(uuid4()), 'fecha_efectiva': '2026-08-01',
            'responsable_id': str(self.owner.public_id), 'peso_kg': 40.0}, format='json')
        self.assertEqual(response.status_code, 201, response.content)
        body = self.listar(url=url)
        self.assertEqual(body['data'][0]['edad'], {'dias': None, 'meses': 14, 'precision': 'ESTIMATED',
                                                   'fecha_estimacion': '2026-06-01'})
        for hito in body['meta']['hitos']:
            self.assertEqual((hito['estado'], hito['causa']), ('NOT_CALCULABLE', 'BIRTH_DATE_NOT_EXACT'))

    def test_animal_de_otro_rancho_responde_como_inexistente(self):
        otro_dueno, otro_rancho = sembrar_dueno()
        ajeno, _ = sembrar_animal(otro_dueno, otro_rancho, 'QA-AJENO')
        Medicion.objects.create(animal=ajeno, stay=ajeno.estancias.get(), type='WEIGHT', value=Decimal('9.00'), unit='kg',
                                effective_date=NACIMIENTO + timedelta(days=60), responsible=otro_dueno)
        en_mi_rancho = self.listar(url=f'/api/v1/ranches/{self.ranch.pk}/animals/{ajeno.pk}/weights/', expected=404)
        inexistente = self.listar(url=f'/api/v1/ranches/{self.ranch.pk}/animals/{uuid4()}/weights/', expected=404)
        self.assertEqual(en_mi_rancho['error'], inexistente['error'])
        self.listar(url=f'/api/v1/ranches/{otro_rancho.pk}/animals/{ajeno.pk}/weights/', expected=404)

    def test_pesos_de_una_estancia_en_otro_rancho_no_se_muestran(self):
        otro_dueno, otro_rancho = sembrar_dueno()
        previa = EstanciaAnimal.objects.create(animal=self.animal, ranch=otro_rancho, custodian=otro_dueno,
            entry_date=NACIMIENTO - timedelta(days=1), entry_reason='PURCHASE', status='CLOSED', exit_date=NACIMIENTO)
        Medicion.objects.create(animal=self.animal, stay=previa, type='WEIGHT', value=Decimal('3.10'), unit='kg',
                                effective_date=NACIMIENTO, responsible=otro_dueno)
        propia = self.pesar(60, '17.00').json()['data']['id']
        self.assertEqual([i['id'] for i in self.listar()['data']], [propia])

    def test_la_consulta_exige_la_concesion_de_lectura_de_mediciones(self):
        sin_lectura = get_user_model().objects.create_user(nombre='Trabajador QA pesos', phone=f'+1202557{next(_seq):04d}',
                                                           phone_verified=True)
        Vinculo.objects.create(user=sin_lectura, ranch=self.ranch, scope_type='RANCH', profile='WORKER', status='ACTIVE',
            permissions=['ranch.read', 'animal.read'], valid_from=timezone.now() - timedelta(days=1))
        client = APIClient()
        authenticate_client(client, sin_lectura)
        self.listar(client=client, expected=403)
        Vinculo.objects.filter(user=sin_lectura).update(permissions=['ranch.read', 'animal.read', 'measurement.read'])
        self.listar(client=client)
        self.assertEqual(client.post(self.url, {'operation_id': str(uuid4()), 'fecha_efectiva': '2026-03-02',
            'responsable_id': str(self.owner.public_id), 'peso_kg': 12.0}, format='json').status_code, 403)
        self.assertFalse(Medicion.objects.filter(animal=self.animal).exists())

    def test_post_conserva_su_validacion_de_parametros(self):
        response = self.client.post(self.url + '?hito=DIA_60', {'operation_id': str(uuid4()), 'fecha_efectiva': '2026-03-02',
            'responsable_id': str(self.owner.public_id), 'peso_kg': 12.0}, format='json')
        self.assertEqual(response.status_code, 400)
        self.assertFalse(WeightCapture.objects.exists())

    def test_paginacion_y_orden(self):
        ids = {dia: self.pesar(dia, '10.00').json()['data']['id'] for dia in (70, 50, 60)}
        por_fecha = self.listar('?ordering=fecha_efectiva')['data']
        self.assertEqual([i['id'] for i in por_fecha], [ids[50], ids[60], ids[70]])
        inverso = self.listar('?ordering=-fecha_efectiva')['data']
        self.assertEqual([i['id'] for i in inverso], [ids[70], ids[60], ids[50]])
        recientes = self.listar()['data']
        self.assertEqual([i['id'] for i in recientes], [ids[60], ids[50], ids[70]])
        pagina = self.listar('?ordering=fecha_efectiva&page=2&page_size=2')
        self.assertEqual([i['id'] for i in pagina['data']], [ids[70]])
        self.assertEqual(pagina['meta']['pagination']['total_items'], 3)
        self.assertEqual(len(pagina['meta']['hitos']), 3)
        self.listar('?ordering=peso_kg', expected=400)

    def test_estancia_anulada_no_aporta_pesos(self):
        propia = self.pesar(60, '17.00').json()['data']['id']
        anulada = EstanciaAnimal.objects.create(animal=self.animal, ranch=self.ranch, custodian=self.owner,
            entry_date=NACIMIENTO, entry_reason='BIRTH', status='ANNULLED')
        Medicion.objects.create(animal=self.animal, stay=anulada, type='WEIGHT', value=Decimal('99.00'), unit='kg',
                                effective_date=NACIMIENTO + timedelta(days=59), responsible=self.owner)
        body = self.listar()
        self.assertEqual([i['id'] for i in body['data']], [propia])
        self.assertEqual({h['hito']: h['medicion_id'] for h in body['meta']['hitos']}['DIA_60'], propia)

    def test_pesos_de_una_ficha_consolidada_cuentan_para_la_canonica(self):
        duplicada, estancia_duplicada = sembrar_animal(self.owner, self.ranch, 'QA-PESO-DUP')
        peso = Medicion.objects.create(animal=duplicada, stay=estancia_duplicada, type='WEIGHT', value=Decimal('16.75'),
                                       unit='kg', effective_date=NACIMIENTO + timedelta(days=61), responsible=self.owner)
        solicitud = AnimalConsolidationRequest.objects.create(ranch=self.ranch, canonical=self.animal, duplicate=duplicada,
            canonical_version=1, duplicate_version=1, reason='Consolidación sintética de prueba', status='APPROVED')
        AnimalIdentityAlias.objects.create(ranch=self.ranch, canonical=self.animal, duplicate=duplicada, resolution=solicitud)
        body = self.listar('?hito=DIA_60')
        self.assertEqual([i['id'] for i in body['data']], [str(peso.pk)])
        self.assertEqual(body['meta']['hitos'][0]['estado'], 'SELECTED')
