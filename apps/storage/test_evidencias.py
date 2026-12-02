"""API-020: evidencias privadas y archivos pendientes (ADR-006, REGLAS 3.5 y 6.2, A-12, RNF-02/07).

Los datos son sintéticos. El almacén es ``AlmacenMemoria``: imita la escritura condicional y
las versiones de S3 y permite provocar fallos. ``AlmacenS3`` se comprueba aparte contra el
modelo de servicio de botocore, sin red.
"""
import base64
import hashlib
import struct
import warnings
import zlib
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, time, timedelta, timezone as dt_timezone
from io import BytesIO, StringIO
from itertools import count
from threading import Barrier
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit
from uuid import UUID, uuid4

import boto3
from botocore.config import Config
from botocore.stub import Stubber
from django.contrib.auth import get_user_model
from django.core.exceptions import ImproperlyConfigured
from django.core.files.uploadedfile import SimpleUploadedFile
from django.core.management import call_command
from django.core.management.base import CommandError
from django.db import IntegrityError, connections, transaction
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from PIL import Image
from PIL.PngImagePlugin import PngInfo
from rest_framework.test import APIClient

from apps.accounts.test_helpers import authenticate_client
from apps.animals.domain_models import AnimalCatalogValue
from apps.animals.models import Animal, EstanciaAnimal, Faltante, FolioEstancia
from apps.auditing.models import Auditoria
from apps.core.domain import ranch_today
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import OWNER_PERMISSIONS
from apps.reproduction.models import Parto
from apps.synchronization.models import Operacion

from . import almacen_memoria
from .almacen_memoria import AlmacenMemoria
from .backends import AlmacenNoDisponible, AlmacenS3, AlmacenSinConfigurar, ObjetoYaExiste, almacen
from .images import (
    EXCESSIVE_DIMENSIONS, MAX_IMAGE_BYTES, UNREADABLE_CONTENT, UNSUPPORTED_TYPE, ImagenRechazada, detectar_formato,
    procesar_imagen,
)
from .models import EvidenceFile, EvidenceLink
from .settings_checks import check_evidence_backend, check_evidence_url_ttl

RUTA_ARCHIVOS = '/api/v1/files/'
MARCA_UBICACION = 'QA-UBICACION-20.66-103.35'
_telefonos = count(5000)


def huella(data):
    return hashlib.sha256(data).hexdigest()


def exif_con_ubicacion(orientacion=6):
    exif = Image.Exif()
    exif[0x0112] = orientacion               # Orientation
    exif[0x010F] = MARCA_UBICACION           # Make
    exif[0x8825] = {1: 'N', 2: (20.0, 39.0, 36.0), 3: 'W', 4: (103.0, 21.0, 0.0)}  # GPSInfo
    return exif.tobytes()


def jpeg(size=(64, 48), color=(150, 40, 40), **opciones):
    salida = BytesIO()
    Image.new('RGB', size, color).save(salida, 'JPEG', quality=85, **opciones)
    return salida.getvalue()


def png(size=(32, 32), color=(20, 120, 60, 255), **opciones):
    salida = BytesIO()
    Image.new('RGBA', size, color).save(salida, 'PNG', **opciones)
    return salida.getvalue()


def webp(size=(40, 40), color=(30, 30, 160), **opciones):
    salida = BytesIO()
    Image.new('RGB', size, color).save(salida, 'WEBP', quality=80, **opciones)
    return salida.getvalue()


def png_de(bytes_totales):
    """PNG válido de tamaño exacto: agrega un bloque auxiliar privado antes de IEND."""
    base = png()
    relleno = b'\0' * (bytes_totales - len(base) - 12)
    bloque = struct.pack('>I', len(relleno)) + b'prVt' + relleno + struct.pack('>I', zlib.crc32(b'prVt' + relleno))
    return base[:-12] + bloque + base[-12:]


def crear_cuenta(nombre):
    return get_user_model().objects.create_user(
        nombre=nombre, phone=f'+1202555{next(_telefonos):04d}', phone_verified=True,
    )


def crear_rancho(nombre='Rancho QA'):
    owner = crear_cuenta('Dueño QA')
    ranch = Ranch.objects.create(
        name=nombre, country='MX', state='Jalisco', municipality='QA', locality='QA',
        descriptive_location='Predio sintético de pruebas', official_owner=owner,
    )
    Vinculo.objects.create(
        user=owner, ranch=ranch, scope_type='RANCH', profile='OWNER', status='ACTIVE',
        permissions=OWNER_PERMISSIONS, valid_from=timezone.now() - timedelta(days=365),
    )
    return owner, ranch


def crear_madre(owner, ranch, folio='MADRE-1'):
    entrada = ranch_today(ranch) - timedelta(days=90)
    animal = Animal.objects.create(
        sex='FEMALE', breed_code='PELIBUEY', color_code='BLANCO', registered_at=timezone.now(),
        birth_date=entrada - timedelta(days=700), registry_status='COMPLETE',
    )
    estancia = EstanciaAnimal.objects.create(
        animal=animal, ranch=ranch, custodian=owner, entry_date=entrada, entry_reason='PURCHASE',
    )
    FolioEstancia.objects.create(
        estancia=estancia, ranch=ranch, folio=folio, folio_normalizado=folio,
        valid_from=datetime.combine(entrada, time.min, dt_timezone.utc),
    )
    return animal


def cliente_de(user):
    client = APIClient()
    authenticate_client(client, user)
    return client


class Escenario:
    """Rancho sintético, cuentas y ayudas de petición compartidas por las pruebas con base."""

    def preparar(self):
        AlmacenMemoria.reiniciar()
        AnimalCatalogValue.objects.get_or_create(kind='BREED', code='PELIBUEY', version='1.0', defaults={'label': 'Raza sintética QA'})
        AnimalCatalogValue.objects.get_or_create(kind='COLOR', code='BLANCO', version='1.0', defaults={'label': 'Color sintético QA'})
        self.owner, self.ranch = crear_rancho()
        self.madre = crear_madre(self.owner, self.ranch)
        self.client = cliente_de(self.owner)
        self.root = f'/api/v1/ranches/{self.ranch.pk}'

    def miembro(self, permisos, ranch=None):
        user = crear_cuenta('Trabajador QA')
        vinculo = Vinculo.objects.create(
            user=user, ranch=ranch or self.ranch, scope_type='RANCH', profile='WORKER', status='ACTIVE',
            permissions=permisos, valid_from=timezone.now() - timedelta(days=1),
        )
        return user, vinculo, cliente_de(user)

    def parto(self, crias=2, client=None, madre=None, ranch=None, owner=None, **cambios_cria):
        ranch, owner = ranch or self.ranch, owner or self.owner
        data = {
            'operation_id': str(uuid4()), 'madre_id': str((madre or self.madre).pk),
            'fecha_efectiva': ranch_today(ranch).isoformat(), 'responsable_id': str(owner.public_id),
            'motivo_sin_gestacion': 'Parto sintético sin gestación registrada',
            'crias': [{
                'client_ref': str(uuid4()), 'folio': f'CRIA-{uuid4().hex[:8]}', 'sexo': 'FEMALE',
                'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO', 'condicion_nacimiento': 'LIVE',
                'peso_nacimiento_kg': 3.4,
                'padre': {'tipo': 'UNKNOWN', 'certeza': 'DECLARED', 'motivo': 'Sin información paterna disponible'},
                **cambios_cria,
            } for _ in range(crias)],
        }
        response = (client or self.client).post(f'/api/v1/ranches/{ranch.pk}/births/', data, format='json')
        assert response.status_code == 201, response.content
        return response.json()['data']

    def compra(self, sin=('evidence_ids',), evidence_ids=None, folio=None):
        hoy = ranch_today(self.ranch)
        data = {
            'operation_id': str(uuid4()), 'folio': folio or f'COMPRA-{uuid4().hex[:8]}', 'sexo': 'FEMALE',
            'raza_codigo': 'PELIBUEY', 'color_codigo': 'BLANCO', 'fecha_ingreso': hoy.isoformat(),
            'propietario_id': str(self.owner.public_id), 'motivo_ingreso': 'PURCHASE',
            'fecha_nacimiento': (hoy - timedelta(days=400)).isoformat(),
            'faltantes': [{'field': campo, 'motivo': 'No se pudo obtener al momento de la captura',
                           'responsable_id': str(self.owner.public_id)} for campo in sin],
        }
        if 'peso_actual_kg' not in sin:
            data.update(peso_actual_kg=31.5, fecha_peso=hoy.isoformat())
        if evidence_ids is not None:
            data['evidence_ids'] = evidence_ids
        response = self.client.post(f'{self.root}/animals/', data, format='json')
        assert response.status_code == 201, response.content
        return response.json()['data']

    def subir(self, contenido, resource_id, purpose='BIRTH', *, file_id=None, operation_id=None, sha256=None,
              nombre='foto.jpg', tipo='image/jpeg', client=None, extra=None):
        data = {
            'file_id': str(file_id or uuid4()), 'operation_id': str(operation_id or uuid4()),
            'resource_id': str(resource_id), 'purpose': purpose,
            'sha256': huella(contenido) if sha256 is None else sha256,
            'file': SimpleUploadedFile(nombre, contenido, content_type=tipo), **(extra or {}),
        }
        return (client or self.client).post(RUTA_ARCHIVOS, data, format='multipart')

    def estados(self, parto):
        ids = [cria['id'] for cria in parto['crias']]
        return sorted(Animal.objects.filter(pk__in=ids).values_list('registry_status', flat=True))


