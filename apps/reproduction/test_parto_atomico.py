"""API-021: parto y crías atómicos e idempotentes por la ruta del producto (RF-06, RNF-07, A-05, A-06).

Las pruebas usan la vista real `POST /api/v1/ranches/{id}/births/`, sesiones reales y
PostgreSQL; solo la última de `PartoAtomicoTests` llama directamente al servicio. Los datos son
sintéticos.

Los rechazos de negocio interpretables conservan operación y auditoría sin guardar medio
parto. Los rechazos del serializer, autorización y fallos inesperados no consumen identidad.
"""
from concurrent.futures import ThreadPoolExecutor
from datetime import date, timedelta
from threading import Barrier
from unittest.mock import patch
from uuid import UUID, uuid4

from django.contrib.auth import get_user_model
from django.db import connections
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.test import APIClient

from apps.accounts.access_policy import PROFILE_CATALOG
from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalCatalogValue, Parentage, ParentageChangeRequest
from apps.animals.models import Animal, EstanciaAnimal, Faltante, FolioEstancia, Medicion
from apps.auditing.models import Auditoria
from apps.core.test_integrated_domains import seed_animal, seed_owner
from apps.ranches.models import Vinculo
from apps.reproduction.models import CriaParto, Gestacion, Parto
from apps.reproduction.reservation_models import BirthReservation, BirthReview
from apps.storage.models import EvidenceFile
from apps.synchronization.models import Operacion

PADRE_DESCONOCIDO = {'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Sin información paterna disponible'}
INSTANTE_UTC = r'^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(\.\d+)?Z$'
# Lo que un parto puede escribir. `Animal` se compara contra las fichas que ya existían.
TABLAS = (Parto, CriaParto, Animal, EstanciaAnimal, FolioEstancia, Medicion, Faltante, Parentage,
          Operacion, Auditoria, BirthReview)


def ficha(folio, **cambios):
    return {'client_ref': str(uuid4()), 'folio': folio, 'sexo': 'FEMALE', 'raza_codigo': 'PELIBUEY',
            'color_codigo': 'BLANCO', 'condicion_nacimiento': 'LIVE', 'peso_nacimiento_kg': 3.5,
            'padre': dict(PADRE_DESCONOCIDO), **cambios}


def mortinato(folio, **cambios):
    datos = ficha(folio, condicion_nacimiento='STILLBORN', **cambios)
    del datos['peso_nacimiento_kg']
    return datos


def sembrar_catalogos():
    AnimalCatalogValue.objects.create(kind='BREED', code='PELIBUEY', version='1.0', label='Raza sintética QA')
    AnimalCatalogValue.objects.create(kind='COLOR', code='BLANCO', version='1.0', label='Color sintético QA')


def conteos():
    return {tabla.__name__: tabla.objects.count() for tabla in TABLAS}


def assert_business_rollback(test, before, response, *, durable):
    after = conteos()
    for table, count in before.items():
        increment = 1 if durable and table in ('Operacion', 'Auditoria') else 0
        test.assertEqual(after[table], count + increment, table)
    if durable:
        test.assertIn('receipt', response.json()['meta'])
    else:
        test.assertNotIn('receipt', response.json()['meta'])


class BaseParto:
    def preparar(self):
        self.duena, self.rancho = seed_owner()
        sembrar_catalogos()
        self.madre, self.estancia = seed_animal(self.duena, self.rancho, 'QA-MADRE-001')
        self.client = APIClient()
        self.sesion = authenticate_client(self.client, self.duena)
        self.raiz = f'/api/v1/ranches/{self.rancho.pk}'

    def cuerpo(self, crias, **cambios):
        return {'operation_id': str(uuid4()), 'madre_id': str(self.madre.pk), 'fecha_efectiva': '2026-11-10',
                'hora_efectiva': '18:00:00Z', 'responsable_id': str(self.duena.public_id),
                'motivo_sin_gestacion': 'Gestación previa no documentada en el ensayo', 'crias': crias, **cambios}

    def enviar(self, cuerpo, cliente=None, raiz=None):
        return (cliente or self.client).post(f'{raiz or self.raiz}/births/', cuerpo, format='json')

    def confirmar(self, cuerpo):
        respuesta = self.enviar(cuerpo)
        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        return respuesta.json()

    def trabajador(self, permisos=None):
        cuenta = get_user_model().objects.create_user(nombre='Trabajadora QA', phone='+12025550190', phone_verified=True)
        vinculo = Vinculo.objects.create(
            user=cuenta, ranch=self.rancho, scope_type='RANCH', profile='WORKER', status='ACTIVE',
            permissions=permisos if permisos is not None else [
                p.value for p in PROFILE_CATALOG['1.0']['WORKER'].max_permissions],
            valid_from=timezone.now() - timedelta(days=30))
        cliente = APIClient()
        authenticate_client(cliente, cuenta)
        return cuenta, vinculo, cliente