@override_settings(EVIDENCE_STORAGE_BACKEND=almacen_memoria.RUTA)
class PendientesYCargaTests(Escenario, TestCase):
    def setUp(self):
        self.preparar()

    def test_birth_evidence_reminder_escalates_to_owner_and_clears_after_upload(self):
        from apps.reproduction.models import Parto

        parto = self.parto(crias=1)
        url = self.root + '/birth-evidence-reminders/'
        self.assertEqual(self.client.get(url).json()['data'], [])
        worker, _, worker_client = self.miembro(['birth.read'])
        Parto.objects.filter(pk=parto['id']).update(
            responsible=worker, created_by=worker, created_at=timezone.now() - timedelta(days=2))
        reminder = worker_client.get(url)
        self.assertEqual(reminder.status_code, 200, reminder.content)
        self.assertEqual(reminder.json()['data'][0]['birth_id'], parto['id'])
        self.assertFalse(reminder.json()['data'][0]['escalated'])
        self.assertEqual(self.client.get(url).json()['data'], [])
        Parto.objects.filter(pk=parto['id']).update(created_at=timezone.now() - timedelta(days=8))
        self.assertTrue(self.client.get(url).json()['data'][0]['escalated'])
        uploaded = self.subir(jpeg(), parto['id'])
        self.assertEqual(uploaded.status_code, 201, uploaded.content)
        self.assertEqual(self.client.get(url).json()['data'], [])

    def test_correction_attachment_cannot_complete_a_birth_photo(self):
        from apps.reproduction.birth_corrections import validate_evidence
        from apps.reproduction.models import Parto
        from rest_framework.exceptions import ValidationError

        first = self.parto(crias=1)
        uploaded = self.subir(jpeg(), first['id'], 'CORRECTION')
        self.assertEqual(uploaded.status_code, 201, uploaded.content)
        file_id = EvidenceFile.objects.get(pk=uploaded.json()['data']['id']).pk
        birth = Parto.objects.get(pk=first['id'])
        validate_evidence(self.owner, birth, [file_id])
        self.assertEqual(self.estados(first), ['EVIDENCE_PENDING'])
        with self.assertRaises(ValidationError):
            validate_evidence(self.owner, Parto(pk=uuid4(), ranch=self.ranch), [file_id])

    def test_sale_attachment_is_bound_to_the_named_animal_and_does_not_complete_its_photo(self):
        from rest_framework.exceptions import ValidationError
        from apps.storage.services import evidence_by_animal

        animal, other = self.compra(), self.compra()
        uploaded = self.subir(jpeg(), animal['id'], 'SALE')
        self.assertEqual(uploaded.status_code, 201, uploaded.content)
        file_id = EvidenceFile.objects.get(pk=uploaded.json()['data']['id']).pk
        grouped = evidence_by_animal(self.ranch.pk, [file_id], ['SALE'], [animal['id'], other['id']])
        self.assertEqual({str(pk): [file.pk for file in files] for pk, files in grouped.items()}, {animal['id']: [file_id]})
        self.assertFalse(Animal.objects.get(pk=animal['id']).evidence.exists())
        with self.assertRaises(ValidationError):
            evidence_by_animal(self.ranch.pk, [file_id], ['SALE'], [other['id']])

    def test_sustitucion_versiona_solo_el_vinculo_y_reintenta_sin_duplicar(self):
        parto = self.parto(crias=1)
        foto = self.subir(jpeg(), parto['id']).json()['data']
        anterior = EvidenceLink.objects.get(file_id=foto['id'])
        archivo = anterior.file
        file_id, operation_id = uuid4(), uuid4()
        cambio = {'replaces_file_id': foto['id'], 'base_version': str(anterior.version), 'motivo': 'La foto inicial perdió claridad'}

        _, _, cliente_captura = self.miembro(['birth.attach_evidence'])
        sin_editar = self.subir(png(), parto['id'], file_id=file_id, operation_id=operation_id,
                                extra=cambio, client=cliente_captura)
        self.assertEqual(sin_editar.status_code, 403, sin_editar.content)
        self.assertFalse(EvidenceFile.objects.filter(pk=file_id).exists())

        otra_ficha = self.compra()
        otra_foto = self.subir(jpeg(), otra_ficha['id'], 'PURCHASE').json()['data']
        otra_referencia = self.subir(png(), parto['id'], extra={**cambio, 'replaces_file_id': otra_foto['id']})
        self.assertEqual(otra_referencia.status_code, 404, otra_referencia.content)

        AlmacenMemoria.fallos_al_guardar = 1
        falla = self.subir(png(), parto['id'], file_id=file_id, operation_id=operation_id, extra=cambio)
        self.assertEqual(falla.status_code, 503, falla.content)
        anterior.refresh_from_db()
        self.assertIsNone(anterior.unlinked_at)

        primera = self.subir(png(), parto['id'], file_id=file_id, operation_id=operation_id, extra=cambio)
        repetida = self.subir(png(), parto['id'], file_id=file_id, operation_id=operation_id, extra=cambio)
        self.assertEqual((primera.status_code, repetida.status_code), (201, 201), primera.content)
        self.assertEqual(primera.json()['meta']['receipt'], repetida.json()['meta']['receipt'])
        anterior.refresh_from_db()
        archivo.refresh_from_db()
        self.assertIsNotNone(anterior.unlinked_at)
        self.assertEqual(anterior.version, 2)
        self.assertEqual(archivo.status, 'AVAILABLE')
        self.assertIn(archivo.object_key, AlmacenMemoria.objetos)
        vigente = EvidenceLink.objects.get(birth_id=parto['id'], unlinked_at__isnull=True)
        self.assertEqual((vigente.file_id, vigente.replaces_link_id), (file_id, anterior.pk))
        self.assertEqual(list(Animal.objects.get(pk=parto['crias'][0]['id']).evidence.values_list('pk', flat=True)), [file_id])

        obsoleta = self.subir(jpeg(), parto['id'], extra=cambio)
        self.assertEqual(obsoleta.status_code, 409, obsoleta.content)
        self.assertEqual(obsoleta.json()['error']['code'], 'VERSION_CONFLICT')

    def test_acuse_propio_resuelve_el_parto_con_permiso_vigente(self):
        parto = self.parto(crias=1)
        operation = Operacion.objects.get(author=self.owner, kind='BIRTH_CREATE', resource_id=parto['id'])
        _, _, otro_cliente = self.miembro(['birth.attach_evidence'])

        ajeno = self.subir(jpeg(), operation.operation_id, client=otro_cliente)
        self.assertEqual(ajeno.status_code, 404, ajeno.content)

        propio = self.subir(jpeg(), operation.operation_id)
        self.assertEqual(propio.status_code, 201, propio.content)
        self.assertEqual(str(EvidenceLink.objects.get().birth_id), parto['id'])

    def test_a12_foto_de_parto_fallida_deja_las_mismas_fichas_y_agregarla_no_duplica(self):
        parto = self.parto(crias=2)
        self.assertEqual(self.estados(parto), ['EVIDENCE_PENDING', 'EVIDENCE_PENDING'])
        animales, partos = Animal.objects.count(), Parto.objects.count()
        versiones = dict(Animal.objects.values_list('pk', 'version'))
        foto, file_id, operation_id = jpeg(), uuid4(), uuid4()

        AlmacenMemoria.fallos_al_guardar = 1
        fallo = self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id)
        self.assertEqual(fallo.status_code, 503, fallo.content)
        self.assertEqual(fallo.json()['error']['code'], 'SERVICE_UNAVAILABLE')
        self.assertEqual(fallo['Retry-After'], '30')
        # El fallo del archivo no tocó el registro: mismas fichas, mismo estado, misma versión.
        self.assertEqual(self.estados(parto), ['EVIDENCE_PENDING', 'EVIDENCE_PENDING'])
        self.assertEqual((Animal.objects.count(), Parto.objects.count()), (animales, partos))
        self.assertEqual(dict(Animal.objects.values_list('pk', 'version')), versiones)
        self.assertEqual(EvidenceFile.objects.get(pk=file_id).status, 'UPLOADING')
        self.assertFalse(EvidenceLink.objects.exists())
        self.assertFalse(Operacion.objects.filter(operation_id=operation_id).exists())
        self.assertEqual(self.client.get(f'{RUTA_ARCHIVOS}{file_id}/').json()['data']['status'], 'UPLOADING')

        exito = self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id)
        self.assertEqual(exito.status_code, 201, exito.content)
        data = exito.json()['data']
        archivo = EvidenceFile.objects.get(pk=file_id)
        guardado = AlmacenMemoria.objetos[archivo.object_key]['data']
        self.assertEqual(data, {'id': str(file_id), 'status': 'AVAILABLE', 'content_type': 'image/jpeg',
                                'size_bytes': len(guardado), 'sha256': huella(guardado), 'version': 1})
        self.assertEqual(self.estados(parto), ['COMPLETE', 'COMPLETE'])
        self.assertEqual((Animal.objects.count(), Parto.objects.count()), (animales, partos))
        vinculo = EvidenceLink.objects.get()
        self.assertEqual((vinculo.file_id, str(vinculo.birth_id), vinculo.animal_id), (file_id, parto['id'], None))
        for cria in parto['crias']:
            animal = Animal.objects.get(pk=cria['id'])
            self.assertEqual(list(animal.evidence.values_list('pk', flat=True)), [file_id])
            self.assertEqual(animal.version, versiones[animal.pk] + 1)

        # Repetir la misma operación devuelve lo mismo y no adjunta otra foto.
        repetida = self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id)
        self.assertEqual((repetida.status_code, repetida.json()['data']), (201, data))
        self.assertEqual((EvidenceFile.objects.count(), EvidenceLink.objects.count()), (1, 1))
        self.assertEqual(AlmacenMemoria.escrituras, 1)
        self.assertEqual(Operacion.objects.filter(operation_id=operation_id, kind='FILE_UPLOAD', status='CONFIRMED').count(), 1)

        eventos = Auditoria.objects.filter(operation__operation_id=operation_id)
        self.assertEqual(eventos.filter(resource_type='EvidenceFile', resource_id=file_id, action='CREATE').count(), 1)
        self.assertEqual(eventos.filter(resource_type='Parto', action='LINK_EVIDENCE').count(), 1)
        fichas = eventos.filter(resource_type='Animal', action='LINK_EVIDENCE')
        self.assertEqual(fichas.count(), 2)
        self.assertIn({'field': 'estado_registro', 'before': 'EVIDENCE_PENDING', 'after': 'COMPLETE'}, fichas[0].changes)
        self.assertNotIn(archivo.object_key, str(list(eventos.values_list('changes', flat=True))))

    def test_bytes_guardados_con_respuesta_perdida_se_retoman_sin_sobrescribir(self):
        parto = self.parto(crias=1)
        foto, file_id, operation_id = png(), uuid4(), uuid4()
        AlmacenMemoria.perder_respuesta = True
        self.assertEqual(self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id).status_code, 503)
        archivo = EvidenceFile.objects.get(pk=file_id)
        self.assertEqual(archivo.status, 'UPLOADING')
        primera = dict(AlmacenMemoria.objetos[archivo.object_key])

        self.assertEqual(self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id).status_code, 201)
        self.assertEqual(AlmacenMemoria.escrituras, 1)
        self.assertEqual(AlmacenMemoria.objetos[archivo.object_key], primera)
        archivo.refresh_from_db()
        self.assertEqual((archivo.status, archivo.object_version), ('AVAILABLE', primera['version_id']))
        self.assertEqual(EvidenceLink.objects.count(), 1)

    def test_purga_retira_solo_bytes_de_cargas_abandonadas_del_mismo_archivo(self):
        parto = self.parto(crias=1)
        vencido, reciente, ajeno = uuid4(), uuid4(), uuid4()
        for file_id in (vencido, reciente, ajeno):
            AlmacenMemoria.perder_respuesta = True
            respuesta = self.subir(jpeg(), parto['id'], file_id=file_id)
            self.assertEqual(respuesta.status_code, 503, respuesta.content)
        EvidenceFile.objects.filter(pk__in=(vencido, ajeno)).update(updated_at=timezone.now() - timedelta(hours=25))
        claves = dict(EvidenceFile.objects.values_list('pk', 'object_key'))
        AlmacenMemoria.objetos[claves[ajeno]]['input_sha256'] = '0' * 64

        with self.assertRaisesMessage(CommandError, 'Cargas no comprobadas y conservadas: 1.'):
            call_command('purge_evidence_orphans', stdout=StringIO())

        self.assertEqual(set(AlmacenMemoria.objetos), {claves[reciente], claves[ajeno]})
        archivo = EvidenceFile.objects.get(pk=vencido)
        self.assertEqual((archivo.status, archivo.rejection_reason), ('REJECTED', 'UPLOAD_EXPIRED'))
        self.assertEqual(self.estados(parto), ['EVIDENCE_PENDING'])

    def test_fallo_al_confirmar_en_base_deja_carga_recuperable(self):
        parto = self.parto(crias=1)
        foto, file_id, operation_id = jpeg(), uuid4(), uuid4()
        self.client.raise_request_exception = False
        with patch('apps.storage.services._vincular', side_effect=RuntimeError('fallo simulado de base')),                 self.assertLogs('apps.core.exceptions', level='ERROR'):
            self.assertEqual(self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id).status_code, 500)
        archivo = EvidenceFile.objects.get(pk=file_id)
        self.assertEqual((archivo.status, archivo.stored_sha256), ('UPLOADING', ''))
        self.assertIn(archivo.object_key, AlmacenMemoria.objetos)
        self.assertEqual(self.estados(parto), ['EVIDENCE_PENDING'])
        self.assertFalse(Operacion.objects.filter(operation_id=operation_id).exists())

        self.assertEqual(self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id).status_code, 201)
        self.assertEqual((AlmacenMemoria.escrituras, EvidenceLink.objects.count()), (1, 1))
        self.assertEqual(self.estados(parto), ['COMPLETE'])

    def test_objeto_previo_de_otra_entrada_no_se_adopta_ni_se_sobrescribe(self):
        parto = self.parto(crias=1)
        foto, file_id, operation_id = jpeg(), uuid4(), uuid4()
        AlmacenMemoria.fallos_al_guardar = 1
        self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id)
        clave = EvidenceFile.objects.get(pk=file_id).object_key
        ajeno = {'data': b'bytes que no son de esta carga', 'content_type': 'image/jpeg',
                 'input_sha256': 'f' * 64, 'version_id': 'v-ajena'}
        AlmacenMemoria.objetos[clave] = dict(ajeno)
        with self.assertLogs('apps.storage.services', level='ERROR'):
            respuesta = self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id)
        self.assertEqual(respuesta.status_code, 503)
        self.assertEqual(AlmacenMemoria.objetos[clave], ajeno)
        self.assertEqual(EvidenceFile.objects.get(pk=file_id).status, 'UPLOADING')
        self.assertEqual(self.estados(parto), ['EVIDENCE_PENDING'])

    def test_fallo_tecnico_al_procesar_no_es_un_rechazo_durable(self):
        parto = self.parto(crias=1)
        foto, file_id, operation_id = jpeg(), uuid4(), uuid4()
        self.client.raise_request_exception = False
        for objetivo, error in [('apps.storage.images._escribir', OSError('disco de trabajo lleno')),
                                ('apps.storage.images._decodificar', MemoryError())]:
            with self.subTest(objetivo), patch(objetivo, side_effect=error), \
                    self.assertLogs('apps.core.exceptions', level='ERROR'):
                respuesta = self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id)
                self.assertEqual(respuesta.status_code, 500)
                self.assertFalse(EvidenceFile.objects.filter(pk=file_id).exists())
                self.assertFalse(Operacion.objects.filter(operation_id=operation_id).exists())
        # La misma identidad sigue sirviendo: el archivo nunca se marcó rechazado.
        self.assertEqual(self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id).status_code, 201)

    def test_a12_compra_pendiente_de_evidencia_se_completa_sobre_la_misma_ficha(self):
        animal = self.compra()
        # Solo falta la foto: Pendiente de evidencia (MODELO_DE_DATOS, «Calidad y faltantes simultáneos»; API-016).
        self.assertEqual(animal['estado_registro'], 'EVIDENCE_PENDING')
        pendiente = Faltante.objects.get(animal_id=animal['id'], field='evidence_ids')
        self.assertEqual(pendiente.status, 'PENDING')
        animales, estancias = Animal.objects.count(), EstanciaAnimal.objects.count()

        respuesta = self.subir(webp(), animal['id'], 'PURCHASE', nombre='compra.webp', tipo='image/webp')
        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        self.assertEqual(respuesta.json()['data']['content_type'], 'image/webp')
        pendiente.refresh_from_db()
        self.assertEqual(pendiente.status, 'RESOLVED')
        self.assertIsNotNone(pendiente.resolved_at)
        ficha = self.client.get(f'{self.root}/animals/{animal["id"]}/').json()['data']
        self.assertEqual((ficha['estado_registro'], ficha['version']), ('COMPLETE', animal['version'] + 1))
        self.assertEqual((Animal.objects.count(), EstanciaAnimal.objects.count()), (animales, estancias))
        vinculo = EvidenceLink.objects.get()
        self.assertEqual((str(vinculo.animal_id), vinculo.birth_id, vinculo.purpose), (animal['id'], None, 'PURCHASE'))

    def test_evidencia_no_fuerza_ficha_completa_con_otros_faltantes(self):
        animal = self.compra(sin=('evidence_ids', 'peso_actual_kg'))
        self.assertEqual(self.subir(jpeg(), animal['id'], 'PURCHASE').status_code, 201)
        self.assertEqual(Animal.objects.get(pk=animal['id']).registry_status, 'PROVISIONAL')
        self.assertEqual(
            dict(Faltante.objects.filter(animal_id=animal['id']).values_list('field', 'status')),
            {'evidence_ids': 'RESOLVED', 'peso_actual_kg': 'PENDING'},
        )

    def test_parto_con_peso_faltante_sigue_provisional_aunque_llegue_la_foto(self):
        parto = self.parto(crias=1, peso_nacimiento_kg=None, faltantes=[{
            'field': 'peso_nacimiento_kg', 'motivo': 'Báscula no disponible en el corral',
            'responsable_id': str(self.owner.public_id)}])
        self.assertEqual(self.estados(parto), ['PROVISIONAL'])
        self.assertEqual(self.subir(jpeg(), parto['id']).status_code, 201)
        self.assertEqual(self.estados(parto), ['PROVISIONAL'])
        self.assertEqual(Animal.objects.get(pk=parto['crias'][0]['id']).evidence.count(), 1)

    def test_foto_de_ficha_no_sustituye_la_evidencia_del_parto(self):
        parto = self.parto(crias=1)
        cria = parto['crias'][0]['id']
        self.assertEqual(self.subir(jpeg(), cria, 'ANIMAL').status_code, 201)
        self.assertEqual(self.estados(parto), ['EVIDENCE_PENDING'])
        self.assertEqual(self.subir(png(), parto['id'], 'BIRTH').status_code, 201)
        self.assertEqual(self.estados(parto), ['COMPLETE'])
        self.assertEqual(Animal.objects.get(pk=cria).evidence.count(), 2)

    def test_archivo_disponible_sirve_como_evidence_ids_de_otra_alta(self):
        primera = self.compra()
        archivo = self.subir(jpeg(), primera['id'], 'PURCHASE').json()['data']
        segunda = self.compra(sin=(), evidence_ids=[archivo['id']])
        self.assertEqual(segunda['estado_registro'], 'COMPLETE')
        en_carga = uuid4()
        AlmacenMemoria.fallos_al_guardar = 1
        self.subir(png(), primera['id'], 'PURCHASE', file_id=en_carga)
        hoy = ranch_today(self.ranch).isoformat()
        rechazo = self.client.post(f'{self.root}/animals/', {
            'operation_id': str(uuid4()), 'folio': 'COMPRA-PEND', 'sexo': 'FEMALE', 'raza_codigo': 'PELIBUEY',
            'color_codigo': 'BLANCO', 'fecha_ingreso': hoy, 'propietario_id': str(self.owner.public_id),
            'motivo_ingreso': 'PURCHASE', 'fecha_nacimiento': '2024-01-01', 'peso_actual_kg': 30,
            'fecha_peso': hoy, 'evidence_ids': [str(en_carga)]}, format='json')
        self.assertEqual(rechazo.status_code, 400, rechazo.content)

    def test_parto_anulado_no_admite_evidencia(self):
        parto = self.parto(crias=1)
        Parto.objects.filter(pk=parto['id']).update(status='ANNULLED')
        respuesta = self.subir(jpeg(), parto['id'])
        self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (409, 'STATE_CONFLICT'))
        self.assertFalse(EvidenceFile.objects.exists())

    def test_repetir_una_carga_confirmada_devuelve_su_acuse_aunque_el_parto_se_anule_despues(self):
        parto = self.parto(crias=1)
        foto, file_id, operation_id = jpeg(), uuid4(), uuid4()
        primera = self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id)
        Parto.objects.filter(pk=parto['id']).update(status='ANNULLED')
        repetida = self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id)
        self.assertEqual((repetida.status_code, repetida.json()['data']), (201, primera.json()['data']))
        self.assertEqual(self.subir(png(), parto['id']).status_code, 409)


@override_settings(EVIDENCE_STORAGE_BACKEND=almacen_memoria.RUTA)
class ContenidoYLimitesTests(Escenario, TestCase):
    def setUp(self):
        self.preparar()
        self.parto_qa = self.parto(crias=1)

    def test_limite_exacto_de_5_mb(self):
        justo = png_de(MAX_IMAGE_BYTES)
        self.assertEqual(len(justo), 5_000_000)
        aceptado = self.subir(justo, self.parto_qa['id'], nombre='limite.png', tipo='image/png')
        self.assertEqual(aceptado.status_code, 201, aceptado.content)

        excedido, file_id, operation_id = png_de(MAX_IMAGE_BYTES + 1), uuid4(), uuid4()
        respuesta = self.subir(excedido, self.parto_qa['id'], file_id=file_id, operation_id=operation_id)
        self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (413, 'PAYLOAD_TOO_LARGE'))
        # El tamaño se rechaza sin acuse ni registro: la identidad no se consume.
        self.assertFalse(EvidenceFile.objects.filter(pk=file_id).exists())
        self.assertFalse(Operacion.objects.filter(operation_id=operation_id).exists())

        enorme = self.subir(png_de(MAX_IMAGE_BYTES + 200_000), self.parto_qa['id'])
        self.assertEqual((enorme.status_code, enorme.json()['error']['code']), (413, 'PAYLOAD_TOO_LARGE'))
        self.assertEqual(EvidenceFile.objects.count(), 1)

    def test_tipo_falso_se_rechaza_por_contenido_y_el_rechazo_es_durable(self):
        casos = {
            'gif': b'GIF89a' + b'\0' * 64,
            'svg': b'<svg xmlns="http://www.w3.org/2000/svg"><script>alert(1)</script></svg>',
            'html': b'<!doctype html><html><body>foto</body></html>', 'exe': b'MZ' + b'\x90' * 80,
            'texto': b'esto no es una imagen',
        }
        for nombre, contenido in casos.items():
            with self.subTest(nombre):
                file_id, operation_id = uuid4(), uuid4()
                respuesta = self.subir(contenido, self.parto_qa['id'], file_id=file_id, operation_id=operation_id)
                self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (415, 'UNSUPPORTED_MEDIA_TYPE'))
                archivo = EvidenceFile.objects.get(pk=file_id)
                self.assertEqual((archivo.status, archivo.rejection_reason), ('REJECTED', 'UNSUPPORTED_TYPE'))
                acuse = Operacion.objects.get(operation_id=operation_id)
                self.assertEqual((acuse.status, acuse.safe_error), ('REJECTED', {
                    'code': 'UNSUPPORTED_MEDIA_TYPE', 'message': respuesta.json()['error']['message'],
                    'details': [], 'reason': 'UNSUPPORTED_TYPE'}))
                repetida = self.subir(contenido, self.parto_qa['id'], file_id=file_id, operation_id=operation_id)
                self.assertEqual((repetida.status_code, repetida.json()['error']), (415, respuesta.json()['error']))
                # Otra operación con la misma carga rechazada recibe el mismo resultado y su propio acuse.
                otra = uuid4()
                self.assertEqual(self.subir(contenido, self.parto_qa['id'], file_id=file_id, operation_id=otra).status_code, 415)
                self.assertEqual(Operacion.objects.get(operation_id=otra).status, 'REJECTED')
                self.assertEqual(self.client.post(f'{RUTA_ARCHIVOS}{file_id}/download/', {}, format='json').status_code, 409)
        # Corregir los bytes exige otra identidad: el mismo file_id con otro contenido es conflicto.
        corregida = self.subir(jpeg(), self.parto_qa['id'], file_id=file_id)
        self.assertEqual((corregida.status_code, corregida.json()['error']['code']), (409, 'IDEMPOTENCY_CONFLICT'))
        self.assertEqual(self.subir(jpeg(), self.parto_qa['id']).status_code, 201)
        self.assertEqual(self.estados(self.parto_qa), ['COMPLETE'])
        self.assertEqual(AlmacenMemoria.escrituras, 1)

    def test_contenido_ilegible_es_validacion_y_no_toca_el_almacen(self):
        completo = jpeg(size=(320, 240))
        casos = {'jpeg truncado': completo[:len(completo) // 2], 'firma sin imagen': b'\xff\xd8\xff\xe0' + b'\0' * 200,
                 'png truncado': png(size=(200, 200))[:60],
                 'pdf truncado': b'%PDF-1.7\n1 0 obj\n<<>>\nendobj\n'}
        for nombre, contenido in casos.items():
            with self.subTest(nombre):
                file_id = uuid4()
                respuesta = self.subir(contenido, self.parto_qa['id'], file_id=file_id)
                error = respuesta.json()['error']
                self.assertEqual((respuesta.status_code, error['code']), (400, 'VALIDATION_ERROR'))
                self.assertEqual([(d['field'], d['code']) for d in error['details']], [('file', 'INVALID_FORMAT')])
                self.assertEqual(EvidenceFile.objects.get(pk=file_id).rejection_reason, 'UNREADABLE_CONTENT')
        self.assertEqual((AlmacenMemoria.escrituras, AlmacenMemoria.objetos), (0, {}))
        self.assertEqual(self.estados(self.parto_qa), ['EVIDENCE_PENDING'])

    def test_huella_incorrecta(self):
        file_id = uuid4()
        respuesta = self.subir(jpeg(), self.parto_qa['id'], file_id=file_id, sha256='0' * 64)
        error = respuesta.json()['error']
        self.assertEqual((respuesta.status_code, error['code']), (400, 'VALIDATION_ERROR'))
        self.assertEqual([(d['field'], d['code']) for d in error['details']], [('sha256', 'INVALID_VALUE')])
        self.assertEqual(EvidenceFile.objects.get(pk=file_id).rejection_reason, 'HASH_MISMATCH')
        self.assertEqual(Operacion.objects.get(resource_id=file_id).safe_error, {
            'code': 'VALIDATION_ERROR', 'message': error['message'], 'details': error['details'], 'reason': 'HASH_MISMATCH'})
        self.assertEqual(AlmacenMemoria.escrituras, 0)

    def test_dimensiones_excesivas_se_rechazan_con_el_limite_de_la_biblioteca(self):
        file_id = uuid4()
        with patch.object(Image, 'MAX_IMAGE_PIXELS', 100), warnings.catch_warnings():
            warnings.simplefilter('ignore', Image.DecompressionBombWarning)  # Solo silencia la salida de la prueba.
            respuesta = self.subir(png(size=(12, 12)), self.parto_qa['id'], file_id=file_id)
        error = respuesta.json()['error']
        self.assertEqual((respuesta.status_code, error['code']), (400, 'VALIDATION_ERROR'))
        self.assertEqual([(d['field'], d['code']) for d in error['details']], [('file', 'OUT_OF_RANGE')])
        self.assertEqual(EvidenceFile.objects.get(pk=file_id).rejection_reason, 'EXCESSIVE_DIMENSIONS')

    def test_se_elimina_la_ubicacion_y_se_conservan_dos_huellas(self):
        original = jpeg(size=(80, 40), exif=exif_con_ubicacion(orientacion=6))
        entrada = Image.open(BytesIO(original))
        self.assertTrue(entrada.getexif().get_ifd(0x8825))  # La imagen de prueba sí trae GPS.
        self.assertIn(MARCA_UBICACION.encode(), original)
        respuesta = self.subir(original, self.parto_qa['id'])
        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        archivo = EvidenceFile.objects.get(pk=respuesta.json()['data']['id'])
        guardado = AlmacenMemoria.objetos[archivo.object_key]['data']
        salida = Image.open(BytesIO(guardado))
        self.assertEqual(salida.format, 'JPEG')
        self.assertFalse(dict(salida.getexif()))
        self.assertFalse(salida.getexif().get_ifd(0x8825))
        self.assertNotIn(MARCA_UBICACION.encode(), guardado)
        self.assertNotIn(b'Exif', guardado)
        self.assertEqual(salida.size, (40, 80))  # La orientación se aplicó a los píxeles antes de quitar EXIF.
        self.assertEqual((archivo.input_sha256, archivo.stored_sha256), (huella(original), huella(guardado)))
        self.assertNotEqual(archivo.input_sha256, archivo.stored_sha256)
        self.assertEqual((archivo.input_size_bytes, archivo.size_bytes), (len(original), len(guardado)))
        self.assertEqual(AlmacenMemoria.objetos[archivo.object_key]['input_sha256'], huella(original))

    def test_tipo_declarado_no_decide_y_el_nombre_no_llega_a_la_clave(self):
        respuesta = self.subir(png(), self.parto_qa['id'], nombre='../../etc/passwd.jpg', tipo='image/jpeg')
        self.assertEqual(respuesta.status_code, 201, respuesta.content)
        self.assertEqual(respuesta.json()['data']['content_type'], 'image/png')
        archivo = EvidenceFile.objects.get()
        self.assertRegex(archivo.object_key, rf'^evidencias/{archivo.pk}/[0-9a-f]{{32}}$')
        self.assertNotIn('passwd', archivo.object_key)
        self.assertNotIn(str(self.ranch.pk), archivo.object_key)  # El enlace temporal no revela el rancho.
        self.assertNotIn(archivo.object_key, respuesta.content.decode())

    def test_misma_identidad_y_contenido_no_crea_otro_archivo_y_otra_huella_es_conflicto(self):
        foto, file_id, operation_id = jpeg(), uuid4(), uuid4()
        primera = self.subir(foto, self.parto_qa['id'], file_id=file_id, operation_id=operation_id)
        self.assertEqual(primera.status_code, 201)
        otra_operacion = self.subir(foto, self.parto_qa['id'], file_id=file_id)
        self.assertEqual((otra_operacion.status_code, otra_operacion.json()['data']), (201, primera.json()['data']))
        self.assertEqual((EvidenceFile.objects.count(), EvidenceLink.objects.count(), AlmacenMemoria.escrituras), (1, 1, 1))
        self.assertEqual(Auditoria.objects.filter(resource_type='EvidenceFile').count(), 1)
        conflictos = {
            'mismo file_id, otros bytes': self.subir(png(), self.parto_qa['id'], file_id=file_id),
            'misma operación, otro archivo': self.subir(foto, self.parto_qa['id'], operation_id=operation_id),
            'mismo file_id, otro registro': self.subir(
                foto, self.parto(crias=1, madre=crear_madre(self.owner, self.ranch, folio='MADRE-3'))['id'], file_id=file_id),
            'mismo file_id, otro propósito': self.subir(foto, self.madre.pk, 'ANIMAL', file_id=file_id),
        }
        for nombre, respuesta in conflictos.items():
            with self.subTest(nombre):
                self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (409, 'IDEMPOTENCY_CONFLICT'))
        self.assertEqual((EvidenceFile.objects.count(), EvidenceLink.objects.count()), (1, 1))

    def test_peticion_estricta(self):
        foto, parto = jpeg(), self.parto_qa['id']
        casos = {
            'campo desconocido': self.subir(foto, parto, extra={'object_key': 'evidencias/otro'}),
            'propósito no admitido': self.subir(foto, parto, 'OFFER'),
            'file_id que no es v4': self.subir(foto, parto, file_id=UUID(int=7)),
            'huella en mayúsculas': self.subir(foto, parto, sha256=huella(foto).upper()),
            'archivo vacío': self.subir(b'', parto),
            'sin archivo': self.client.post(RUTA_ARCHIVOS, {
                'file_id': str(uuid4()), 'operation_id': str(uuid4()), 'resource_id': parto, 'purpose': 'BIRTH',
                'sha256': huella(foto)}, format='multipart'),
            'campo repetido': self.client.post(RUTA_ARCHIVOS, {
                'file_id': str(uuid4()), 'operation_id': str(uuid4()), 'resource_id': parto, 'sha256': huella(foto),
                'purpose': ['BIRTH', 'ANIMAL'], 'file': SimpleUploadedFile('foto.jpg', foto)}, format='multipart'),
        }
        for nombre, respuesta in casos.items():
            with self.subTest(nombre):
                self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (400, 'VALIDATION_ERROR'), respuesta.content)
        como_json = self.client.post(RUTA_ARCHIVOS, {'file_id': str(uuid4())}, format='json')
        self.assertEqual((como_json.status_code, como_json.json()['error']['code']), (415, 'UNSUPPORTED_MEDIA_TYPE'))
        self.assertEqual(self.client.get(RUTA_ARCHIVOS).status_code, 405)
        self.assertEqual(self.client.get(f'{RUTA_ARCHIVOS}{UUID(int=7)}/').status_code, 404)
        self.assertEqual(APIClient().post(RUTA_ARCHIVOS, {}, format='multipart').status_code, 401)
        self.assertFalse(EvidenceFile.objects.exists())

    def test_bucket_sin_versionado_no_confirma_la_evidencia(self):
        AlmacenMemoria.sin_versionado = True
        with self.assertLogs('apps.storage.services', level='ERROR'):
            respuesta = self.subir(jpeg(), self.parto_qa['id'])
        self.assertEqual(respuesta.status_code, 503)
        self.assertEqual(EvidenceFile.objects.get().status, 'UPLOADING')
        self.assertEqual(self.estados(self.parto_qa), ['EVIDENCE_PENDING'])