class PartoAtomicoTests(BaseParto, TestCase):
    def setUp(self):
        self.preparar()

    # --- resultado y acuse

    def test_parto_de_dos_crias_devuelve_el_parto_con_sus_conteos_y_su_acuse(self):
        cuerpo = self.cuerpo([ficha('QA-CRIA-001'), ficha('QA-CRIA-002', sexo='MALE', peso_nacimiento_kg=3.8)])
        antes = conteos()
        respuesta = self.enviar(cuerpo)
        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        contenido = respuesta.json()
        parto, acuse = contenido['data'], contenido['meta']['receipt']

        guardado = Parto.objects.get()
        self.assertEqual(parto['id'], str(guardado.pk))
        self.assertEqual((parto['version'], parto['tipo'], parto['status']), (1, 'BIRTH', 'CONFIRMED'))
        self.assertEqual((parto['fecha_efectiva'], parto['hora_efectiva']), ('2026-11-10', '18:00:00Z'))
        self.assertEqual(parto['madre_id'], str(self.madre.pk))
        self.assertIsNone(parto['gestacion_id'])
        self.assertEqual(parto['responsable_id'], str(self.duena.public_id))
        self.assertEqual(parto['actor_id'], str(self.duena.public_id))
        self.assertRegex(parto['created_at'], INSTANTE_UTC)
        self.assertEqual((parto['nacidos_vivos'], parto['mortinatos']), (2, 0))
        # Las fichas salen en el orden en que se capturaron y con su identidad central.
        self.assertEqual([c['folio'] for c in parto['crias']], ['QA-CRIA-001', 'QA-CRIA-002'])
        self.assertEqual([c['sexo'] for c in parto['crias']], ['FEMALE', 'MALE'])
        self.assertEqual(
            parto['client_refs'],
            [{'client_ref': f['client_ref'], 'animal_id': c['id']} for f, c in zip(cuerpo['crias'], parto['crias'])])
        for cria in parto['crias']:
            self.assertEqual(cria['estado_inventario'], 'ACTIVE')
            self.assertRegex(cria['created_at'], INSTANTE_UTC)
            self.assertRegex(cria['updated_at'], INSTANTE_UTC)
            self.assertEqual(cria['fecha_nacimiento'], '2026-11-10')
            self.assertEqual(cria['fecha_ingreso'], '2026-11-10')
            self.assertEqual((cria['faltantes'], cria['evidence_ids']), ([], []))
            self.assertEqual(Parentage.objects.get(animal_id=cria['id'], role='MOTHER').parent_id, self.madre.pk)

        operacion = Operacion.objects.get()
        self.assertEqual(acuse, {
            'operation_id': cuerpo['operation_id'], 'status': 'EVIDENCE_PENDING',
            'received_at': acuse['received_at'], 'resource_id': parto['id'], 'resource_version': 1,
        })
        self.assertRegex(acuse['received_at'], INSTANTE_UTC)
        self.assertEqual(contenido['meta']['request_id'], respuesta['X-Request-ID'])
        # El resultado quedó guardado con la operación, en la misma transacción que el parto.
        self.assertEqual((operacion.kind, operacion.status, operacion.resource_id), ('BIRTH_CREATE', 'CONFIRMED', guardado.pk))
        self.assertEqual(operacion.response_data, parto)
        self.assertEqual(operacion.device_id, self.sesion.device_id)
        despues = conteos()
        self.assertEqual({tabla: despues[tabla] - antes[tabla] for tabla in antes}, {
            'Parto': 1, 'CriaParto': 2, 'Animal': 2, 'EstanciaAnimal': 2, 'FolioEstancia': 2, 'Medicion': 2,
            'Faltante': 0, 'Parentage': 4, 'Operacion': 1, 'Auditoria': 1, 'BirthReview': 0})
        evento = Auditoria.objects.get()
        self.assertEqual((evento.action, evento.resource_id, evento.operation_id), ('BIRTH_CREATED', guardado.pk, operacion.pk))

    def test_con_evidencia_confirmada_el_acuse_es_confirmado(self):
        archivo = EvidenceFile.objects.create(
            ranch=self.rancho, uploader=self.duena, purpose='BIRTH', status='AVAILABLE',
            content_type='image/jpeg', size_bytes=1024, input_size_bytes=1024, input_sha256='a' * 64, stored_sha256='a' * 64, confirmed_at=timezone.now(), object_version='qa-v1', object_key='ensayo/parto-sintetico.jpg')
        cuerpo = self.cuerpo([ficha('QA-CRIA-001'), ficha('QA-CRIA-002')], evidence_ids=[str(archivo.pk)])
        primero = self.confirmar(cuerpo)
        self.assertEqual(primero['meta']['receipt']['status'], 'CONFIRMED')
        # Una sola foto del parto sirve para su conjunto de crías (REGLAS 3.1).
        self.assertEqual([c['evidence_ids'] for c in primero['data']['crias']], [[str(archivo.pk)]] * 2)
        self.assertEqual(self.confirmar(cuerpo)['meta']['receipt'], primero['meta']['receipt'])

    def test_el_acuse_sigue_pendiente_hasta_que_todas_las_crias_tienen_evidencia_de_parto(self):
        def archivo(proposito):
            return EvidenceFile.objects.create(
                ranch=self.rancho, uploader=self.duena, purpose=proposito, status='AVAILABLE',
                content_type='image/jpeg', size_bytes=1024, input_size_bytes=1024, input_sha256='c' * 64, stored_sha256='c' * 64, confirmed_at=timezone.now(), object_version='qa-v1', object_key=f'ensayo/{proposito}.jpg')
        cuerpo = self.cuerpo([ficha('QA-CRIA-001'), ficha('QA-CRIA-002')])
        primero = self.confirmar(cuerpo)
        self.assertEqual(primero['meta']['receipt']['status'], 'EVIDENCE_PENDING')
        primera, segunda = (Animal.objects.get(pk=c['id']) for c in primero['data']['crias'])
        primera.evidence.add(archivo('FILIATION'))  # Un archivo de otro propósito no es la foto del parto.
        self.assertEqual(self.confirmar(cuerpo)['meta']['receipt']['status'], 'EVIDENCE_PENDING')
        foto = archivo('BIRTH')
        primera.evidence.add(foto)  # Falta la otra cría.
        self.assertEqual(self.confirmar(cuerpo)['meta']['receipt']['status'], 'EVIDENCE_PENDING')
        segunda.evidence.add(foto)
        completo = self.confirmar(cuerpo)
        # El acuse se actualiza (ADR-005); `data` sigue siendo el resultado del alta.
        self.assertEqual(completo['meta']['receipt'], {**primero['meta']['receipt'], 'status': 'CONFIRMED'})
        self.assertEqual(completo['data'], primero['data'])

    def test_parto_con_gestacion_y_sin_hora_conocida(self):
        gestacion = Gestacion.objects.create(mother=self.madre, ranch=self.rancho, status='CONFIRMED')
        cuerpo = self.cuerpo([ficha('QA-CRIA-001')], gestacion_id=str(gestacion.pk))
        del cuerpo['motivo_sin_gestacion'], cuerpo['hora_efectiva']
        primero = self.confirmar(cuerpo)
        self.assertEqual(primero['data']['gestacion_id'], str(gestacion.pk))
        # La hora desconocida queda ausente: no se fabrica una medianoche.
        self.assertIsNone(primero['data']['hora_efectiva'])
        self.assertIsNone(Parto.objects.get().effective_time)
        self.assertEqual(Parto.objects.get().pregnancy_id, gestacion.pk)
        self.assertEqual(self.confirmar(cuerpo)['data'], primero['data'])

    def test_faltantes_declarados_se_guardan_con_su_nombre_publico(self):
        # El cuerpo de DOC-002 §1.6.14.B: foto pendiente declarada en cada cría.
        def pendiente(campo, motivo):
            return {'field': campo, 'motivo': motivo, 'responsable_id': str(self.duena.public_id)}
        primera = ficha('QA-CRIA-001', faltantes=[pendiente('evidence_ids', 'La fotografía está pendiente de envío por conectividad.')])
        segunda = ficha('QA-CRIA-002', sexo='UNDETERMINED', faltantes=[
            pendiente('sexo', 'No se pudo identificar el sexo en campo'),
            pendiente('padre', 'Hubo varios sementales en el empadre'),
            pendiente('evidence_ids', 'La fotografía está pendiente de envío por conectividad.')])
        cuerpo = self.cuerpo([primera, segunda])
        respuesta = self.confirmar(cuerpo)
        crias = respuesta['data']['crias']
        self.assertEqual([[f['field'] for f in c['faltantes']] for c in crias], [['evidence_ids'], ['sexo', 'padre', 'evidence_ids']])
        for faltante in crias[0]['faltantes'] + crias[1]['faltantes']:
            self.assertEqual((faltante['status'], faltante['responsable_id'], faltante['resolved_at'], faltante['resolution_reason']),
                             ('PENDING', str(self.duena.public_id), None, None))
            self.assertRegex(faltante['recorded_at'], INSTANTE_UTC)
        self.assertEqual(crias[0]['faltantes'][0]['motivo'], 'La fotografía está pendiente de envío por conectividad.')
        self.assertEqual(Faltante.objects.count(), 4)
        self.assertEqual(self.confirmar(cuerpo)['data'], respuesta['data'])
        self.assertEqual(Faltante.objects.count(), 4)

    def test_faltante_que_no_se_puede_guardar_se_rechaza_sin_guardar_nada(self):
        def pendiente(campo):
            return {'field': campo, 'motivo': 'Dato pendiente declarado en el ensayo', 'responsable_id': str(self.duena.public_id)}
        foto = EvidenceFile.objects.create(
            ranch=self.rancho, uploader=self.duena, purpose='BIRTH', status='AVAILABLE',
            content_type='image/jpeg', size_bytes=1024, input_size_bytes=1024, input_sha256='d' * 64, stored_sha256='d' * 64, confirmed_at=timezone.now(), object_version='qa-v1', object_key='ensayo/parto.jpg')
        sin_peso = {k: v for k, v in ficha('QA-CRIA-002').items() if k != 'peso_nacimiento_kg'}
        casos = {
            'campo que no es de la ficha': (ficha('QA-CRIA-002', faltantes=[pendiente('color_codigo')]), {}),
            'nombre interno': (ficha('QA-CRIA-002', faltantes=[pendiente('registry_status')]), {}),
            'sexo conocido': (ficha('QA-CRIA-002', faltantes=[pendiente('sexo')]), {}),
            'padre identificado': (ficha('QA-CRIA-002', padre={'tipo': 'INTERNAL', 'animal_id': str(self.madre.pk), 'certeza': 'DECLARED'},
                                         faltantes=[pendiente('padre')]), {}),
            'evidencia ya enviada': (ficha('QA-CRIA-002', faltantes=[pendiente('evidence_ids')]), {'evidence_ids': [str(foto.pk)]}),
            'peso ya capturado': (ficha('QA-CRIA-002', faltantes=[pendiente('peso_nacimiento_kg')]), {}),
            'peso de un mortinato': (mortinato('QA-CRIA-002', faltantes=[pendiente('peso_nacimiento_kg')]), {}),
            'el mismo faltante dos veces': ({**sin_peso, 'faltantes': [pendiente('peso_nacimiento_kg'), pendiente('peso')]}, {}),
        }
        antes = conteos()
        for nombre, (segunda, extra) in casos.items():
            with self.subTest(caso=nombre):
                antes = conteos()
                respuesta = self.enviar(self.cuerpo([ficha('QA-CRIA-001'), segunda], **extra))
                self.assertEqual(respuesta.status_code, 400, respuesta.content)
                self.assertEqual(respuesta.json()['error']['details'][0]['field'], 'crias[1].faltantes')
                assert_business_rollback(self, antes, respuesta, durable=True)

    def test_peso_faltante_declarado_se_devuelve_con_su_estado_y_responsable(self):
        sin_peso = ficha('QA-CRIA-001', faltantes=[{
            'field': 'peso_nacimiento_kg', 'motivo': 'Báscula no disponible en el ensayo',
            'responsable_id': str(self.duena.public_id)}])
        del sin_peso['peso_nacimiento_kg']
        cria = self.confirmar(self.cuerpo([sin_peso]))['data']['crias'][0]
        self.assertEqual(cria['estado_registro'], 'PROVISIONAL')
        self.assertEqual(len(cria['faltantes']), 1)
        faltante = cria['faltantes'][0]
        self.assertEqual((faltante['field'], faltante['status'], faltante['responsable_id']),
                         ('peso_nacimiento_kg', 'PENDING', str(self.duena.public_id)))
        self.assertEqual((faltante['resolved_at'], faltante['resolution_reason']), (None, None))
        self.assertRegex(faltante['recorded_at'], INSTANTE_UTC)
        self.assertEqual(Medicion.objects.count(), 0)

    # --- A-05: cancelar una ficha antes del alta reduce el total

    def test_tres_fichas_menos_una_cancelada_guardan_dos(self):
        fichas = [ficha('QA-CRIA-001'), ficha('QA-CRIA-002'), ficha('QA-CRIA-003')]
        cancelada = fichas.pop(1)  # El borrador cancelado nunca sale del dispositivo.
        parto = self.confirmar(self.cuerpo(fichas))['data']
        self.assertEqual((parto['nacidos_vivos'], parto['mortinatos'], len(parto['crias'])), (2, 0, 2))
        self.assertEqual(CriaParto.objects.count(), 2)
        self.assertFalse(CriaParto.objects.filter(client_ref=cancelada['client_ref']).exists())
        self.assertFalse(FolioEstancia.objects.filter(folio_normalizado='QA-CRIA-002').exists())
        # Sin animal huérfano: toda ficha nueva es una cría de este parto, con estancia y folio.
        nuevos = Animal.objects.exclude(pk=self.madre.pk)
        self.assertEqual(nuevos.count(), 2)
        self.assertEqual(nuevos.filter(nacimiento__birth_id=parto['id'], estancias__ranch=self.rancho,
                                       estancias__folios__status='EFFECTIVE').distinct().count(), 2)
        # Sin solicitud de corrección ni revisión: el total nunca fue tres en el servidor.
        self.assertEqual((ParentageChangeRequest.objects.count(), BirthReview.objects.count()), (0, 0))
        inventario = self.client.get(f'{self.raiz}/inventory/?fecha_corte=2026-11-10').json()['data']
        self.assertEqual(inventario['vivos'], 3)
        self.assertEqual(sorted(inventario['animales']), sorted([str(self.madre.pk), *(c['id'] for c in parto['crias'])]))

    def test_un_contador_que_contradiga_la_lista_se_rechaza(self):
        for campo in ('cantidad', 'cantidad_crias', 'nacidos_vivos', 'mortinatos'):
            with self.subTest(campo=campo):
                antes = conteos()
                respuesta = self.enviar(self.cuerpo([ficha('QA-CRIA-001'), ficha('QA-CRIA-002')], **{campo: 3}))
                self.assertEqual(respuesta.status_code, 400, respuesta.content)
                self.assertNotIn('receipt', respuesta.json()['meta'])
                self.assertEqual(conteos(), antes)

    def test_cancelar_todas_las_fichas_no_guarda_un_parto_sin_crias(self):
        antes = conteos()
        respuesta = self.enviar(self.cuerpo([]))
        self.assertEqual(respuesta.status_code, 400, respuesta.content)
        self.assertEqual(respuesta.json()['error']['details'][0]['field'], 'crias')
        self.assertEqual(conteos(), antes)

    # --- mortinato

    def test_mortinato_conserva_su_ficha_y_no_entra_al_inventario_vivo(self):
        parto = self.confirmar(self.cuerpo([ficha('QA-CRIA-001'), mortinato('QA-MORT-001')]))['data']
        self.assertEqual((parto['nacidos_vivos'], parto['mortinatos']), (1, 1))
        viva, muerta = parto['crias']
        self.assertEqual((viva['folio'], viva['estado_inventario']), ('QA-CRIA-001', 'ACTIVE'))
        self.assertEqual((muerta['folio'], muerta['estado_inventario']), ('QA-MORT-001', 'DEAD'))
        # No se exige inventar un peso para el mortinato (REGLAS 3.1).
        self.assertEqual(muerta['faltantes'], [])
        self.assertFalse(Medicion.objects.filter(animal_id=muerta['id']).exists())
        self.assertEqual(Medicion.objects.filter(animal_id=viva['id']).count(), 1)

        inventario = self.client.get(f'{self.raiz}/inventory/?fecha_corte=2026-11-10&fecha_desde=2026-11-01').json()['data']
        self.assertEqual(inventario['vivos'], 2)
        self.assertEqual(sorted(inventario['animales']), sorted([str(self.madre.pk), viva['id']]))
        self.assertNotIn(muerta['id'], str({k: inventario[k] for k in ('animales', 'provisionales', 'muertos', 'salidos')}))
        self.assertEqual((inventario['conciliacion']['entradas'], inventario['conciliacion']['final']), (1, 2))
        listado = self.client.get(f'{self.raiz}/animals/').json()['data']
        self.assertNotIn(muerta['id'], [fila['id'] for fila in listado])
        # Permanece en la historia: su ficha y su madre se pueden consultar.
        detalle = self.client.get(f'{self.raiz}/animals/{muerta["id"]}/')
        self.assertEqual(detalle.status_code, 200, detalle.content)
        self.assertEqual((detalle.json()['data']['folio'], detalle.json()['data']['estado_inventario']), ('QA-MORT-001', 'DEAD'))
        self.assertEqual(CriaParto.objects.get(animal_id=muerta['id']).birth_condition, 'STILLBORN')
        self.assertEqual(Parentage.objects.get(animal_id=muerta['id'], role='MOTHER').parent_id, self.madre.pk)

    def test_parto_solo_de_mortinatos_se_guarda_sin_sumar_al_inventario(self):
        parto = self.confirmar(self.cuerpo([mortinato('QA-MORT-001'), mortinato('QA-MORT-002')]))['data']
        self.assertEqual((parto['nacidos_vivos'], parto['mortinatos']), (0, 2))
        inventario = self.client.get(f'{self.raiz}/inventory/?fecha_corte=2026-11-10').json()['data']
        self.assertEqual((inventario['vivos'], inventario['animales']), (1, [str(self.madre.pk)]))

    # --- A-06: repetir la misma operación

    def test_veinte_reintentos_devuelven_el_mismo_resultado_sin_crear_animales(self):
        # D4-PARTO (ACEPTACION §11.4.7): la trabajadora captura y es la responsable, madre
        # QA-MADRE-001 nacida el 2024-01-01 e ingresada el 2026-10-01, parto del 2026-11-10 a las
        # 18:00 UTC sin gestación previa, con la reserva en línea obtenida por su ruta.
        trabajadora, _, cliente = self.trabajador()
        reserva = cliente.post(f'{self.raiz}/animals/{self.madre.pk}/birth-reservations/', {}, format='json')
        self.assertEqual(reserva.status_code, 201, reserva.content)
        cuerpo = self.cuerpo([ficha('QA-CRIA-001'), ficha('QA-CRIA-002', sexo='MALE', peso_nacimiento_kg=3.8)],
                             responsable_id=str(trabajadora.public_id), reservation_id=reserva.json()['data']['id'])
        self.client = cliente
        primero = self.enviar(cuerpo)
        self.assertEqual(primero.status_code, 201, primero.content)
        self.assertEqual((primero.json()['data']['actor_id'], primero.json()['data']['responsable_id']),
                         (str(trabajadora.public_id),) * 2)
        esperado, despues_del_primero = primero.json(), conteos()
        solicitudes = {esperado['meta']['request_id']}
        for intento in range(1, 21):
            with self.subTest(intento=intento):
                respuesta = self.enviar(cuerpo)
                self.assertEqual(respuesta.status_code, 201, respuesta.content)
                contenido = respuesta.json()
                self.assertEqual(contenido['data'], esperado['data'])
                self.assertEqual(contenido['meta']['receipt'], esperado['meta']['receipt'])
                # El `request_id` identifica cada petición; no es la identidad de la operación.
                self.assertNotIn(contenido['meta']['request_id'], solicitudes)
                solicitudes.add(contenido['meta']['request_id'])
        self.assertEqual(conteos(), despues_del_primero)
        self.assertEqual((Parto.objects.count(), CriaParto.objects.count()), (1, 2))
        self.assertEqual(Animal.objects.exclude(pk=self.madre.pk).count(), 2)
        self.assertEqual(Auditoria.objects.filter(action='BIRTH_CREATED').count(), 1)
        self.assertEqual(BirthReservation.objects.get().status, 'CONSUMED')

    def test_el_reintento_no_vuelve_a_pasar_por_la_reserva_ya_consumida(self):
        reserva = self.client.post(f'{self.raiz}/animals/{self.madre.pk}/birth-reservations/', {}, format='json').json()['data']
        cuerpo = self.cuerpo([ficha('QA-CRIA-001')], reservation_id=reserva['id'])
        primero = self.confirmar(cuerpo)
        self.assertEqual(BirthReservation.objects.get(pk=reserva['id']).status, 'CONSUMED')
        # Una reserva consumida ya no se puede usar: si la repetición la exigiera, sería un 409.
        repetido = self.confirmar(cuerpo)
        self.assertEqual((repetido['data'], repetido['meta']['receipt']), (primero['data'], primero['meta']['receipt']))
        self.assertEqual(BirthReservation.objects.get(pk=reserva['id']).version, 1)

    def _repetir_tras(self, cambio, cuerpo=None):
        cuerpo = cuerpo or self.cuerpo([ficha('QA-CRIA-001'), ficha('QA-CRIA-002')])
        primero = self.confirmar(cuerpo)
        escrito = conteos()
        cambio()
        repetido = self.enviar(cuerpo)
        self.assertEqual(repetido.status_code, 201, repetido.content)
        self.assertEqual(repetido.json()['data'], primero['data'])
        self.assertEqual(repetido.json()['meta']['receipt'], primero['meta']['receipt'])
        self.assertEqual(conteos(), escrito)

    def test_reintento_tras_cambiar_el_custodio_oficial_no_es_conflicto(self):
        otra = get_user_model().objects.create_user(nombre='Codueña QA', phone='+12025550191', phone_verified=True)

        def cambiar():
            self.rancho.official_owner = otra
            self.rancho.save(update_fields=['official_owner'])
        self._repetir_tras(cambiar)

    def test_reintento_tras_retirar_al_responsable_devuelve_el_resultado(self):
        responsable, vinculo, _ = self.trabajador()

        def retirar():
            vinculo.status, vinculo.valid_until = 'REVOKED', timezone.now()
            vinculo.revocation_reason = 'Retiro sintético posterior al parto'
            vinculo.save()
        self._repetir_tras(retirar, self.cuerpo([ficha('QA-CRIA-001')], responsable_id=str(responsable.public_id)))

    def test_reintento_tras_retirar_un_codigo_del_catalogo_devuelve_el_resultado(self):
        self._repetir_tras(lambda: AnimalCatalogValue.objects.update(active=False))

    def test_reintento_tras_anular_el_parto_devuelve_el_resultado_registrado(self):
        # La anulación es otra operación: no reescribe el resultado de la captura original.
        self._repetir_tras(lambda: Parto.objects.update(status='ANNULLED'))

    def test_reintento_tras_corregir_una_cria_devuelve_el_resultado_registrado(self):
        self._repetir_tras(lambda: Animal.objects.exclude(pk=self.madre.pk).update(color_code='NEGRO', version=2))

    def test_reintento_desde_otro_dispositivo_de_la_misma_cuenta(self):
        cuerpo = self.cuerpo([ficha('QA-CRIA-001')])
        primero = self.confirmar(cuerpo)
        otro = APIClient()
        self.assertNotEqual(authenticate_client(otro, self.duena).device_id, self.sesion.device_id)
        repetido = self.enviar(cuerpo, cliente=otro)
        self.assertEqual(repetido.status_code, 201, repetido.content)
        self.assertEqual(repetido.json()['data'], primero['data'])
        self.assertEqual(Parto.objects.count(), 1)

    def test_el_resultado_solo_entrega_lo_que_el_actor_puede_ver_hoy(self):
        _, vinculo, cliente = self.trabajador()
        cuerpo = self.cuerpo([ficha('QA-CRIA-001')])
        primero = self.enviar(cuerpo, cliente=cliente).json()
        protegidos = {'sanidad', 'aptitud_reproductiva', 'gestacion', 'lactancia'}
        self.assertLessEqual({'sanidad', 'aptitud_reproductiva', 'gestacion'}, set(primero['data']['crias'][0]))

        def repetir_sin(*permisos):
            vinculo.permissions = [p for p in vinculo.permissions if p not in permisos]
            vinculo.access_revision += 1
            vinculo.save()
            respuesta = self.enviar(cuerpo, cliente=cliente)
            self.assertEqual(respuesta.status_code, 201, respuesta.content)
            self.assertEqual(respuesta.json()['meta']['receipt'], primero['meta']['receipt'])
            return respuesta.json()['data']
        # ADR-005: el resultado guardado no es permiso para leer lo que ya se retiró.
        sin_reproduccion = repetir_sin('reproduction.read')
        self.assertEqual(set(primero['data']['crias'][0]) - set(sin_reproduccion['crias'][0]),
                         {'aptitud_reproductiva', 'gestacion', 'lactancia'} & set(primero['data']['crias'][0]))
        sin_sanidad = repetir_sin('health.read')
        self.assertFalse(protegidos & set(sin_sanidad['crias'][0]))
        # Lo que queda no cambia de valor: solo se quitaron campos.
        self.assertEqual(sin_sanidad['crias'][0], {k: v for k, v in primero['data']['crias'][0].items() if k not in protegidos})
        sin_fichas = repetir_sin('animal.read')
        self.assertNotIn('crias', sin_fichas)
        self.assertEqual(sin_fichas, {k: v for k, v in primero['data'].items() if k != 'crias'})
        self.assertEqual((sin_fichas['nacidos_vivos'], len(sin_fichas['client_refs'])), (1, 1))
        # Lo guardado sigue completo: si el permiso vuelve, vuelve el resultado entero.
        self.assertEqual(Operacion.objects.get().response_data, primero['data'])

    def test_quien_captura_sin_lectura_de_fichas_recibe_conteos_e_identidades(self):
        _, _, cliente = self.trabajador(permisos=['ranch.read', 'birth.capture'])
        respuesta = self.enviar(self.cuerpo([ficha('QA-CRIA-001'), mortinato('QA-MORT-001')]), cliente=cliente)
        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        datos = respuesta.json()['data']
        self.assertNotIn('crias', datos)
        self.assertEqual((datos['nacidos_vivos'], datos['mortinatos'], len(datos['client_refs'])), (1, 1, 2))
        self.assertEqual(respuesta.json()['meta']['receipt']['resource_id'], datos['id'])
        self.assertEqual(len(Operacion.objects.get().response_data['crias']), 2)

    def test_reintento_sin_permiso_vigente_no_devuelve_el_resultado(self):
        _, vinculo, cliente = self.trabajador()
        cuerpo = self.cuerpo([ficha('QA-CRIA-001')])
        primero = self.enviar(cuerpo, cliente=cliente)
        self.assertEqual(primero.status_code, 201, primero.content)
        vinculo.permissions = [p for p in vinculo.permissions if p != 'birth.capture']
        vinculo.access_revision += 1
        vinculo.save()
        denegado = self.enviar(cuerpo, cliente=cliente)
        self.assertEqual(denegado.status_code, 403, denegado.content)
        self.assertNotIn('data', denegado.json())
        self.assertNotIn('receipt', denegado.json()['meta'])
        vinculo.status, vinculo.valid_until = 'REVOKED', timezone.now()
        vinculo.revocation_reason = 'Retiro sintético del acceso'
        vinculo.save()
        retirado = self.enviar(cuerpo, cliente=cliente)
        self.assertIn(retirado.status_code, (403, 404), retirado.content)
        self.assertNotIn(primero.json()['data']['id'], retirado.content.decode())
        self.assertEqual(Parto.objects.count(), 1)

    def test_mismo_operation_id_con_otro_contenido_es_conflicto_y_conserva_el_primero(self):
        cuerpo = self.cuerpo([ficha('QA-CRIA-001'), ficha('QA-CRIA-002')])
        primero = self.confirmar(cuerpo)
        escrito = conteos()
        variantes = {
            'peso de una cría': {**cuerpo, 'crias': [{**cuerpo['crias'][0], 'peso_nacimiento_kg': 3.6}, cuerpo['crias'][1]]},
            'una ficha menos': {**cuerpo, 'crias': cuerpo['crias'][:1]},
            'otra fecha': {**cuerpo, 'fecha_efectiva': '2026-11-09'},
            'otro motivo': {**cuerpo, 'motivo_sin_gestacion': 'Otro motivo sintético de regularización'},
        }
        for nombre, otro in variantes.items():
            with self.subTest(cambio=nombre):
                respuesta = self.enviar(otro)
                self.assertEqual(respuesta.status_code, 409, respuesta.content)
                self.assertEqual(respuesta.json()['error']['code'], 'IDEMPOTENCY_CONFLICT')
                self.assertEqual(conteos(), escrito)
        self.assertEqual(self.confirmar(cuerpo)['data'], primero['data'])

    def test_mismo_operation_id_en_otro_rancho_es_conflicto(self):
        from apps.ranches.models import Ranch
        from apps.ranches.services import OWNER_PERMISSIONS
        otro = Ranch.objects.create(name='Rancho QA 2', country='MX', state='Jalisco', municipality='QA', locality='QA',
                                    descriptive_location='Segundo predio sintético', official_owner=self.duena)
        Vinculo.objects.create(user=self.duena, ranch=otro, scope_type='RANCH', profile='OWNER', status='ACTIVE',
                               permissions=OWNER_PERMISSIONS, valid_from=timezone.now() - timedelta(days=365))
        cuerpo = self.cuerpo([ficha('QA-CRIA-001')])
        self.confirmar(cuerpo)
        escrito = conteos()
        respuesta = self.enviar(cuerpo, raiz=f'/api/v1/ranches/{otro.pk}')
        self.assertEqual(respuesta.status_code, 409, respuesta.content)
        self.assertEqual(respuesta.json()['error']['code'], 'IDEMPOTENCY_CONFLICT')
        self.assertEqual(conteos(), escrito)

    def test_operation_id_usado_por_otro_tipo_de_operacion_es_conflicto(self):
        from apps.core.domain import json_data
        from apps.reproduction.serializers import BirthInput
        from apps.synchronization.services import fingerprint_payload
        cuerpo = self.cuerpo([ficha('QA-CRIA-001')])
        entrada = BirthInput(data=cuerpo)
        self.assertTrue(entrada.is_valid(), entrada.errors)
        misma_huella = fingerprint_payload(json_data(
            {k: v for k, v in entrada.validated_data.items() if k != 'operation_id'}))
        # Ni siquiera con la misma huella: la identidad ya pertenece a otra operación.
        for huella in ('b' * 64, misma_huella):
            with self.subTest(misma_huella=huella == misma_huella):
                Operacion.objects.all().delete()
                Operacion.objects.create(
                    operation_id=cuerpo['operation_id'], author=self.duena, ranch=self.rancho, kind='RANCH_UPDATE',
                    normalized_fingerprint=huella, status='CONFIRMED', received_at=timezone.now(),
                    resource_id=self.rancho.pk, resource_version=2, response_data={'id': str(self.rancho.pk)})
                antes = conteos()
                respuesta = self.enviar(cuerpo)
                self.assertEqual(respuesta.status_code, 409, respuesta.content)
                self.assertEqual(respuesta.json()['error']['code'], 'IDEMPOTENCY_CONFLICT')
                self.assertEqual(conteos(), antes)

    def test_mismo_operation_id_desde_otra_cuenta_es_un_parto_independiente(self):
        cuerpo = self.cuerpo([ficha('QA-CRIA-001')])
        primero = self.confirmar(cuerpo)
        otra_duena, otro_rancho = seed_owner()
        otra_madre, _ = seed_animal(otra_duena, otro_rancho, 'QA-MADRE-B')
        cliente = APIClient()
        authenticate_client(cliente, otra_duena)
        ajeno = self.enviar({**cuerpo, 'madre_id': str(otra_madre.pk), 'responsable_id': str(otra_duena.public_id)},
                            cliente=cliente, raiz=f'/api/v1/ranches/{otro_rancho.pk}')
        self.assertEqual(ajeno.status_code, 201, ajeno.content)
        self.assertNotEqual(ajeno.json()['data']['id'], primero['data']['id'])
        self.assertEqual(Operacion.objects.filter(operation_id=cuerpo['operation_id']).count(), 2)
        self.assertEqual(Parto.objects.count(), 2)

    # --- una segunda captura del mismo parto

    def test_otra_operacion_para_el_mismo_parto_queda_en_revision_sin_animales(self):
        self.confirmar(self.cuerpo([ficha('QA-CRIA-001')]))
        escrito = conteos()
        segundo = self.cuerpo([ficha('QA-CRIA-002')])
        respuesta = self.enviar(segundo)
        self.assertEqual(respuesta.status_code, 202, respuesta.content)
        contenido = respuesta.json()
        revision = BirthReview.objects.get()
        self.assertEqual(contenido['data']['status'], 'UNDER_REVIEW')
        self.assertEqual(contenido['meta']['receipt'], {
            'operation_id': segundo['operation_id'], 'status': 'UNDER_REVIEW',
            'received_at': contenido['meta']['receipt']['received_at'],
            'resource_id': str(revision.pk), 'resource_version': 1})
        despues = conteos()
        self.assertEqual({t: despues[t] - escrito[t] for t in escrito if despues[t] != escrito[t]},
                         {'Operacion': 1, 'Auditoria': 1, 'BirthReview': 1})
        repetido = self.enviar(segundo)
        self.assertEqual(repetido.status_code, 202, repetido.content)
        self.assertEqual((repetido.json()['data'], repetido.json()['meta']['receipt']),
                         (contenido['data'], contenido['meta']['receipt']))
        self.assertEqual(conteos(), despues)

    # --- atomicidad: nada queda guardado a medias

    def test_segunda_cria_invalida_no_guarda_el_parto_ni_la_primera_cria(self):
        reserva = self.client.post(f'{self.raiz}/animals/{self.madre.pk}/birth-reservations/', {}, format='json').json()['data']
        casos = {
            'peso cero': (ficha('QA-CRIA-002', peso_nacimiento_kg=0), 400, 'VALIDATION_ERROR'),
            'viva sin peso ni faltante': ({k: v for k, v in ficha('QA-CRIA-002').items() if k != 'peso_nacimiento_kg'}, 400, 'VALIDATION_ERROR'),
            'folio repetido en el parto': (ficha('qa-cria-001'), 400, 'VALIDATION_ERROR'),
            'folio ocupado en el rancho': (ficha('qa-madre-001'), 409, 'ANIMAL_FOLIO_CONFLICT'),
            'código fuera del catálogo': (ficha('QA-CRIA-002', color_codigo='INEXISTENTE'), 400, 'VALIDATION_ERROR'),
            'padre interno inexistente': (ficha('QA-CRIA-002', padre={
                'tipo': 'INTERNAL', 'animal_id': str(uuid4()), 'certeza': 'DECLARED'}), 404, 'NOT_FOUND'),
            'responsable del faltante ajeno': ({**{k: v for k, v in ficha('QA-CRIA-002').items() if k != 'peso_nacimiento_kg'}, 'faltantes': [{
                'field': 'peso_nacimiento_kg', 'motivo': 'Báscula no disponible en el ensayo',
                'responsable_id': str(uuid4())}]}, 400, 'VALIDATION_ERROR'),
        }
        antes = conteos()
        for nombre, (segunda, estado, codigo) in casos.items():
            with self.subTest(defecto=nombre):
                antes = conteos()
                respuesta = self.enviar(self.cuerpo([ficha('QA-CRIA-001'), segunda], reservation_id=reserva['id']))
                self.assertEqual(respuesta.status_code, estado, respuesta.content)
                self.assertEqual(respuesta.json()['error']['code'], codigo)
                assert_business_rollback(self, antes, respuesta,
                    durable=nombre not in ('peso cero', 'padre interno inexistente'))
                self.assertEqual(BirthReservation.objects.get(pk=reserva['id']).status, 'ACTIVE')
        self.assertEqual(self.enviar(self.cuerpo([ficha('QA-CRIA-001'), casos['peso cero'][0]])).json()['error']['details'][0]['field'],
                         'crias[1].peso_nacimiento_kg')

    def _fallo_interno(self, objetivo, **parche):
        reserva = self.client.post(f'{self.raiz}/animals/{self.madre.pk}/birth-reservations/', {}, format='json').json()['data']
        cuerpo = self.cuerpo([ficha('QA-CRIA-001'), ficha('QA-CRIA-002')], reservation_id=reserva['id'])
        antes = conteos()
        self.client.raise_request_exception = False
        with patch(objetivo, **parche), self.assertLogs('apps.core.exceptions', level='ERROR') as registro:
            respuesta = self.enviar(cuerpo)
        self.assertEqual(len(registro.records), 1)
        self.assertEqual(respuesta.status_code, 500, respuesta.content)
        self.assertEqual(respuesta.json()['error']['code'], 'INTERNAL_ERROR')
        self.assertNotIn('receipt', respuesta.json()['meta'])
        self.assertEqual(conteos(), antes)
        self.assertFalse(Operacion.objects.filter(operation_id=cuerpo['operation_id']).exists())
        self.assertEqual(BirthReservation.objects.get(pk=reserva['id']).status, 'ACTIVE')
        # Tras el fallo, el mismo envío se puede repetir con su misma identidad y se confirma una vez.
        confirmado = self.confirmar(cuerpo)
        self.assertEqual((confirmado['data']['nacidos_vivos'], Parto.objects.count(), CriaParto.objects.count()), (2, 1, 2))
        self.assertEqual(BirthReservation.objects.get(pk=reserva['id']).status, 'CONSUMED')

    def test_fallo_al_escribir_la_segunda_cria_revierte_todo(self):
        original = CriaParto.objects.create
        llamadas = []

        def fallar_en_la_segunda(*args, **kwargs):
            llamadas.append(1)
            if len(llamadas) == 2:
                raise RuntimeError('fallo simulado en la segunda cría')
            return original(*args, **kwargs)
        self._fallo_interno('apps.reproduction.services.CriaParto.objects.create', side_effect=fallar_en_la_segunda)
        self.assertEqual(len(llamadas), 2)  # la primera cría se escribió y la segunda falló

    def test_fallo_al_escribir_la_auditoria_revierte_el_parto_y_su_acuse(self):
        self._fallo_interno('apps.reproduction.services.registrar_auditoria', side_effect=RuntimeError('fallo simulado de auditoría'))

    def test_fallo_al_guardar_el_resultado_revierte_el_parto_ya_escrito(self):
        # El parto y sus crías ya están escritos cuando se arma el resultado; sin resultado
        # guardado no hay acuse, así que tampoco puede quedar el parto.
        self._fallo_interno('apps.reproduction.births.birth_data', side_effect=RuntimeError('fallo simulado del resultado'))

    def test_el_servicio_conserva_su_huella_cuando_no_recibe_la_del_cliente(self):
        # La ruta de ensayo y las pruebas de API-002 llaman al servicio sin huella.
        from apps.reproduction.services import IdempotencyConflictError, create_birth_atomic
        carga = {'effective_date': '2026-11-10', 'responsible': self.duena, 'offspring': [{
            'client_ref': str(uuid4()), 'folio': 'QA-CRIA-001', 'sex': 'FEMALE', 'breed_code': 'PELIBUEY',
            'birth_condition': 'LIVE', 'birth_weight': '3.50'}]}
        llamada = dict(author=self.duena, device_id=uuid4(), ranch=self.rancho, mother=self.madre, operation_id=uuid4())
        primero = create_birth_atomic(payload=carga, **llamada)
        self.assertEqual(create_birth_atomic(payload=carga, **llamada)[0], primero[0])
        with self.assertRaises(IdempotencyConflictError):
            create_birth_atomic(payload={**carga, 'offspring': [{**carga['offspring'][0], 'birth_weight': '3.60'}]}, **llamada)
        self.assertEqual(Parto.objects.count(), 1)