@override_settings(EVIDENCE_STORAGE_BACKEND=almacen_memoria.RUTA)
class AccesoPorAmbitoTests(Escenario, TestCase):
    def setUp(self):
        self.preparar()
        self.parto_qa = self.parto(crias=1)
        self.file_id = self.subir(jpeg(), self.parto_qa['id']).json()['data']['id']
        self.detalle = f'{RUTA_ARCHIVOS}{self.file_id}/'
        self.descarga = f'{self.detalle}download/'

    def test_enlace_temporal_de_300_segundos_a_la_version_confirmada(self):
        antes = timezone.now()
        respuesta = self.client.post(self.descarga, {}, format='json')
        self.assertEqual(respuesta.status_code, 200, respuesta.content)
        data = respuesta.json()['data']
        self.assertEqual(set(data), {'url', 'expires_at', 'file_id', 'version'})
        self.assertEqual((data['file_id'], data['version']), (self.file_id, 1))
        vence = datetime.fromisoformat(data['expires_at'].replace('Z', '+00:00'))
        self.assertTrue(data['expires_at'].endswith('Z'))
        self.assertLessEqual(vence - antes, timedelta(seconds=301))
        self.assertGreater(vence - antes, timedelta(seconds=295))
        self.assertEqual(respuesta['Cache-Control'], 'no-store')
        archivo = EvidenceFile.objects.get(pk=self.file_id)
        self.assertEqual(AlmacenMemoria.enlaces, [{'key': archivo.object_key, 'version_id': archivo.object_version, 'ttl_seconds': 300}])
        # Pedir el enlace no muta la ficha ni el archivo.
        self.assertEqual(EvidenceFile.objects.get(pk=self.file_id).version, 1)
        self.assertEqual(self.client.post(self.descarga, {'base_version': 1}, format='json').status_code, 400)

    def test_consulta_devuelve_el_tipo_publico_sin_ubicacion(self):
        respuesta = self.client.get(self.detalle)
        self.assertEqual(respuesta.status_code, 200)
        self.assertEqual(set(respuesta.json()['data']), {'id', 'status', 'content_type', 'size_bytes', 'sha256', 'version'})
        archivo = EvidenceFile.objects.get(pk=self.file_id)
        for secreto in (archivo.object_key, archivo.object_version, 'evidencias/', 'url'):
            self.assertNotIn(secreto, respuesta.content.decode())

    def test_otro_rancho_recibe_el_mismo_404_que_un_archivo_inexistente(self):
        ajeno, rancho_b = crear_rancho('Rancho B QA')
        cliente_b = cliente_de(ajeno)
        inexistente = uuid4()

        def error(respuesta):
            self.assertEqual(respuesta.status_code, 404, respuesta.content)
            return respuesta.json()['error']

        self.assertEqual(error(cliente_b.get(self.detalle)), error(cliente_b.get(f'{RUTA_ARCHIVOS}{inexistente}/')))
        self.assertEqual(
            error(cliente_b.post(self.descarga, {}, format='json')),
            error(cliente_b.post(f'{RUTA_ARCHIVOS}{inexistente}/download/', {}, format='json')),
        )
        # Adjuntar a un registro ajeno responde igual que a uno inexistente y no deja rastro.
        ajena = self.subir(jpeg(), self.parto_qa['id'], client=cliente_b)
        fantasma = self.subir(jpeg(), uuid4(), client=cliente_b)
        self.assertEqual(error(ajena), error(fantasma))
        cria = self.parto_qa['crias'][0]['id']
        self.assertEqual(self.subir(jpeg(), cria, 'ANIMAL', client=cliente_b).status_code, 404)
        self.assertEqual((EvidenceFile.objects.count(), EvidenceLink.objects.count()), (1, 1))
        self.assertEqual(AlmacenMemoria.enlaces, [])
        # Un archivo ajeno tampoco sirve como evidencia de un alta propia.
        madre_b = crear_madre(ajeno, rancho_b, folio='MADRE-B')
        parto_b = self.parto(crias=1, client=cliente_b, madre=madre_b, ranch=rancho_b, owner=ajeno)
        reutilizado = self.subir(jpeg(), parto_b['id'], client=cliente_b, file_id=self.file_id)
        self.assertEqual(reutilizado.status_code, 409)
        self.assertEqual(EvidenceFile.objects.get(pk=self.file_id).ranch_id, self.ranch.pk)

    def test_permiso_del_registro_decide_y_su_retiro_impide_nuevos_enlaces(self):
        _, vinculo, lector = self.miembro(['ranch.read', 'animal.read', 'birth.read'])
        self.assertEqual(lector.get(self.detalle).status_code, 200)
        self.assertEqual(lector.post(self.descarga, {}, format='json').status_code, 200)
        # Leer no permite adjuntar.
        self.assertEqual(self.subir(jpeg(), self.parto_qa['id'], client=lector).status_code, 403)
        _, _, sin_partos = self.miembro(['ranch.read', 'animal.read'])
        self.assertEqual(sin_partos.get(self.detalle).status_code, 403)
        self.assertEqual(sin_partos.post(self.descarga, {}, format='json').status_code, 403)

        vinculo.status, vinculo.valid_until = 'REVOKED', timezone.now()
        vinculo.revocation_reason = 'Retiro de acceso de prueba'
        vinculo.save()
        self.assertEqual(lector.get(self.detalle).status_code, 404)
        self.assertEqual(lector.post(self.descarga, {}, format='json').status_code, 404)
        self.assertEqual(len(AlmacenMemoria.enlaces), 1)

    def test_trabajador_con_permiso_adjunta_y_solo_el_autor_ve_una_carga_en_curso(self):
        _, _, trabajador = self.miembro(['ranch.read', 'birth.read', 'birth.attach_evidence'])
        otro_parto = self.parto(crias=1, madre=crear_madre(self.owner, self.ranch, folio='MADRE-2'))
        file_id = uuid4()
        AlmacenMemoria.fallos_al_guardar = 1
        self.assertEqual(self.subir(jpeg(), otro_parto['id'], client=trabajador, file_id=file_id).status_code, 503)
        en_curso = f'{RUTA_ARCHIVOS}{file_id}/'
        self.assertEqual(trabajador.get(en_curso).json()['data']['status'], 'UPLOADING')
        self.assertEqual(self.client.get(en_curso).status_code, 404)
        self.assertEqual(trabajador.post(f'{en_curso}download/', {}, format='json').status_code, 409)
        # La compra exige el permiso de captura de animales, que este trabajador no tiene.
        self.assertEqual(self.subir(jpeg(), self.madre.pk, 'ANIMAL', client=trabajador).status_code, 403)

    def test_evidencia_de_ficha_sigue_al_registro_en_su_rancho(self):
        compra = self.compra()
        file_id = self.subir(jpeg(), compra['id'], 'PURCHASE').json()['data']['id']
        detalle = f'{RUTA_ARCHIVOS}{file_id}/'
        self.assertEqual(self.client.get(detalle).status_code, 200)
        # Traslado: la estancia de origen se cierra y el animal abre otra en el rancho B.
        destino_owner, rancho_b = crear_rancho('Rancho destino QA')
        hoy = ranch_today(self.ranch)
        EstanciaAnimal.objects.filter(animal_id=compra['id']).update(status='CLOSED', exit_date=hoy)
        EstanciaAnimal.objects.create(animal_id=compra['id'], ranch=rancho_b, custodian=destino_owner,
                                      entry_date=hoy, entry_reason='TRANSFER')
        cliente_b = cliente_de(destino_owner)
        # El origen conserva su historia; el destino no recibe la evidencia cargada en el origen.
        self.assertEqual(self.client.get(detalle).status_code, 200)
        self.assertEqual(cliente_b.get(detalle).status_code, 404)
        self.assertEqual(cliente_b.post(f'{detalle}download/', {}, format='json').status_code, 404)
        # La evidencia nueva se adjunta donde está el animal: el origen ya no puede.
        self.assertEqual(self.subir(png(), compra['id'], 'ANIMAL').status_code, 404)
        self.assertEqual(self.subir(png(), compra['id'], 'ANIMAL', client=cliente_b).status_code, 201)
        # Si la estancia de origen se anula, el registro deja de ser de ese rancho.
        EstanciaAnimal.objects.filter(animal_id=compra['id'], ranch=self.ranch).update(status='ANNULLED')
        self.assertEqual(self.client.get(detalle).status_code, 404)
        self.assertEqual(self.client.post(f'{detalle}download/', {}, format='json').status_code, 404)

    def test_almacen_caido_al_pedir_enlace_responde_503(self):
        with override_settings(EVIDENCE_STORAGE_BACKEND='apps.storage.backends.AlmacenSinConfigurar'):
            respuesta = self.client.post(self.descarga, {}, format='json')
        self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (503, 'SERVICE_UNAVAILABLE'))


class SinAlmacenTests(Escenario, TestCase):
    def test_sin_almacen_configurado_la_ficha_sigue_pendiente(self):
        self.preparar()
        parto = self.parto(crias=1)
        self.assertIsInstance(almacen(), AlmacenSinConfigurar)
        respuesta = self.subir(jpeg(), parto['id'])
        self.assertEqual((respuesta.status_code, respuesta.json()['error']['code']), (503, 'SERVICE_UNAVAILABLE'))
        self.assertEqual(EvidenceFile.objects.get().status, 'UPLOADING')
        self.assertEqual(self.estados(parto), ['EVIDENCE_PENDING'])


@override_settings(EVIDENCE_STORAGE_BACKEND=almacen_memoria.RUTA)
class ReglasDeBaseTests(Escenario, TestCase):
    def setUp(self):
        self.preparar()
        self.parto_qa = self.parto(crias=1)
        self.archivo = EvidenceFile.objects.get(pk=self.subir(jpeg(), self.parto_qa['id']).json()['data']['id'])

    def rechaza(self, restriccion, accion):
        with self.assertRaises(IntegrityError) as contexto, transaction.atomic():
            accion()
        self.assertEqual(contexto.exception.__cause__.diag.constraint_name, restriccion)

    def test_clave_e_identidad_inmutables_por_file_id(self):
        for campo, valor in [('object_key', 'evidencias/otra/clave'), ('input_sha256', 'a' * 64),
                             ('purpose', 'ANIMAL'), ('upload_fingerprint', 'b' * 64), ('input_size_bytes', 1)]:
            with self.subTest(campo):
                self.rechaza('evidencefile_identidad_inmutable',
                             lambda: EvidenceFile.objects.filter(pk=self.archivo.pk).update(**{campo: valor}))

    def test_archivo_disponible_no_se_reescribe_ni_se_borra(self):
        for campo, valor in [('stored_sha256', 'c' * 64), ('object_version', 'otra'), ('size_bytes', 1),
                             ('content_type', 'image/png'), ('status', 'UPLOADING')]:
            with self.subTest(campo):
                self.rechaza('evidencefile_resuelto_inmutable',
                             lambda: EvidenceFile.objects.filter(pk=self.archivo.pk).update(**{campo: valor}))
        EvidenceLink.objects.all().delete()
        Animal.evidence.through.objects.all().delete()
        self.rechaza('evidencefile_disponible_no_se_borra',
                     lambda: EvidenceFile.objects.filter(pk=self.archivo.pk).delete())

    def test_restricciones_de_estado_y_destino(self):
        base = dict(ranch=self.ranch, uploader=self.owner, purpose='BIRTH', size_bytes=1, input_sha256='d' * 64)
        self.rechaza('evidencefile_estado_valido',
                     lambda: EvidenceFile.objects.create(**base, status='CONFIRMED', object_key='k1'))
        self.rechaza('evidencefile_disponible_confirmado',
                     lambda: EvidenceFile.objects.create(**base, status='AVAILABLE', object_key='k2'))
        self.rechaza('evidencefile_rechazo_coherente',
                     lambda: EvidenceFile.objects.create(**base, status='REJECTED', object_key='k3'))
        self.rechaza('evidencefile_huellas_validas',
                     lambda: EvidenceFile.objects.create(**{**base, 'input_sha256': 'XYZ'}, object_key='k4'))
        parto = Parto.objects.get(pk=self.parto_qa['id'])
        enlace = dict(file=self.archivo, ranch=self.ranch, purpose='BIRTH', linked_at=timezone.now())
        self.rechaza('evidencelink_un_solo_destino', lambda: EvidenceLink.objects.create(**enlace))
        self.rechaza('evidencelink_un_solo_destino',
                     lambda: EvidenceLink.objects.create(**enlace, birth=parto, animal=self.madre))
        self.rechaza('uniq_evidencelink_archivo_parto_activo',
                     lambda: EvidenceLink.objects.create(**enlace, birth=parto))