class PartoConcurrenteTests(BaseParto, TransactionTestCase):
    """Dos conexiones reales a PostgreSQL por petición simultánea."""

    def setUp(self):
        self.preparar()
        self.acceso = self.client._credentials['HTTP_AUTHORIZATION']

    def _simultaneos(self, cuerpos):
        barrera = Barrier(len(cuerpos))

        def enviar(cuerpo):
            try:
                cliente = APIClient()
                cliente.credentials(HTTP_AUTHORIZATION=self.acceso)
                barrera.wait(timeout=30)
                respuesta = self.enviar(cuerpo, cliente=cliente)
                return respuesta.status_code, respuesta.json()
            finally:
                connections.close_all()
        with ThreadPoolExecutor(max_workers=len(cuerpos)) as grupo:
            return list(grupo.map(enviar, cuerpos))

    def test_veinte_envios_simultaneos_de_la_misma_operacion_confirman_un_parto(self):
        cuerpo = self.cuerpo([ficha('QA-CRIA-001'), ficha('QA-CRIA-002', sexo='MALE', peso_nacimiento_kg=3.8)])
        respuestas = self._simultaneos([cuerpo] * 20)
        self.assertEqual({estado for estado, _ in respuestas}, {201}, respuestas)
        primero = respuestas[0][1]
        for _, contenido in respuestas:
            self.assertEqual(contenido['data'], primero['data'])
            self.assertEqual(contenido['meta']['receipt'], primero['meta']['receipt'])
        self.assertEqual(len({contenido['meta']['request_id'] for _, contenido in respuestas}), 20)
        self.assertEqual((Parto.objects.count(), CriaParto.objects.count(), Operacion.objects.count()), (1, 2, 1))
        self.assertEqual(Animal.objects.exclude(pk=self.madre.pk).count(), 2)
        self.assertEqual(Auditoria.objects.filter(action='BIRTH_CREATED').count(), 1)

    def test_dos_operaciones_simultaneas_del_mismo_parto_no_duplican_el_inventario(self):
        respuestas = self._simultaneos([self.cuerpo([ficha('QA-CRIA-001')]), self.cuerpo([ficha('QA-CRIA-002')])])
        self.assertEqual(sorted(estado for estado, _ in respuestas), [201, 202], respuestas)
        self.assertEqual(sorted(c['meta']['receipt']['status'] for _, c in respuestas), ['EVIDENCE_PENDING', 'UNDER_REVIEW'])
        self.assertEqual((Parto.objects.count(), CriaParto.objects.count(), BirthReview.objects.count()), (1, 1, 1))
        self.assertEqual(Animal.objects.exclude(pk=self.madre.pk).count(), 1)

    def test_el_mismo_folio_en_dos_partos_simultaneos_se_asigna_una_vez(self):
        otra_madre, _ = seed_animal(self.duena, self.rancho, 'QA-MADRE-002')
        respuestas = self._simultaneos([
            self.cuerpo([ficha('QA-CRIA-001')]),
            self.cuerpo([ficha('qa-cria-001')], madre_id=str(otra_madre.pk)),
        ])
        self.assertEqual(sorted(estado for estado, _ in respuestas), [201, 409], respuestas)
        self.assertEqual(next(c for e, c in respuestas if e == 409)['error']['code'], 'ANIMAL_FOLIO_CONFLICT')
        self.assertEqual((Parto.objects.count(), CriaParto.objects.count(), Operacion.objects.count()), (1, 1, 2))
        self.assertEqual(FolioEstancia.objects.filter(folio_normalizado='QA-CRIA-001').count(), 1)