@override_settings(EVIDENCE_STORAGE_BACKEND=almacen_memoria.RUTA)
class ConcurrenciaTests(Escenario, TransactionTestCase):
    def test_envios_simultaneos_de_la_misma_carga_dejan_un_archivo_y_un_vinculo(self):
        self.preparar()
        parto = self.parto(crias=2)
        foto, file_id, operation_id, hilos = jpeg(), uuid4(), uuid4(), 8
        salida = Barrier(hilos)

        def enviar(_):
            try:
                client = cliente_de(self.owner)
                salida.wait(timeout=20)
                respuesta = self.subir(foto, parto['id'], file_id=file_id, operation_id=operation_id, client=client)
                return respuesta.status_code, respuesta.json().get('data')
            finally:
                connections.close_all()

        with ThreadPoolExecutor(hilos) as ejecutor:
            resultados = list(ejecutor.map(enviar, range(hilos)))
        self.assertEqual({codigo for codigo, _ in resultados}, {201}, resultados)
        self.assertTrue(all(data == resultados[0][1] for _, data in resultados), resultados)
        self.assertEqual((EvidenceFile.objects.count(), EvidenceLink.objects.count()), (1, 1))
        self.assertEqual((AlmacenMemoria.escrituras, len(AlmacenMemoria.objetos)), (1, 1))
        self.assertEqual(Operacion.objects.filter(kind='FILE_UPLOAD').count(), 1)
        self.assertEqual(Auditoria.objects.filter(action='LINK_EVIDENCE', resource_type='Animal').count(), 2)
        self.assertEqual(self.estados(parto), ['COMPLETE', 'COMPLETE'])
        for cria in parto['crias']:
            self.assertEqual(Animal.objects.get(pk=cria['id']).evidence.count(), 1)


    def test_dos_fotos_distintas_del_mismo_parto_a_la_vez_no_pierden_actualizaciones(self):
        self.preparar()
        parto = self.parto(crias=2)
        versiones = dict(Animal.objects.filter(nacimiento__birth_id=parto['id']).values_list('pk', 'version'))
        fotos = [jpeg(color=(10, 10, 10)), png(color=(200, 200, 200, 255)), webp(color=(90, 20, 20))]
        salida = Barrier(len(fotos))

        def enviar(foto):
            try:
                client = cliente_de(self.owner)
                salida.wait(timeout=20)
                return self.subir(foto, parto['id'], client=client).status_code
            finally:
                connections.close_all()

        with ThreadPoolExecutor(len(fotos)) as ejecutor:
            self.assertEqual(list(ejecutor.map(enviar, fotos)), [201, 201, 201])
        self.assertEqual((EvidenceFile.objects.filter(status='AVAILABLE').count(), EvidenceLink.objects.count()), (3, 3))
        for cria in Animal.objects.filter(pk__in=versiones):
            self.assertEqual((cria.evidence.count(), cria.version, cria.registry_status), (3, versiones[cria.pk] + 3, 'COMPLETE'))


class ImagenesTests(SimpleTestCase):
    def test_formatos_admitidos_se_reescriben_en_su_formato(self):
        for formato, contenido, tipo in [('JPEG', jpeg(), 'image/jpeg'), ('PNG', png(), 'image/png'), ('WEBP', webp(), 'image/webp')]:
            with self.subTest(formato):
                self.assertEqual(detectar_formato(contenido), formato)
                procesada = procesar_imagen(contenido)
                self.assertEqual(procesada.content_type, tipo)
                self.assertEqual(Image.open(BytesIO(procesada.data)).format, formato)
                self.assertEqual(procesada.sha256, huella(procesada.data))
                self.assertEqual(procesar_imagen(contenido).data, procesada.data)  # Mismo resultado al reintentar.

    def test_metadatos_de_png_y_webp_no_sobreviven(self):
        notas = PngInfo()
        notas.add_text('Location', MARCA_UBICACION)
        con_texto = png(pnginfo=notas, exif=exif_con_ubicacion(orientacion=1))
        con_exif = webp(exif=exif_con_ubicacion(orientacion=1))
        for nombre, contenido in [('png', con_texto), ('webp', con_exif)]:
            with self.subTest(nombre):
                self.assertIn(MARCA_UBICACION.encode(), contenido)
                salida = procesar_imagen(contenido).data
                self.assertNotIn(MARCA_UBICACION.encode(), salida)
                self.assertFalse(dict(Image.open(BytesIO(salida)).getexif()))

    def test_png_conserva_transparencia(self):
        salida = Image.open(BytesIO(procesar_imagen(png(color=(10, 20, 30, 0))).data))
        self.assertEqual((salida.mode, salida.getpixel((0, 0))), ('RGBA', (10, 20, 30, 0)))
        paleta = Image.new('P', (8, 8))
        paleta.putpalette([0, 0, 0, 255, 0, 0] + [0] * 762)
        paleta.putpixel((1, 1), 1)
        entrada = BytesIO()
        paleta.save(entrada, 'PNG', transparency=0)
        salida = Image.open(BytesIO(procesar_imagen(entrada.getvalue()).data))
        self.assertEqual((salida.mode, salida.info.get('transparency'), salida.getpixel((1, 1))), ('P', 0, 1))

    def test_modos_y_variantes_poco_comunes_se_reescriben(self):
        def guardar(imagen, formato, **opciones):
            salida = BytesIO()
            imagen.save(salida, formato, **opciones)
            return salida.getvalue()

        cuadros = [Image.new('RGB', (16, 16), color) for color in ((250, 0, 0), (0, 250, 0))]
        casos = {
            'jpeg cmyk': (guardar(Image.new('CMYK', (40, 30), (10, 200, 30, 0)), 'JPEG', quality=80), 'JPEG', 'CMYK'),
            'jpeg gris': (guardar(Image.new('L', (40, 30), 128), 'JPEG', quality=70), 'JPEG', 'L'),
            'png 16 bits': (guardar(Image.new('I;16', (20, 20), 40000), 'PNG'), 'PNG', 'I;16'),
            'webp con alfa': (guardar(Image.new('RGBA', (30, 30), (10, 20, 30, 80)), 'WEBP', quality=80), 'WEBP', 'RGBA'),
            'webp animado': (guardar(cuadros[0], 'WEBP', save_all=True, append_images=cuadros[1:], duration=100), 'WEBP', 'RGB'),
            'jpeg de varias tomas': (guardar(cuadros[0], 'MPO', save_all=True, append_images=cuadros[1:]), 'JPEG', 'RGB'),
        }
        for nombre, (contenido, formato, modo) in casos.items():
            with self.subTest(nombre):
                salida = Image.open(BytesIO(procesar_imagen(contenido).data))
                salida.load()
                # Queda solo la imagen principal, en su mismo formato y modo.
                self.assertEqual((salida.format, salida.mode, getattr(salida, 'n_frames', 1)), (formato, modo, 1))

    def test_tablas_que_el_codificador_rechaza_no_dejan_la_carga_sin_salida(self):
        from . import images
        original = jpeg(size=(48, 32))
        guardar_real = Image.Image.save

        def guardar(self, fp, format=None, **opciones):
            if 'qtables' in opciones:
                raise ValueError('tablas de cuantización no admitidas')
            return guardar_real(self, fp, format, **opciones)

        with patch.object(Image.Image, 'save', guardar):
            procesada = images.procesar_imagen(original)
        self.assertEqual(Image.open(BytesIO(procesada.data)).format, 'JPEG')
        self.assertEqual(procesada.sha256, huella(procesada.data))

    def test_rechazos(self):
        self.assertIsNone(detectar_formato(b'GIF89a'))
        for contenido, motivo in [(b'', UNSUPPORTED_TYPE), (b'RIFF\0\0\0\0WAVEfmt ', UNSUPPORTED_TYPE),
                                  (b'\x89PNG\r\n\x1a\n' + b'\0' * 40, UNREADABLE_CONTENT),
                                  (b'RIFF\x10\0\0\0WEBPVP8 ' + b'\0' * 8, UNREADABLE_CONTENT)]:
            with self.subTest(contenido[:12]), self.assertRaises(ImagenRechazada) as contexto:
                procesar_imagen(contenido)
            self.assertEqual(contexto.exception.motivo, motivo)

    def test_imagen_descomprimida_excesiva_se_rechaza(self):
        # Límite de 100 píxeles: 12×12 queda entre una y dos veces el límite (Pillow solo
        # advierte) y 32×32 supera el doble (Pillow lanza su propio error). Ambas se rechazan.
        for lado in (12, 32):
            with self.subTest(lado), patch.object(Image, 'MAX_IMAGE_PIXELS', 100), warnings.catch_warnings(), \
                    self.assertRaises(ImagenRechazada) as contexto:
                warnings.simplefilter('ignore', Image.DecompressionBombWarning)  # Solo silencia la salida.
                procesar_imagen(png(size=(lado, lado)))
            self.assertEqual(contexto.exception.motivo, EXCESSIVE_DIMENSIONS)
        self.assertEqual(procesar_imagen(png(size=(10, 10))).content_type, 'image/png')

    def test_jpeg_ya_comprimido_no_se_infla_al_reescribir(self):
        ruido = Image.effect_noise((640, 480), 60).convert('RGB')
        for calidad in (35, 75, 95):
            with self.subTest(calidad):
                salida = BytesIO()
                ruido.save(salida, 'JPEG', quality=calidad)
                original = salida.getvalue()
                procesada = procesar_imagen(original)
                self.assertLessEqual(len(procesada.data), len(original) * 1.05)
                self.assertEqual(Image.open(BytesIO(procesada.data)).quantization, Image.open(BytesIO(original)).quantization)


class ConfiguracionTests(SimpleTestCase):
    def test_almacen_de_pruebas_no_se_elige_por_configuracion(self):
        with self.assertRaises(ImproperlyConfigured):
            check_evidence_backend(almacen_memoria.RUTA)
        self.assertEqual(check_evidence_backend(''), 'apps.storage.backends.AlmacenSinConfigurar')
        self.assertEqual(check_evidence_backend(' apps.storage.backends.AlmacenS3 '), 'apps.storage.backends.AlmacenS3')

    def test_vigencia_de_enlaces_nunca_supera_300_segundos(self):
        self.assertEqual((check_evidence_url_ttl('300'), check_evidence_url_ttl('60')), (300, 60))
        for valor in ('301', '0', '-1', 'cinco', '', None):
            with self.subTest(valor), self.assertRaises(ImproperlyConfigured):
                check_evidence_url_ttl(valor)

    def test_s3_sin_bucket_o_sin_region_no_esta_disponible(self):
        for bucket, region in [('', 'us-east-1'), ('evidencias-qa', '')]:
            with self.subTest(bucket=bucket, region=region), override_settings(
                    EVIDENCE_STORAGE_BACKEND='apps.storage.backends.AlmacenS3', EVIDENCE_S3_BUCKET=bucket,
                    EVIDENCE_S3_REGION=region), self.assertLogs('apps.storage.backends', level='ERROR'), \
                    self.assertRaises(AlmacenNoDisponible):
                almacen()

    @override_settings(EVIDENCE_STORAGE_BACKEND='apps.storage.no_existe.Almacen')
    def test_almacen_mal_configurado_no_esta_disponible(self):
        with self.assertLogs('apps.storage.backends', level='ERROR'), self.assertRaises(AlmacenNoDisponible):
            almacen()


class AlmacenS3Tests(SimpleTestCase):
    """Contrato con S3 comprobado contra el modelo de servicio de botocore, sin red.

    Las credenciales son textos de prueba sin valor: solo permiten firmar localmente.
    """

    def setUp(self):
        self.client = boto3.client(
            's3', region_name='us-east-1', aws_access_key_id='prueba-local', aws_secret_access_key='prueba-local',
            config=Config(signature_version='s3v4'),
        )
        self.stub = Stubber(self.client)
        self.stub.activate()
        self.addCleanup(self.stub.deactivate)
        self.almacen = AlmacenS3(client=self.client, bucket='evidencias-qa')
        self.datos = b'bytes de imagen procesada'
        self.b64 = base64.b64encode(hashlib.sha256(self.datos).digest()).decode()

    def test_escritura_condicional_con_huella_y_version(self):
        self.stub.add_response('put_object', {'VersionId': 'ver-1', 'ETag': '"qa"'}, {
            'Bucket': 'evidencias-qa', 'Key': 'evidencias/r/f/t', 'Body': self.datos, 'ContentType': 'image/jpeg',
            'CacheControl': 'private', 'Metadata': {'input-sha256': 'e' * 64}, 'ChecksumSHA256': self.b64,
            'IfNoneMatch': '*',
        })
        objeto = self.almacen.guardar('evidencias/r/f/t', self.datos, content_type='image/jpeg',
                                      sha256=huella(self.datos), input_sha256='e' * 64)
        self.assertEqual((objeto.version_id, objeto.sha256, objeto.size_bytes), ('ver-1', huella(self.datos), len(self.datos)))
        self.stub.assert_no_pending_responses()

    def test_no_sobrescribe_si_la_clave_ya_tiene_bytes(self):
        for codigo, estado in [('PreconditionFailed', 412), ('ConditionalRequestConflict', 409)]:
            with self.subTest(codigo):
                self.stub.add_client_error('put_object', service_error_code=codigo, http_status_code=estado)
                with self.assertRaises(ObjetoYaExiste):
                    self.almacen.guardar('k', self.datos, content_type='image/png', sha256=huella(self.datos), input_sha256='e' * 64)

    def test_fallo_de_s3_es_recuperable_y_bucket_sin_versionado_no_da_version(self):
        self.stub.add_client_error('put_object', service_error_code='SlowDown', http_status_code=503)
        with self.assertLogs('apps.storage.backends', level='ERROR'), self.assertRaises(AlmacenNoDisponible):
            self.almacen.guardar('k', self.datos, content_type='image/png', sha256=huella(self.datos), input_sha256='e' * 64)
        self.stub.add_response('put_object', {'ETag': '"qa"'})
        sin_version = self.almacen.guardar('k', self.datos, content_type='image/png', sha256=huella(self.datos), input_sha256='e' * 64)
        self.assertEqual(sin_version.version_id, '')

    def test_consulta_lee_huella_entrada_y_version_sin_descargar(self):
        self.stub.add_response('head_object', {
            'ContentLength': len(self.datos), 'ChecksumSHA256': self.b64, 'VersionId': 'ver-9',
            'Metadata': {'input-sha256': 'e' * 64},
        }, {'Bucket': 'evidencias-qa', 'Key': 'k', 'ChecksumMode': 'ENABLED'})
        objeto = self.almacen.consultar('k')
        self.assertEqual((objeto.sha256, objeto.input_sha256, objeto.version_id, objeto.size_bytes),
                         (huella(self.datos), 'e' * 64, 'ver-9', len(self.datos)))
        self.stub.add_client_error('head_object', service_error_code='404', http_status_code=404)
        self.assertIsNone(self.almacen.consultar('k'))
        self.stub.add_client_error('head_object', service_error_code='403', http_status_code=403)
        with self.assertLogs('apps.storage.backends', level='ERROR'), self.assertRaises(AlmacenNoDisponible):
            self.almacen.consultar('k')

    def test_enlace_firmado_fija_version_y_vence_en_300_segundos_como_maximo(self):
        for pedido, esperado in [(300, '300'), (900, '300'), (60, '60')]:
            with self.subTest(pedido):
                url = self.almacen.enlace_temporal('evidencias/r/f/t', 'ver-1', content_type='image/jpeg', ttl_seconds=pedido)
                partes = urlsplit(url)
                consulta = parse_qs(partes.query)
                self.assertEqual(consulta['X-Amz-Expires'], [esperado])
                self.assertEqual(consulta['versionId'], ['ver-1'])
                self.assertEqual(consulta['response-content-type'], ['image/jpeg'])
                self.assertEqual(consulta['X-Amz-Algorithm'], ['AWS4-HMAC-SHA256'])
                self.assertIn('X-Amz-Signature', consulta)
                self.assertTrue(partes.path.endswith('/evidencias/r/f/t'))
                self.assertNotIn('prueba-local/', partes.path)
        with self.assertRaises(AlmacenNoDisponible):
            self.almacen.enlace_temporal('evidencias/r/f/t', '', content_type='image/jpeg', ttl_seconds=300)
