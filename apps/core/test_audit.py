"""Pruebas de API-055: auditoría completa e inmutable (RF-19, RNF-08, DOC-003 §1.7.18).

Todas corren contra PostgreSQL real: restricciones y disparadores de la migración
``core.0003_auditoria_inmutable`` se provocan directamente con SQL.

Las clases ``RastroCorreccionTests``, ``RastroPermisoTests``, ``RastroAnulacionTests`` y
``RastroResolucionTests`` ejercitan el RASTRO de cada acto con los modelos reales,
``update_versioned`` y el servicio de auditoría. No son los servicios de dominio de permisos,
solicitudes/resoluciones ni anulación, que no existen y corresponden a otros issues.
"""

import hashlib
import hmac
import json
import re
import secrets
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from datetime import date, datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
from pathlib import Path
from unittest import mock

from asgiref.sync import async_to_sync
from django.conf import settings
from django.contrib import admin
from django.core.management import call_command
from django.db import IntegrityError, ProgrammingError, connection, connections, models, transaction
from django.db.migrations.executor import MigrationExecutor
from django.db.models import ProtectedError
from django.test import SimpleTestCase, TestCase, TransactionTestCase, override_settings
from django.urls import Resolver404, URLPattern, URLResolver, resolve
from django.utils import timezone

from apps.accounts.models import User
from config.urls import urlpatterns as rutas_producto

from apps.auditing import services as audit
from apps.auditing.services import (
    ACCIONES,
    ACCIONES_CON_MOTIVO,
    ACCIONES_DE_CAMBIO,
    Ambito,
    AuditoriaFueraDeTransaccion,
    AuditoriaInvalida,
    ContextoAuditoria,
    MotivoInvalido,
    Recurso,
    ambito_asociacion,
    ambito_cuenta,
    ambito_rancho,
    calcular_cambios,
    es_campo_sensible,
    registrar_auditoria,
    valor_auditable,
)
from .exceptions import VersionConflict
from .models import (
    Animal,
    Association,
    Auditoria,
    AuditoriaInmutable,
    EstanciaAnimal,
    Operacion,
    Parto,
    Ranch,
    Vinculo,
)
from apps.reproduction.services import PersistenceError, create_birth_atomic, create_folio_for_stay, create_identifier, create_measurement
from .versioning import update_versioned

RAIZ = Path(__file__).resolve().parents[2]
MOTIVO = 'Corrección por error de captura en campo'
SECRETOS = tuple(secrets.token_urlsafe(32) for _ in range(4))


def crear_usuario(nombre):
    return User.objects.create_user(username=nombre)


def crear_rancho(dueno, nombre='Rancho QA auditoría'):
    return Ranch.objects.create(
        name=nombre, country='México', state='Jalisco', municipality='Municipio QA', locality='Localidad QA',
        descriptive_location='Instalación ficticia', official_owner=dueno, created_by=dueno,
        created_by_type='USER', updated_by=dueno,
    )


def crear_animal(autor, rancho, observaciones=''):
    animal = Animal.objects.create(
        sex='FEMALE', breed_code='PELIBUEY', color_code='BLANCO', registered_at='2026-11-10T18:00:00Z',
        birth_date='2024-01-01', observations=observaciones, created_by=autor, created_by_type='USER',
        updated_by=autor,
    )
    EstanciaAnimal.objects.create(
        animal=animal, ranch=rancho, entry_date='2026-10-01', entry_reason='COMPRA', custodian=autor,
        status='OPEN', created_by=autor, created_by_type='USER', updated_by=autor,
    )
    return animal


def crear_operacion(autor, rancho):
    return Operacion.objects.create(
        operation_id=uuid.uuid4(), author=autor, device_id=uuid.uuid4(), ranch=rancho,
        kind='ANIMAL_UPDATE', normalized_fingerprint='f' * 64, received_at=timezone.now(),
        created_by=autor, created_by_type='USER', updated_by=autor,
    )


def fila_cruda(evento_id):
    with connection.cursor() as cursor:
        cursor.execute('SELECT row_to_json(a)::text FROM core_auditoria AS a WHERE a.id = %s', [evento_id])
        fila = cursor.fetchone()
    return fila[0] if fila else None


def todas_las_filas():
    with connection.cursor() as cursor:
        cursor.execute('SELECT coalesce(json_agg(a)::text, \'\') FROM core_auditoria AS a')
        return cursor.fetchone()[0]


def es_superusuario():
    with connection.cursor() as cursor:
        cursor.execute('SELECT rolsuper FROM pg_roles WHERE rolname = current_user')
        return cursor.fetchone()[0]


def sqlstate(exc):
    return getattr(exc.__cause__, 'sqlstate', None)


def restriccion(exc):
    return getattr(getattr(exc.__cause__, 'diag', None), 'constraint_name', None)


class BaseAuditoria(TestCase):
    @classmethod
    def setUpTestData(cls):
        if connection.vendor != 'postgresql':
            raise AssertionError('Las pruebas de API-055 requieren PostgreSQL.')
        cls.duena = crear_usuario('qa-audit-duena')
        cls.trabajadora = crear_usuario('qa-audit-trabajadora')
        cls.rancho = crear_rancho(cls.duena)
        cls.animal = crear_animal(cls.trabajadora, cls.rancho)

    def evento(self, **extra):
        datos = {
            'ambito': ambito_rancho(self.rancho), 'recurso': self.animal, 'accion': 'UPDATE',
            'actor': self.trabajadora, 'version_antes': 1, 'version_despues': 2,
            'cambios': calcular_cambios({'observations': ''}, {'observations': 'Nueva nota'}),
        }
        datos.update(extra)
        with transaction.atomic():
            return registrar_auditoria(**datos)


# ------------------------------------------------------------------------- servicio


class ServicioAuditoriaTests(BaseAuditoria):
    def test_guarda_actor_ambito_accion_versiones_tiempos_y_cambios(self):
        antes = timezone.now()
        request_id = uuid.uuid4()
        evento = self.evento(
            responsable=self.duena, request_id=request_id, fecha_efectiva=date(2026, 11, 9),
            hora_efectiva=datetime(2026, 11, 9, 7, 30, tzinfo=dt_timezone.utc), resolution_id=uuid.uuid4(),
        )
        evento.refresh_from_db()
        self.assertEqual(evento.scope, f'ranch:{self.rancho.pk}')
        self.assertEqual((evento.resource_type, evento.resource_id), ('Animal', self.animal.pk))
        self.assertEqual((evento.action, evento.actor_type, evento.actor_id, evento.system_rule), ('UPDATE', 'USER', self.trabajadora.pk, ''))
        self.assertEqual((evento.before_version, evento.after_version), (1, 2))
        self.assertEqual(evento.changes, [{'field': 'observations', 'before': '', 'after': 'Nueva nota'}])
        self.assertEqual((evento.responsable_id, evento.request_id, evento.effective_date), (self.duena.pk, request_id, date(2026, 11, 9)))
        self.assertIsNotNone(evento.resolution_id)
        self.assertEqual(evento.reason, '')
        self.assertTrue(antes - timedelta(seconds=5) <= evento.recorded_at <= timezone.now() + timedelta(seconds=5))
        # BaseRegistro nombra al mismo actor que la auditoría.
        self.assertEqual((evento.created_by_id, evento.created_by_type, evento.created_by_rule, evento.updated_by_id),
                         (self.trabajadora.pk, 'USER', '', self.trabajadora.pk))

    def test_actor_es_usuario_real_o_regla_de_sistema_nunca_ambos_ni_ninguno(self):
        for extra in (
            {'actor': None},
            {'actor': self.trabajadora, 'regla_sistema': 'contacto_verificado_por_otra_cuenta'},
            {'actor': self.trabajadora.pk},
            {'actor': str(self.trabajadora.public_id)},
            {'actor': None, 'regla_sistema': 'regla_inventada_por_el_cliente'},
            {'actor': None, 'regla_sistema': 'SYSTEM'},
        ):
            with self.subTest(extra=extra):
                with self.assertRaises(AuditoriaInvalida):
                    self.evento(**extra)
        sistema = self.evento(actor=None, regla_sistema='contacto_verificado_por_otra_cuenta')
        self.assertEqual((sistema.actor_type, sistema.actor_id, sistema.system_rule, sistema.created_by_rule),
                         ('SYSTEM', None, 'contacto_verificado_por_otra_cuenta', 'contacto_verificado_por_otra_cuenta'))
        self.assertEqual(Auditoria.objects.count(), 1)

    def test_ambito_tipado_real_y_recurso_exacto(self):
        asociacion = Association.objects.create(name='Asociación QA', created_by=self.duena, created_by_type='USER')
        self.assertEqual(ambito_asociacion(asociacion).scope, f'association:{asociacion.pk}')
        self.assertEqual(ambito_asociacion(asociacion.pk).scope, f'association:{asociacion.pk}')
        self.assertEqual(ambito_rancho(self.rancho.pk).scope, f'ranch:{self.rancho.pk}')
        self.assertEqual(ambito_cuenta(self.duena).scope, f'account:{self.duena.public_id}')
        for malo in (f'ranch:{self.rancho.pk}', 'rancho A', None):
            with self.subTest(ambito=malo):
                with self.assertRaises(AuditoriaInvalida):
                    self.evento(ambito=malo)
        for construir in (lambda: Ambito('TABLE', uuid.uuid4()), lambda: ambito_rancho(asociacion),
                          lambda: ambito_rancho(uuid.uuid4()), lambda: ambito_rancho(str(self.rancho.pk)),
                          lambda: ambito_asociacion(uuid.uuid4()), lambda: ambito_cuenta(self.duena.pk),
                          lambda: ambito_rancho(Ranch(name='sin guardar'))):
            with self.subTest(construir=construir):
                with self.assertRaises(AuditoriaInvalida):
                    construir()
        for recurso in (lambda: Recurso('core_auditoria;', uuid.uuid4()), lambda: Recurso('Animal', str(uuid.uuid4())),
                        lambda: 'Animal', lambda: Animal(sex='FEMALE'), lambda: self.trabajadora.pk):
            with self.subTest(recurso=recurso):
                with self.assertRaises(AuditoriaInvalida):
                    self.evento(recurso=recurso())
        usuario = self.evento(recurso=self.duena, ambito=ambito_cuenta(self.duena))
        self.assertEqual((usuario.resource_type, usuario.resource_id), ('Usuario', self.duena.public_id))

    def test_accion_del_conjunto_publicado(self):
        for accion in ('DELETE_ALL', 'update', 'UPDATE; DROP TABLE', '', None):
            with self.subTest(accion=accion):
                with self.assertRaises(AuditoriaInvalida):
                    self.evento(accion=accion)
        for accion in ('BIRTH_CREATED', 'PHONE_VERIFIED', 'EMAIL_VERIFIED', 'PHONE_VERIFICATION_REVOKED',
                       'EMAIL_VERIFICATION_REVOKED', 'CORRECT', 'CANCEL', 'WITHDRAW', 'CHANGE_PERMISSIONS'):
            self.assertIn(accion, ACCIONES)
        self.assertTrue({'CANCEL', 'WITHDRAW', 'CHANGE_PERMISSIONS', 'REVOKE', 'ANNUL', 'RESOLVE', 'CORRECT'} <= ACCIONES_CON_MOTIVO)

    def test_motivo_obligatorio_donde_la_regla_lo_exige(self):
        for accion in sorted(ACCIONES_CON_MOTIVO):
            for motivo, codigo in (('', 'REQUIRED'), ('   ', 'REQUIRED'), ('Muy corto', 'OUT_OF_RANGE'),
                                   ('x' * 1001, 'OUT_OF_RANGE'), (None, 'REQUIRED')):
                with self.subTest(accion=accion, motivo=(motivo or '')[:12]):
                    with self.assertRaises(MotivoInvalido) as error:
                        self.evento(accion=accion, motivo=motivo)
                    self.assertEqual(error.exception.code, codigo)
        evento = self.evento(accion='ANNUL', motivo=f'  {MOTIVO}\n')
        self.assertEqual(evento.reason, MOTIVO)
        self.assertEqual(self.evento(accion='REVOKE', motivo='x' * 1000).reason, 'x' * 1000)
        self.assertEqual(self.evento(accion='CORRECT', motivo='a' * 10).reason, 'a' * 10)

    def test_captura_ordinaria_sin_motivo_inventado_y_motivo_opcional_acotado(self):
        self.assertEqual(self.evento(accion='UPDATE').reason, '')
        self.assertEqual(self.evento(accion='UPDATE', motivo='Nota breve').reason, 'Nota breve')
        with self.assertRaises(MotivoInvalido):
            self.evento(accion='UPDATE', motivo='x' * 1001)
        with self.assertRaises(MotivoInvalido):
            self.evento(accion='UPDATE', motivo=12345)
        with self.assertRaises(MotivoInvalido):
            self.evento(accion='UPDATE', exigir_motivo=True)
        # Una regla de sistema se identifica por su código; no se le inventa texto.
        sistema = self.evento(accion='REVOKE', actor=None, regla_sistema='contacto_verificado_por_otra_cuenta')
        self.assertEqual(sistema.reason, '')

    def test_compensacion_coherente_con_motivo_y_a_lo_sumo_una_vez(self):
        original = self.evento()
        with self.assertRaises(MotivoInvalido):
            self.evento(compensa=original, version_antes=2, version_despues=3)
        with self.assertRaises(MotivoInvalido):
            self.evento(compensa=original, actor=None, regla_sistema='contacto_verificado_por_otra_cuenta',
                        version_antes=2, version_despues=3)
        with self.assertRaises(AuditoriaInvalida):
            self.evento(compensa=Auditoria(), motivo=MOTIVO, version_antes=2, version_despues=3)
        otro_animal = crear_animal(self.trabajadora, self.rancho)
        otro_rancho = crear_rancho(self.duena, 'Rancho QA B')
        for extra in ({'recurso': otro_animal}, {'ambito': ambito_rancho(otro_rancho)}):
            with self.subTest(extra=list(extra)):
                with self.assertRaises(AuditoriaInvalida):
                    self.evento(compensa=original, motivo=MOTIVO, version_antes=2, version_despues=3, **extra)
        compensacion = self.evento(compensa=original, motivo=MOTIVO, version_antes=2, version_despues=3)
        self.assertEqual(compensacion.compensates_id, original.pk)
        with self.assertRaises(AuditoriaInvalida):
            self.evento(compensa=original, motivo=MOTIVO, version_antes=3, version_despues=4)
        # Revertir la reversión compensa a la compensación, no otra vez al original.
        self.evento(compensa=compensacion, motivo=MOTIVO, version_antes=3, version_despues=4)
        self.assertEqual(Auditoria.objects.filter(compensates=original).count(), 1)

    def test_versiones_coherentes_en_el_servicio(self):
        for extra in ({'version_antes': 2, 'version_despues': 2}, {'version_antes': 3, 'version_despues': 2},
                      {'version_antes': 1, 'version_despues': None}, {'version_antes': 0, 'version_despues': 1},
                      {'version_antes': True, 'version_despues': 2}, {'accion': 'CREATE', 'version_antes': 1},
                      {'accion': 'CREATE', 'version_antes': None, 'version_despues': None},
                      {'version_antes': None, 'version_despues': None},
                      {'version_antes': None, 'version_despues': 2}):
            with self.subTest(extra=extra):
                with self.assertRaises(AuditoriaInvalida):
                    self.evento(**extra)
        for accion in sorted(ACCIONES_DE_CAMBIO):
            with self.subTest(accion=accion):
                with self.assertRaises(AuditoriaInvalida):
                    self.evento(accion=accion, motivo=MOTIVO, version_antes=None, version_despues=None)
        alta = self.evento(accion='CREATE', version_antes=None, version_despues=1, cambios=[])
        self.assertEqual((alta.before_version, alta.after_version), (None, 1))

    def test_hora_efectiva_sin_zona_no_se_completa(self):
        with self.assertRaises(AuditoriaInvalida):
            self.evento(hora_efectiva=datetime(2026, 11, 9, 7, 30))
        with self.assertRaises(AuditoriaInvalida):
            self.evento(fecha_efectiva='2026-11-09')

    def test_operacion_repetida_identica_devuelve_el_evento_y_distinta_es_anomalia(self):
        operacion = crear_operacion(self.trabajadora, self.rancho)
        primero = self.evento(operacion=operacion, request_id=uuid.uuid4())
        segundo = self.evento(operacion=operacion, request_id=uuid.uuid4())  # otra petición, mismo evento
        self.assertEqual(primero.pk, segundo.pk)
        for extra in ({'actor': self.duena}, {'version_antes': 2, 'version_despues': 3},
                      {'cambios': calcular_cambios({'observations': ''}, {'observations': 'Otra nota'})},
                      {'motivo': 'Otra nota escrita'}):
            with self.subTest(extra=list(extra)):
                with transaction.atomic():
                    Animal.objects.filter(pk=self.animal.pk).update(observations='No debe quedar')
                    with self.assertRaises(AuditoriaInvalida):
                        registrar_auditoria(**{
                            'ambito': ambito_rancho(self.rancho), 'recurso': self.animal, 'accion': 'UPDATE',
                            'actor': self.trabajadora, 'version_antes': 1, 'version_despues': 2, 'operacion': operacion,
                            'cambios': calcular_cambios({'observations': ''}, {'observations': 'Nueva nota'}), **extra,
                        })
                self.animal.refresh_from_db()
                self.assertEqual(self.animal.observations, '')
        self.assertEqual(Auditoria.objects.filter(operation=operacion).count(), 1)
        otro = self.evento(operacion=operacion, accion='CORRECT', motivo=MOTIVO)
        self.assertNotEqual(otro.pk, primero.pk)


class CambiosYSecretosTests(BaseAuditoria):
    def test_serializacion_estable_y_nulabilidad(self):
        aware = datetime(2026, 11, 9, 1, 30, tzinfo=dt_timezone(timedelta(hours=-6)))
        identificador = uuid.UUID('00000000-0000-4000-8000-000000000123')
        self.assertEqual(valor_auditable(Decimal('3.50')), '3.50')
        self.assertEqual(valor_auditable(Decimal('100')), '100')
        self.assertEqual(valor_auditable(Decimal('1E+2')), '100')
        self.assertEqual(valor_auditable(aware), '2026-11-09T07:30:00+00:00')
        self.assertEqual(valor_auditable(date(2026, 11, 9)), '2026-11-09')
        self.assertEqual(valor_auditable(identificador), str(identificador))
        self.assertEqual(valor_auditable(self.rancho), str(self.rancho.pk))
        for malo in (float('nan'), Decimal('Infinity'), object(), {1: 'x'}, timedelta(days=1)):
            with self.subTest(malo=malo):
                with self.assertRaises(AuditoriaInvalida):
                    calcular_cambios({'campo': None}, {'campo': malo})
        cambios = calcular_cambios(
            {'peso': Decimal('3.50'), 'kg': Decimal('3.50'), 'fecha': None, 'nota': '', 'activo': 1, 'igual': 'x', 'cero': 0},
            {'peso': Decimal('3.5'), 'kg': Decimal('4.25'), 'fecha': date(2026, 11, 9), 'nota': None, 'activo': True,
             'igual': 'x', 'cero': None},
        )
        # Mismo valor numérico (3.50 y 3.5) no es un cambio efectivo, igual que en update_versioned.
        self.assertEqual(cambios, [
            {'field': 'activo', 'before': 1, 'after': True},
            {'field': 'cero', 'before': 0, 'after': None},
            {'field': 'fecha', 'before': None, 'after': '2026-11-09'},
            {'field': 'kg', 'before': '3.50', 'after': '4.25'},
            {'field': 'nota', 'before': '', 'after': None},
        ])
        evento = self.evento(cambios=cambios)
        evento.refresh_from_db()
        self.assertEqual(evento.changes, cambios)

    def test_criterio_de_campo_sensible_en_los_dos_sentidos(self):
        sensibles = (
            'password', 'password_hash', 'password1', 'newpassword', 'passphrase', 'pass', 'contraseña',
            'contrasena_nueva', 'secret', 'client_secret', 'token', 'refreshToken', 'access_token', 'refresh_token',
            'authorization', 'bearer', 'api_key', 'apiKey', 'apikey', 'clave_s3', 's3_key', 'private_key', 'key',
            'clave', 'clave_acceso', 'llave_privada', 'code_hash', 'code_sha256', 'digest', 'code', 'codigo',
            'verification_code', 'codigo_verificacion', 'otp', 'totp', 'mfa_seed', 'pin', 'pin_code', 'nip', 'jwt',
            'session_cookie', 'salt', 'credenciales', 'credential', 'firma', 'signature', 'cvv',
        )
        no_sensibles = (
            'breed_code', 'color_code', 'categoria_codigo', 'clave_upp', 'sort_key', 'refresh_interval',
            'tokens_used', 'password_changed_at', 'token_type', 'observations', 'status', 'permissions',
            'folio', 'valor', 'nombre', 'profile', 'monkey', 'pass_rate', 'secretaria', 'access_revision',
            'phone_verified', 'phone_verified_at', 'privacy_notice_version', 'confirmado',
        )
        for nombre in sensibles:
            with self.subTest(sensible=nombre):
                self.assertTrue(es_campo_sensible(nombre))
        for nombre in no_sensibles:
            with self.subTest(no_sensible=nombre):
                self.assertFalse(es_campo_sensible(nombre))
        self.assertTrue(es_campo_sensible('telefono', adicionales=('telefono',)))

    def test_secretos_anidados_en_objetos_y_listas_se_ocultan(self):
        muestras = [secrets.token_urlsafe(24) for _ in range(4)]
        cambios = calcular_cambios(
            {'datos': None, 'permissions': None},
            {'datos': {'token': muestras[0], 'password': muestras[1], 'nivel': {'otp': muestras[2], 'nota': 'visible'}},
             'permissions': [{'api_key': muestras[3], 'scope': 'animals.read'}, 'births.create']},
        )
        evento = self.evento(cambios=cambios)
        guardado = todas_las_filas()
        for secreto in (muestras[0], muestras[1], muestras[2], muestras[3]):
            with self.subTest(secreto=secreto):
                self.assertNotIn(secreto, guardado)
        porcampo = {c['field']: c for c in Auditoria.objects.get(pk=evento.pk).changes}
        self.assertEqual(porcampo['datos']['after'], {
            'token': {'redacted': 'SENSITIVE'}, 'password': {'redacted': 'SENSITIVE'},
            'nivel': {'otp': {'redacted': 'SENSITIVE'}, 'nota': 'visible'},
        })
        self.assertEqual(porcampo['permissions']['after'],
                         [{'api_key': {'redacted': 'SENSITIVE'}, 'scope': 'animals.read'}, 'births.create'])
        # Una lista armada a mano con secretos anidados también se limpia.
        muestra_interna = secrets.token_urlsafe(24)
        mano = self.evento(cambios=[{'field': 'data', 'before': None, 'after': {'secret': muestra_interna}}])
        self.assertNotIn(muestra_interna, todas_las_filas())
        self.assertEqual(Auditoria.objects.get(pk=mano.pk).changes[0]['after'], {'secret': {'redacted': 'SENSITIVE'}})

    def test_redaccion_por_sensibles_no_se_rechaza_al_registrar(self):
        cambios = calcular_cambios({'telefono': None}, {'telefono': '+523312009999'}, sensibles=('telefono',))
        self.assertEqual(cambios, [{'field': 'telefono', 'changed': True, 'redacted': 'SENSITIVE'}])
        evento = self.evento(cambios=cambios)  # sin repetir sensibles=
        self.assertEqual(Auditoria.objects.get(pk=evento.pk).changes, cambios)
        self.assertNotIn('+523312009999', todas_las_filas())

    def test_secretos_binarios_y_valores_grandes_nunca_se_guardan_completos(self):
        valores_previos = [secrets.token_urlsafe(24) for _ in range(2)]
        foto = b'\xff\xd8\xff\xe0' + b'JPEG-QA-' * 4000
        texto_grande = 'Observación extensa ' * 300
        cambios = calcular_cambios(
            {'password': valores_previos[0], 'api_key': None, 'verification_code': None,
             'clave_s3': None, 'foto': None, 'observations': '', 'breed_code': 'PELIBUEY'},
            {'password': SECRETOS[0], 'api_key': SECRETOS[1], 'verification_code': SECRETOS[2],
             'clave_s3': SECRETOS[3], 'foto': foto, 'observations': texto_grande, 'breed_code': 'KATAHDIN'},
        )
        cambios_a_mano = [{'field': 'token', 'before': valores_previos[1], 'after': SECRETOS[1]}]
        evento = self.evento(cambios=cambios)
        evento_mano = self.evento(cambios=cambios_a_mano)
        guardado = todas_las_filas()
        for secreto in (*SECRETOS, valores_previos[0], valores_previos[1], 'JPEG-QA-', texto_grande[:200]):
            with self.subTest(secreto=secreto[:20]):
                self.assertNotIn(secreto, guardado)
        porcampo = {c['field']: c for c in Auditoria.objects.get(pk=evento.pk).changes}
        for campo in ('password', 'api_key', 'verification_code', 'clave_s3'):
            self.assertEqual(porcampo[campo], {'field': campo, 'changed': True, 'redacted': 'SENSITIVE'})
        self.assertEqual(porcampo['foto']['after']['omitido'], 'BINARIO')
        self.assertEqual(porcampo['foto']['after']['tamano_bytes'], len(foto))
        self.assertEqual(len(porcampo['foto']['after']['huella']), 64)
        self.assertEqual(porcampo['observations']['after']['omitido'], 'DEMASIADO_GRANDE')
        self.assertEqual(porcampo['breed_code'], {'field': 'breed_code', 'before': 'PELIBUEY', 'after': 'KATAHDIN'})
        self.assertEqual(Auditoria.objects.get(pk=evento_mano.pk).changes,
                         [{'field': 'token', 'changed': True, 'redacted': 'SENSITIVE'}])
        self.assertEqual(Auditoria.objects.get(pk=evento.pk).reason, '')

    def test_huella_con_clave_del_servidor_y_no_sha256_simple(self):
        codigo = b'483920'
        huella = valor_auditable(codigo)['huella']
        self.assertNotEqual(huella, hashlib.sha256(codigo).hexdigest())
        clave = hmac.new(settings.SECRET_KEY.encode(), b'oviapi:auditoria-huella', hashlib.sha256).digest()
        self.assertEqual(huella, hmac.new(clave, codigo, hashlib.sha256).hexdigest())
        with override_settings(SECRET_KEY=secrets.token_urlsafe(64)):
            self.assertNotEqual(valor_auditable(codigo)['huella'], huella)
        # Fuerza bruta sobre los 10^6 códigos sin la clave: ninguno da la huella.
        self.assertFalse(any(hashlib.sha256(f'{n:06d}'.encode()).hexdigest() == huella for n in range(483900, 483950)))

    def test_limites_de_tamano_en_todas_las_ramas(self):
        lista = ['x' * 1999] * 300
        cambios = self.evento(cambios=[{'field': 'lista', 'before': None, 'after': lista}]).changes
        self.assertEqual(cambios[0]['after']['omitido'], 'DEMASIADO_GRANDE')
        anidado = {'nivel': {'texto': 'y' * 2500}}
        self.assertEqual(valor_auditable(anidado)['nivel']['texto']['omitido'], 'DEMASIADO_GRANDE')
        with self.assertRaises(AuditoriaInvalida):
            self.evento(cambios=[{'field': f'c{i}', 'before': None, 'after': 'z' * 1999} for i in range(40)])
        with self.assertRaises(AuditoriaInvalida):
            self.evento(cambios=[{'field': f'c{i}', 'before': 0, 'after': 1} for i in range(101)])
        with self.assertRaises(AuditoriaInvalida):
            calcular_cambios({}, {f'c{i}': 'z' * 1999 for i in range(40)})
        self.assertLess(max(len(json.dumps(e.changes)) for e in Auditoria.objects.all()), audit.MAX_TOTAL_CAMBIOS)

    def test_cambios_mal_formados_se_rechazan(self):
        for cambios in ({'field': 'x'}, [{'field': 'x', 'before': 1}], [{'before': 1, 'after': 2}],
                        [{'field': 'x', 'before': 1, 'after': 2}, {'field': 'x', 'before': 2, 'after': 3}],
                        [{'field': 'x; drop', 'before': 1, 'after': 2}],
                        [{'field': 'x', 'changed': True, 'redacted': 'OTRA'}], [7]):
            with self.subTest(cambios=str(cambios)[:40]):
                with self.assertRaises(AuditoriaInvalida):
                    self.evento(cambios=cambios)

    def test_flujo_real_de_cuentas_registra_indicadores_sin_contacto_ni_hash(self):
        from apps.accounts.services import register_account

        usuario = register_account(
            nombre='Persona QA auditoría', telefono='+523312009999', email='qa-audit@example.invalid',
            password=SECRETOS[0], privacy_notice_version='dev-provisional-0', origin_hash='0' * 64,
        )
        evento = Auditoria.objects.get(resource_id=usuario.public_id)
        self.assertEqual((evento.action, evento.actor_id, evento.scope, evento.created_by_rule, evento.system_rule),
                         ('CREATE', usuario.pk, f'account:{usuario.public_id}', '', ''))
        porcampo = {c['field']: c['after'] for c in evento.changes}
        self.assertEqual((porcampo['phone_verified'], porcampo['email_verified'], porcampo['status']), (False, False, 'ACTIVE'))
        guardado = todas_las_filas()
        for secreto in (SECRETOS[0], usuario.password, '+523312009999', '3312009999', 'qa-audit@example.invalid'):
            self.assertNotIn(secreto, guardado)


class AtomicidadTests(BaseAuditoria):
    def test_si_la_auditoria_no_se_guarda_el_hecho_se_revierte_aunque_se_capture_el_error(self):
        with transaction.atomic():
            Animal.objects.filter(pk=self.animal.pk).update(observations='No debe quedar')
            try:
                registrar_auditoria(
                    ambito=ambito_rancho(self.rancho), recurso=self.animal, accion='ANNUL', actor=self.trabajadora,
                    version_antes=1, version_despues=2, motivo='corto',
                )
            except MotivoInvalido:
                pass  # Un llamador descuidado no logra confirmar el hecho sin su rastro.
        self.animal.refresh_from_db()
        self.assertEqual(self.animal.observations, '')
        self.assertEqual(Auditoria.objects.count(), 0)

    def test_limite_documentado_un_atomic_interno_solo_para_la_auditoria_deja_el_hecho(self):
        """Fija el límite del README: set_rollback solo alcanza el bloque atómico en curso.

        Si quien llama aísla la auditoría en un atomic() interno y captura el error, el bloque
        exterior confirma el hecho sin rastro. Por eso el hecho y su auditoría deben compartir
        el mismo bloque, como hace update_versioned.
        """
        with transaction.atomic():
            Animal.objects.filter(pk=self.animal.pk).update(observations='Queda sin rastro')
            try:
                with transaction.atomic():
                    registrar_auditoria(
                        ambito=ambito_rancho(self.rancho), recurso=self.animal, accion='ANNUL',
                        actor=self.trabajadora, version_antes=1, version_despues=2, motivo='corto',
                    )
            except MotivoInvalido:
                pass
        self.animal.refresh_from_db()
        self.assertEqual(self.animal.observations, 'Queda sin rastro')
        self.assertEqual(Auditoria.objects.count(), 0)

    def test_cambios_invalidos_del_contexto_revierten_el_hecho(self):
        contexto = ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.trabajadora)
        for antes, despues in (({'x': None}, {'x': timedelta(days=1)}), ({'x; y': None}, {'x; y': 1}),
                               ({}, {f'c{i}': i for i in range(101)})):
            with self.subTest(antes=list(antes)[:1]):
                with transaction.atomic():
                    Animal.objects.filter(pk=self.animal.pk).update(observations='No debe quedar')
                    try:
                        contexto.registrar(self.animal, antes=antes, despues=despues, version_antes=1, version_despues=2)
                    except AuditoriaInvalida:
                        pass
                self.animal.refresh_from_db()
                self.assertEqual(self.animal.observations, '')

    def test_falla_de_la_base_al_guardar_revierte_la_edicion_versionada(self):
        contexto = ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.trabajadora)
        with mock.patch.object(audit, '_insertar', side_effect=IntegrityError('falla sintética de auditoría')):
            with self.assertRaises(IntegrityError):
                with transaction.atomic():
                    update_versioned(Animal.objects.all(), self.animal.pk, base_version=1,
                                     changes={'observations': 'No debe quedar'}, auditoria=contexto)
        self.animal.refresh_from_db()
        self.assertEqual((self.animal.observations, self.animal.version), ('', 1))
        self.assertEqual(Auditoria.objects.count(), 0)

    def test_parto_sin_auditoria_no_se_confirma(self):
        payload = {
            'effective_date': '2026-11-10', 'responsible': self.trabajadora, 'custodian': self.trabajadora,
            'offspring': [{'client_ref': str(uuid.uuid4()), 'folio': 'AUD-CRIA-1', 'sex': 'FEMALE',
                           'breed_code': 'PELIBUEY', 'birth_condition': 'LIVE', 'birth_weight': '3.50'}],
        }
        with mock.patch.object(audit, '_insertar', side_effect=IntegrityError('falla sintética de auditoría')):
            with self.assertRaises(PersistenceError):
                create_birth_atomic(author=self.trabajadora, device_id=uuid.uuid4(), ranch=self.rancho,
                                    mother=self.animal, payload=payload, operation_id=uuid.uuid4())
        self.assertEqual((Parto.objects.count(), Operacion.objects.count(), Auditoria.objects.count()), (0, 0, 0))

    def test_edicion_sin_cambio_efectivo_no_audita_y_conflicto_no_fabrica_version(self):
        contexto = ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.trabajadora)
        update_versioned(Animal.objects.all(), self.animal.pk, base_version=1, changes={'observations': ''}, auditoria=contexto)
        self.assertEqual(Auditoria.objects.count(), 0)
        with self.assertRaises(VersionConflict):
            update_versioned(Animal.objects.all(), self.animal.pk, base_version=7,
                             changes={'observations': 'x'}, auditoria=contexto)
        self.assertEqual(Auditoria.objects.count(), 0)

    def test_sin_contexto_update_versioned_se_comporta_igual(self):
        anterior = Animal.objects.values_list('updated_by_id', flat=True).get(pk=self.animal.pk)
        update_versioned(Animal.objects.all(), self.animal.pk, base_version=1, changes={'observations': 'Sin contexto'})
        self.animal.refresh_from_db()
        self.assertEqual((self.animal.observations, self.animal.version, self.animal.updated_by_id),
                         ('Sin contexto', 2, anterior))
        self.assertEqual(Auditoria.objects.count(), 0)


class PartoYAltasAuditadasTests(BaseAuditoria):
    def payload(self, **extra):
        return {
            'effective_date': '2026-11-10', 'responsible': self.duena, 'custodian': self.trabajadora,
            'offspring': [{'client_ref': '00000000-0000-4000-8000-000000006006', 'folio': 'AUD-CRIA-1',
                           'sex': 'FEMALE', 'breed_code': 'PELIBUEY', 'birth_condition': 'LIVE', 'birth_weight': '3.50'}],
            **extra,
        }

    def test_alta_factual_sin_motivo_inventado_y_reintentos_sin_otro_evento(self):
        operacion_id = uuid.uuid4()
        for _ in range(5):
            parto_id, version, operacion = create_birth_atomic(
                author=self.trabajadora, device_id=uuid.uuid4(), ranch=self.rancho, mother=self.animal,
                payload=self.payload(), operation_id=operacion_id,
            )
        evento = Auditoria.objects.get()
        self.assertEqual((evento.action, evento.resource_type, evento.resource_id), ('BIRTH_CREATED', 'Parto', parto_id))
        self.assertEqual((evento.before_version, evento.after_version, evento.operation_id), (None, 1, operacion.pk))
        self.assertEqual((evento.actor_id, evento.responsable_id, evento.effective_date, evento.effective_time),
                         (self.trabajadora.pk, self.duena.pk, date(2026, 11, 10), None))
        self.assertEqual(evento.reason, '')
        self.assertIsNone(Parto.objects.get(pk=parto_id).effective_time)
        self.assertIsNone(json.loads(fila_cruda(evento.pk))['effective_time'])
        cria = Parto.objects.get(pk=parto_id).crias.get().animal_id
        self.assertEqual({c['field']: c['after'] for c in evento.changes}, {
            'mother': str(self.animal.pk), 'effective_date': '2026-11-10', 'registration_kind': 'CURRENT',
            'status': 'CONFIRMED', 'crias': [str(cria)],
        })
        self.assertNotIn('Registro de parto', todas_las_filas())

    def test_hora_efectiva_conocida_es_el_mismo_instante_en_el_parto_y_en_la_bitacora(self):
        # 18:30 de Ciudad de México del 10 de noviembre: el instante cae en el día 11 en UTC.
        instante = datetime(2026, 11, 11, 0, 30, tzinfo=dt_timezone.utc)
        operacion_id = uuid.uuid4()
        for _ in range(3):
            parto_id, _version, _operacion = create_birth_atomic(
                author=self.trabajadora, device_id=uuid.uuid4(), ranch=self.rancho, mother=self.animal,
                payload=self.payload(effective_time='18:30:00-06:00'), operation_id=operacion_id,
            )
        parto = Parto.objects.get(pk=parto_id)
        evento = Auditoria.objects.get()
        self.assertEqual(parto.effective_time, instante)
        self.assertEqual(evento.effective_time, parto.effective_time)
        self.assertIsNotNone(evento.effective_time.utcoffset())
        self.assertEqual((evento.effective_date, parto.effective_date), (date(2026, 11, 10), date(2026, 11, 10)))
        # Lo guardado en la base, no solo lo que quedó en memoria.
        self.assertEqual(json.loads(fila_cruda(evento.pk))['effective_time'], '2026-11-11T00:30:00+00:00')
        cambio = {c['field']: c for c in evento.changes}['effective_time']
        self.assertIsNone(cambio['before'])
        self.assertEqual(datetime.fromisoformat(cambio['after'].replace('Z', '+00:00')), instante)

    def test_hora_efectiva_desconocida_queda_ausente_en_el_parto_y_en_la_bitacora(self):
        # Hora nula explícita; la clave omitida la cubre la prueba del alta factual.
        parto_id, _version, _operacion = create_birth_atomic(
            author=self.trabajadora, device_id=uuid.uuid4(), ranch=self.rancho, mother=self.animal,
            payload=self.payload(effective_time=None), operation_id=uuid.uuid4(),
        )
        parto = Parto.objects.get(pk=parto_id)
        evento = Auditoria.objects.get()
        self.assertIsNone(parto.effective_time)
        self.assertIsNone(evento.effective_time)
        self.assertIsNone(json.loads(fila_cruda(evento.pk))['effective_time'])
        self.assertEqual(evento.effective_date, date(2026, 11, 10))
        self.assertNotIn('effective_time', {c['field'] for c in evento.changes})

    def test_hora_efectiva_invalida_no_deja_parto_ni_evento(self):
        from apps.reproduction.services import ValidationError as BirthValidationError

        for invalida in ('18:30', '18:30:00', '2026-11-10T18:30:00Z', 1830):
            with self.subTest(hora=invalida), self.assertRaises(BirthValidationError):
                create_birth_atomic(
                    author=self.trabajadora, device_id=uuid.uuid4(), ranch=self.rancho, mother=self.animal,
                    payload=self.payload(effective_time=invalida), operation_id=uuid.uuid4(),
                )
        self.assertEqual((Parto.objects.count(), Auditoria.objects.count()), (0, 0))

    def test_motivo_escrito_se_conserva_y_motivo_invalido_rechaza_sin_escrituras(self):
        create_birth_atomic(author=self.trabajadora, device_id=uuid.uuid4(), ranch=self.rancho, mother=self.animal,
                            payload=self.payload(reason='  Gestación previa no documentada  '), operation_id=uuid.uuid4())
        self.assertEqual(Auditoria.objects.get().reason, 'Gestación previa no documentada')
        from apps.reproduction.services import ValidationError as BirthValidationError

        with self.assertRaises(BirthValidationError) as error:
            create_birth_atomic(
                author=self.trabajadora, device_id=uuid.uuid4(), ranch=self.rancho, mother=self.animal,
                payload=self.payload(reason='x' * 1001, offspring=[{**self.payload()['offspring'][0],
                                                                    'folio': 'AUD-CRIA-2', 'client_ref': str(uuid.uuid4())}]),
                operation_id=uuid.uuid4(),
            )
        self.assertEqual(error.exception.details[0]['field'], 'reason')
        self.assertEqual((Parto.objects.count(), Auditoria.objects.count()), (1, 1))

    def test_folio_medicion_e_identificador_se_auditan_en_su_transaccion(self):
        estancia = EstanciaAnimal.objects.get(animal=self.animal)
        folio = create_folio_for_stay(author=self.duena, stay=estancia, ranch=self.rancho, folio='AUD-F-1',
                                      valid_from=timezone.now())
        medicion = create_measurement(author=self.duena, animal=self.animal, stay=estancia, type='WEIGHT',
                                      value=Decimal('41.25'), unit='kg', effective_date='2026-11-10', responsible=self.trabajadora)
        identificador = create_identifier(author=self.duena, animal=self.animal, ranch=self.rancho, tipo='TAG',
                                          valor='000123', emisor='RANCHO', valid_from=timezone.now())
        for registro, tipo, campo, valor in ((folio, 'FolioEstancia', 'folio', 'AUD-F-1'),
                                             (medicion, 'Medicion', 'value', '41.25'),
                                             (identificador, 'IdentificadorAnimal', 'valor', '000123')):
            with self.subTest(tipo=tipo):
                evento = Auditoria.objects.get(resource_id=registro.pk)
                self.assertEqual((evento.action, evento.resource_type, evento.actor_id, evento.scope),
                                 ('CREATE', tipo, self.duena.pk, f'ranch:{self.rancho.pk}'))
                self.assertEqual((evento.before_version, evento.after_version, evento.reason), (None, 1, ''))
                self.assertEqual({c['field']: c['after'] for c in evento.changes}[campo], valor)
        with mock.patch.object(audit, '_insertar', side_effect=IntegrityError('falla sintética de auditoría')):
            with self.assertRaises(IntegrityError):
                create_measurement(author=self.duena, animal=self.animal, stay=estancia, type='WEIGHT',
                                   value=Decimal('42.00'), unit='kg', effective_date='2026-11-11', responsible=self.duena)
        self.assertFalse(self.animal.mediciones.filter(value=Decimal('42.00')).exists())


# ------------------------------------------------------------------------- base de datos


class RestriccionesBaseTests(BaseAuditoria):
    """Cada restricción se provoca con SQL directo, sin pasar por Python."""

    def fila(self, **cambios):
        fila = {
            'id': str(uuid.uuid4()), 'created_at': timezone.now(), 'updated_at': timezone.now(),
            'created_by_id': self.trabajadora.pk, 'created_by_type': 'USER', 'created_by_rule': '',
            'updated_by_id': self.trabajadora.pk, 'version': 1, 'scope': f'ranch:{self.rancho.pk}',
            'resource_type': 'Animal', 'resource_id': str(self.animal.pk), 'action': 'UPDATE',
            'actor_type': 'USER', 'actor_id': self.trabajadora.pk, 'system_rule': '',
            'before_version': 1, 'after_version': 2, 'changes': '[]', 'reason': '',
        }
        fila.update(cambios)
        return fila

    def insertar(self, **cambios):
        fila = self.fila(**cambios)
        columnas = ', '.join(fila)
        marcas = ', '.join(['%s'] * len(fila))
        with transaction.atomic():
            with connection.cursor() as cursor:
                cursor.execute(f'INSERT INTO core_auditoria ({columnas}) VALUES ({marcas})', list(fila.values()))
        return fila['id']

    def assert_rechaza(self, nombre, **cambios):
        with self.assertRaises(IntegrityError) as error:
            self.insertar(**cambios)
        self.assertEqual(restriccion(error.exception), nombre)

    def test_fila_valida_se_acepta_y_recorded_at_lo_fija_la_base(self):
        evento = self.insertar(recorded_at=datetime(2000, 1, 1, tzinfo=dt_timezone.utc))
        self.assertGreater(Auditoria.objects.get(pk=evento).recorded_at, timezone.now() - timedelta(minutes=5))

    def test_actor_incoherente(self):
        nombre = 'auditoria_actor_coherente'
        self.assert_rechaza(nombre, actor_id=None, created_by_id=None, updated_by_id=None)
        self.assert_rechaza(nombre, system_rule='contacto_verificado_por_otra_cuenta', created_by_rule='contacto_verificado_por_otra_cuenta')
        self.assert_rechaza(nombre, actor_type='SYSTEM', created_by_type='SYSTEM')
        sistema = {'actor_type': 'SYSTEM', 'created_by_type': 'SYSTEM', 'actor_id': None, 'created_by_id': None, 'updated_by_id': None}
        self.assert_rechaza(nombre, **sistema)
        self.assert_rechaza(nombre, **sistema, system_rule='Regla Libre', created_by_rule='Regla Libre')
        self.assert_rechaza(nombre, actor_type='ADMIN', created_by_type='ADMIN')
        self.insertar(**sistema, system_rule='contacto_verificado_por_otra_cuenta', created_by_rule='contacto_verificado_por_otra_cuenta')

    def test_metadatos_de_base_registro_incoherentes(self):
        nombre = 'auditoria_metadatos_coherentes'
        self.assert_rechaza(nombre, created_by_id=self.duena.pk)
        self.assert_rechaza(nombre, updated_by_id=self.duena.pk)
        self.assert_rechaza(nombre, created_by_id=None)
        self.assert_rechaza(nombre, created_by_rule='create_birth_atomic')

    def test_versiones_incoherentes(self):
        nombre = 'auditoria_versiones_coherentes'
        self.assert_rechaza(nombre, before_version=2, after_version=2)
        self.assert_rechaza(nombre, before_version=3, after_version=2)
        self.assert_rechaza(nombre, before_version=1, after_version=None)
        self.assert_rechaza(nombre, before_version=0, after_version=1)
        self.assert_rechaza(nombre, action='GRANT', before_version=None, after_version=0)
        self.assert_rechaza(nombre, action='CREATE', before_version=1, after_version=2)
        self.assert_rechaza(nombre, action='BIRTH_CREATED', before_version=None, after_version=None)
        for accion in ('UPDATE', 'CORRECT', 'PHONE_VERIFIED'):
            with self.subTest(accion=accion):
                self.assert_rechaza(nombre, action=accion, reason=MOTIVO, before_version=None, after_version=2)
        self.insertar(action='CREATE', before_version=None, after_version=1)
        self.insertar(action='GRANT', before_version=None, after_version=1)

    def test_accion_ambito_y_tipo_con_forma_invalida(self):
        for accion in ('update', 'DROP TABLE', 'X', '9UPDATE', 'UPDATE;'):
            with self.subTest(accion=accion):
                self.assert_rechaza('auditoria_accion_codigo', action=accion)
        for ambito in ('rancho A', f'ranch:{str(self.rancho.pk).upper()}', f'farm:{self.rancho.pk}',
                       f'ranch:{self.rancho.pk};', 'ranch:', f' ranch:{self.rancho.pk}'):
            with self.subTest(ambito=ambito):
                self.assert_rechaza('auditoria_ambito_tipado', scope=ambito)
        for tipo in ('core_auditoria', 'Animal;', 'animal', 'A'):
            with self.subTest(tipo=tipo):
                self.assert_rechaza('auditoria_tipo_recurso', resource_type=tipo)

    def test_motivo(self):
        for sucio in (' con espacios ', '\tMotivo largo de prueba\n', 'Motivo con salto\r\n', '\u000bvertical'):
            with self.subTest(motivo=sucio):
                self.assert_rechaza('auditoria_motivo_recortado', reason=sucio)
        for accion in sorted(ACCIONES_CON_MOTIVO):
            with self.subTest(accion=accion):
                self.assert_rechaza('auditoria_motivo_requerido', action=accion, reason='')
                self.assert_rechaza('auditoria_motivo_requerido', action=accion, reason='corto')
        original = self.insertar()
        self.assert_rechaza('auditoria_motivo_compensacion', compensates_id=original, before_version=2, after_version=3)
        sistema = {'actor_type': 'SYSTEM', 'created_by_type': 'SYSTEM', 'actor_id': None, 'created_by_id': None,
                   'updated_by_id': None, 'system_rule': 'contacto_verificado_por_otra_cuenta',
                   'created_by_rule': 'contacto_verificado_por_otra_cuenta'}
        self.assert_rechaza('auditoria_motivo_compensacion', compensates_id=original, before_version=2, after_version=3, **sistema)
        self.insertar(action='ANNUL', reason=MOTIVO)

    def test_forma_tamano_y_secretos_de_changes(self):
        for cambios in ('{}', '"texto"'):
            with self.subTest(cambios=cambios):
                # PostgreSQL comprueba las CHECK en orden alfabético: puede saltar primero la de forma.
                with self.assertRaises(IntegrityError) as error:
                    self.insertar(changes=cambios)
                self.assertIn(restriccion(error.exception), {'auditoria_cambios_forma', 'auditoria_cambios_lista'})
        for cambios in ('[1]', '[{"field": "x"}]', '[{"field": 1, "before": 1, "after": 2}]',
                        '[{"field": "x", "before": 1, "after": 2, "changed": true}]',
                        '[{"field": "x", "changed": true, "redacted": "OTRA"}]',
                        '[{"field": "x", "changed": true, "redacted": "SENSITIVE", "before": 1}]'):
            with self.subTest(cambios=cambios):
                self.assert_rechaza('auditoria_cambios_forma', changes=cambios)
        for cambios in ('[{"field": "password", "before": "a", "after": "b"}]',
                        '[{"field": "datos", "before": null, "after": {"api_key": "k"}}]',
                        '[{"field": "datos", "before": [{"nivel": {"client_secret": "s"}}], "after": null}]'):
            with self.subTest(cambios=cambios):
                self.assert_rechaza('auditoria_cambios_sin_secretos', changes=cambios)
        enorme = json.dumps([{'field': 'x', 'before': None, 'after': 'a' * 100_001}])
        self.assert_rechaza('auditoria_cambios_tamano', changes=enorme)
        self.insertar(changes='[{"field": "password", "changed": true, "redacted": "SENSITIVE"}, '
                              '{"field": "datos", "before": null, "after": {"token": {"redacted": "SENSITIVE"}, "n": 1}}]')

    def test_compensacion_del_mismo_recurso_una_sola_vez(self):
        self.assert_rechaza('auditoria_version_fija', version=2)
        propio = str(uuid.uuid4())
        self.assert_rechaza('auditoria_compensa_mismo_recurso', id=propio, compensates_id=propio, reason=MOTIVO)
        original = self.insertar()
        otro_animal = crear_animal(self.trabajadora, self.rancho)
        otro_rancho = crear_rancho(self.duena, 'Rancho QA B')
        self.assert_rechaza('auditoria_compensa_mismo_recurso', compensates_id=original, reason=MOTIVO,
                            resource_id=str(otro_animal.pk), before_version=2, after_version=3)
        self.assert_rechaza('auditoria_compensa_mismo_recurso', compensates_id=original, reason=MOTIVO,
                            scope=f'ranch:{otro_rancho.pk}', before_version=2, after_version=3)
        self.assert_rechaza('auditoria_compensa_mismo_recurso', compensates_id=str(uuid.uuid4()), reason=MOTIVO)
        self.insertar(compensates_id=original, reason=MOTIVO, before_version=2, after_version=3)
        self.assert_rechaza('uniq_auditoria_compensacion_unica', compensates_id=original, reason=MOTIVO,
                            before_version=3, after_version=4)

    def test_un_evento_por_operacion_recurso_y_accion(self):
        operacion = crear_operacion(self.trabajadora, self.rancho)
        self.insertar(operation_id=operacion.pk)
        self.assert_rechaza('uniq_auditoria_evento_por_operacion', operation_id=operacion.pk)


class InmutabilidadTests(BaseAuditoria):
    def setUp(self):
        self.operacion = crear_operacion(self.trabajadora, self.rancho)
        self.registro = self.evento(operacion=self.operacion, responsable=self.duena)
        self.foto = fila_cruda(self.registro.pk)

    def assert_intacta(self):
        self.assertEqual(fila_cruda(self.registro.pk), self.foto)

    def nuevo(self):
        return Auditoria(
            scope=f'ranch:{self.rancho.pk}', resource_type='Animal', resource_id=self.animal.pk, action='NO_PUBLICADA',
            actor_type='USER', actor=self.trabajadora, created_by=self.trabajadora, created_by_type='USER',
            updated_by=self.trabajadora, before_version=1, after_version=2,
            changes=[{'field': 'password', 'before': 'a', 'after': SECRETOS[0]}],
        )

    def test_vias_del_orm(self):
        instancia = Auditoria.objects.get(pk=self.registro.pk)
        instancia.reason = 'Reescrito'
        datos = {'scope': f'ranch:{self.rancho.pk}', 'resource_type': 'Animal', 'resource_id': self.animal.pk,
                 'action': 'NO_PUBLICADA', 'actor_type': 'USER', 'actor': self.trabajadora}
        vias = {
            'save': lambda: instancia.save(),
            'save_update_fields': lambda: instancia.save(update_fields=['reason']),
            'save_force_update': lambda: instancia.save(force_update=True),
            'save_base_force_update': lambda: instancia.save_base(force_update=True),
            'nuevo_save': lambda: self.nuevo().save(),
            'nuevo_save_base': lambda: self.nuevo().save_base(force_insert=True),
            'delete': lambda: instancia.delete(),
            'create': lambda: Auditoria.objects.create(**datos),
            'get_or_create': lambda: Auditoria.objects.get_or_create(**datos),
            'acreate': lambda: async_to_sync(Auditoria.objects.acreate)(**datos),
            'aupdate': lambda: async_to_sync(Auditoria.objects.filter(pk=self.registro.pk).aupdate)(reason='x'),
            'queryset_update': lambda: Auditoria.objects.filter(pk=self.registro.pk).update(reason='Reescrito'),
            'queryset_delete': lambda: Auditoria.objects.filter(pk=self.registro.pk).delete(),
            'all_delete': lambda: Auditoria.objects.all().delete(),
            'bulk_update': lambda: Auditoria.objects.bulk_update([instancia], ['reason']),
            'bulk_create': lambda: Auditoria.objects.bulk_create([self.nuevo()]),
            'bulk_create_update_conflicts': lambda: Auditoria.objects.bulk_create(
                [instancia], update_conflicts=True, unique_fields=['id'], update_fields=['reason']),
            'update_or_create': lambda: Auditoria.objects.update_or_create(pk=self.registro.pk, defaults={'reason': 'x'}),
            'raw_delete': lambda: Auditoria.objects.filter(pk=self.registro.pk)._raw_delete(connection.alias),
            'base_manager_update': lambda: Auditoria._base_manager.filter(pk=self.registro.pk).update(reason='x'),
            'base_manager_delete': lambda: Auditoria._base_manager.filter(pk=self.registro.pk).delete(),
            'base_manager_create': lambda: Auditoria._base_manager.create(**datos),
            'default_manager_update': lambda: Auditoria._default_manager.filter(pk=self.registro.pk).update(reason='x'),
        }
        for nombre, via in vias.items():
            with self.subTest(via=nombre):
                with self.assertRaises(AuditoriaInmutable):
                    with transaction.atomic():
                        via()
                self.assert_intacta()
        self.assertEqual(Auditoria.objects.count(), 1)
        self.assertNotIn(SECRETOS[0], todas_las_filas())

    def test_sql_directo_update_delete_y_upsert(self):
        for sentencia in (
            "UPDATE core_auditoria SET reason = 'Reescrito' WHERE id = %s",
            'UPDATE core_auditoria SET after_version = after_version + 1 WHERE id = %s',
            'UPDATE core_auditoria SET actor_id = NULL WHERE id = %s',
            'DELETE FROM core_auditoria WHERE id = %s',
            "INSERT INTO core_auditoria SELECT * FROM core_auditoria WHERE id = %s "
            "ON CONFLICT (id) DO UPDATE SET reason = 'Reescrito por upsert'",
        ):
            with self.subTest(sentencia=sentencia[:60]):
                with self.assertRaises(ProgrammingError) as error:
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute(sentencia, [self.registro.pk])
                self.assertEqual(sqlstate(error.exception), '42501')
                self.assertIn('core_auditoria_inmutable', str(error.exception))
                self.assert_intacta()
        with self.assertRaises(ProgrammingError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute('DELETE FROM core_auditoria')
        self.assert_intacta()

    def test_modo_replica_no_desactiva_los_disparadores(self):
        with self.assertRaises(ProgrammingError) as error:
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute('SET LOCAL session_replication_role = replica')
                    cursor.execute("UPDATE core_auditoria SET reason = 'Reescrito en réplica' WHERE id = %s", [self.registro.pk])
        if es_superusuario():
            # La cuenta podía activar el modo réplica: el disparador ENABLE ALWAYS igual rechaza.
            self.assertIn('core_auditoria_inmutable', str(error.exception))
        else:
            self.assertEqual(sqlstate(error.exception), '42501')  # ni siquiera puede activar el modo
        self.assert_intacta()
        with connection.cursor() as cursor:
            cursor.execute("SELECT tgname, tgenabled FROM pg_trigger WHERE tgrelid = 'core_auditoria'::regclass AND NOT tgisinternal")
            self.assertEqual(dict(cursor.fetchall()), {'core_auditoria_sin_cambios': 'A', 'core_auditoria_alta': 'A'})

    def test_borrar_usuario_u_operacion_referenciados_no_toca_la_auditoria(self):
        for objeto in (self.trabajadora, self.duena, self.operacion):
            with self.subTest(objeto=type(objeto).__name__):
                with self.assertRaises(ProtectedError):
                    with transaction.atomic():
                        type(objeto).objects.filter(pk=objeto.pk).delete()
                self.assert_intacta()
        for tabla, llave in ((User._meta.db_table, self.trabajadora.pk), (User._meta.db_table, self.duena.pk),
                             (Operacion._meta.db_table, self.operacion.pk)):
            with self.subTest(tabla=tabla, llave=str(llave)):
                with self.assertRaises(IntegrityError):
                    with transaction.atomic():
                        with connection.cursor() as cursor:
                            cursor.execute('SET CONSTRAINTS ALL IMMEDIATE')
                            cursor.execute(f'DELETE FROM {tabla} WHERE id = %s', [llave])
                self.assert_intacta()

    def test_ninguna_llave_borra_o_altera_en_cascada(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT conname, confdeltype, confupdtype FROM pg_constraint "
                "WHERE contype = 'f' AND (conrelid = 'core_auditoria'::regclass OR confrelid = 'core_auditoria'::regclass)"
            )
            llaves = cursor.fetchall()
        self.assertGreaterEqual(len(llaves), 6)
        for nombre, al_borrar, al_actualizar in llaves:
            with self.subTest(llave=nombre):
                self.assertIn(al_borrar, ('a', 'r'))      # NO ACTION / RESTRICT: nunca CASCADE ni SET NULL
                self.assertIn(al_actualizar, ('a', 'r'))
        for campo in Auditoria._meta.get_fields():
            if campo.is_relation and campo.many_to_one:
                self.assertIs(campo.remote_field.on_delete, models.PROTECT, campo.name)
        from django.apps import apps

        for modelo in apps.get_models():
            for campo in modelo._meta.get_fields():
                if getattr(campo, 'related_model', None) is Auditoria and campo.concrete and campo.many_to_one:
                    self.assertIs(campo.remote_field.on_delete, models.PROTECT, f'{modelo.__name__}.{campo.name}')

    def test_disparadores_instalados_y_truncate_fuera_de_su_alcance(self):
        with connection.cursor() as cursor:
            cursor.execute(
                "SELECT tgname, tgtype FROM pg_trigger WHERE tgrelid = 'core_auditoria'::regclass AND NOT tgisinternal"
            )
            disparadores = dict(cursor.fetchall())
        self.assertEqual(set(disparadores), {'core_auditoria_sin_cambios', 'core_auditoria_alta'})
        # tgtype: 1 fila, 2 antes, 4 alta, 8 borrado, 16 cambio, 32 truncate.
        self.assertEqual(disparadores['core_auditoria_sin_cambios'] & (8 | 16), 8 | 16)
        self.assertEqual(disparadores['core_auditoria_alta'] & 4, 4)
        # TRUNCATE no se bloquea aquí (lo usan TransactionTestCase y flush); es pendiente de OPS.
        self.assertTrue(all(tipo & 32 == 0 for tipo in disparadores.values()))


# ------------------------------------------------------------------------- rastro (criterio 3)


class RastroCorreccionTests(BaseAuditoria):
    """Corrección y su compensación sobre una ficha real (REGLAS 3.4; DOC-003 §1.7.17)."""

    def test_correccion_y_compensacion_conservan_ambas(self):
        ambito = ambito_rancho(self.rancho)
        primera = update_versioned(
            Animal.objects.all(), self.animal.pk, base_version=1, changes={'color_code': 'NEGRO'},
            auditoria=ContextoAuditoria(ambito=ambito, actor=self.trabajadora, accion='CORRECT', motivo=MOTIVO),
        )
        correccion = Auditoria.objects.get(resource_id=self.animal.pk)
        self.assertEqual((correccion.action, correccion.actor_id, correccion.scope, correccion.reason),
                         ('CORRECT', self.trabajadora.pk, ambito.scope, MOTIVO))
        self.assertEqual((correccion.before_version, correccion.after_version), (1, 2))
        self.assertEqual(correccion.changes, [{'field': 'color_code', 'before': 'BLANCO', 'after': 'NEGRO'}])
        self.assertEqual((primera.version, primera.updated_by_id), (2, self.trabajadora.pk))
        foto = fila_cruda(correccion.pk)

        with self.assertRaises(MotivoInvalido):
            ContextoAuditoria(ambito=ambito, actor=self.duena, accion='CORRECT', compensa=correccion)
        revertida = update_versioned(
            Animal.objects.all(), self.animal.pk, base_version=2, changes={'color_code': 'BLANCO'},
            auditoria=ContextoAuditoria(ambito=ambito, actor=self.duena, accion='CORRECT', compensa=correccion,
                                        motivo='Se revierte la corrección: el color original era correcto'),
        )
        compensacion = Auditoria.objects.get(compensates=correccion)
        self.assertEqual((compensacion.before_version, compensacion.after_version, compensacion.actor_id), (2, 3, self.duena.pk))
        self.assertEqual(compensacion.changes, [{'field': 'color_code', 'before': 'NEGRO', 'after': 'BLANCO'}])
        self.assertEqual(revertida.version, 3)
        self.assertEqual(fila_cruda(correccion.pk), foto)
        self.assertEqual(list(Auditoria.objects.filter(resource_id=self.animal.pk).order_by('after_version')
                              .values_list('after_version', flat=True)), [2, 3])
        assert_no_modificable(self, [correccion, compensacion])

    def test_correccion_sin_motivo_no_aplica_el_cambio(self):
        with self.assertRaises(MotivoInvalido):
            update_versioned(
                Animal.objects.all(), self.animal.pk, base_version=1, changes={'color_code': 'NEGRO'},
                auditoria=ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.trabajadora, accion='CORRECT'),
            )
        self.animal.refresh_from_db()
        self.assertEqual((self.animal.color_code, self.animal.version), ('BLANCO', 1))
        self.assertEqual(Auditoria.objects.count(), 0)

    def test_compensacion_de_otro_recurso_se_rechaza_sin_aplicar(self):
        otro = crear_animal(self.trabajadora, self.rancho)
        with transaction.atomic():
            ajena = registrar_auditoria(ambito=ambito_rancho(self.rancho), recurso=otro, accion='CREATE',
                                        actor=self.trabajadora, version_despues=1)
        with self.assertRaises(AuditoriaInvalida):
            update_versioned(
                Animal.objects.all(), self.animal.pk, base_version=1, changes={'color_code': 'NEGRO'},
                auditoria=ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.duena, accion='CORRECT',
                                            motivo=MOTIVO, compensa=ajena),
            )
        self.animal.refresh_from_db()
        self.assertEqual(self.animal.color_code, 'BLANCO')


class RastroPermisoTests(BaseAuditoria):
    """Concesión, cambio y revocación sobre un Vinculo real (CONTRATOS §1.6.4; DOC-003 §1.7.16)."""

    def conceder(self):
        with transaction.atomic():
            vinculo = Vinculo.objects.create(
                user=self.trabajadora, scope_type='RANCH', ranch=self.rancho, profile='WORKER',
                permissions=['animals.read', 'births.create'], valid_from=timezone.now(),
                created_by=self.duena, created_by_type='USER', updated_by=self.duena,
            )
            evento = registrar_auditoria(
                ambito=ambito_rancho(self.rancho), recurso=vinculo, accion='GRANT', actor=self.duena,
                version_despues=vinculo.version, antes={},
                despues={'status': vinculo.status, 'permissions': vinculo.permissions, 'profile': vinculo.profile},
            )
        return vinculo, evento

    def test_cambio_de_permisos_exige_motivo(self):
        vinculo, _ = self.conceder()
        with self.assertRaises(MotivoInvalido):
            ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.duena, accion='CHANGE_PERMISSIONS')
        update_versioned(
            Vinculo.objects.all(), vinculo.pk, base_version=1,
            changes={'permissions': ['animals.read'], 'access_revision': 2},
            auditoria=ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.duena,
                                        accion='CHANGE_PERMISSIONS', motivo='Ya no registra partos en este rancho'),
        )
        cambio = Auditoria.objects.get(action='CHANGE_PERMISSIONS')
        self.assertIn({'field': 'permissions', 'before': ['animals.read', 'births.create'], 'after': ['animals.read']},
                      cambio.changes)

    def test_revocar_no_borra_ni_altera_la_concesion_ni_la_autoria(self):
        vinculo, concesion = self.conceder()
        foto = fila_cruda(concesion.pk)
        self.assertEqual(concesion.changes[0], {'field': 'permissions', 'before': None, 'after': ['animals.read', 'births.create']})
        motivo = 'Termina la temporada de trabajo en el rancho'
        with self.assertRaises(MotivoInvalido):
            ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.duena, accion='REVOKE')
        revocado = update_versioned(
            Vinculo.objects.all(), vinculo.pk, base_version=1,
            changes={'status': 'REVOKED', 'permissions': [], 'revocation_reason': motivo,
                     'valid_until': datetime(2026, 11, 21, 12, 0, tzinfo=dt_timezone.utc), 'access_revision': 2},
            auditoria=ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.duena, accion='REVOKE', motivo=motivo),
        )
        revocacion = Auditoria.objects.get(action='REVOKE')
        self.assertEqual((revocacion.reason, revocacion.before_version, revocacion.after_version), (motivo, 1, 2))
        self.assertEqual({c['field']: (c['before'], c['after']) for c in revocacion.changes}, {
            'access_revision': (1, 2), 'permissions': (['animals.read', 'births.create'], []),
            'revocation_reason': ('', motivo), 'status': ('ACTIVE', 'REVOKED'),
            'valid_until': (None, '2026-11-21T12:00:00+00:00'),
        })
        self.assertEqual(fila_cruda(concesion.pk), foto)
        self.assertEqual(Auditoria.objects.filter(resource_id=vinculo.pk).count(), 2)
        revocado.refresh_from_db()
        self.assertEqual((revocado.created_by_id, revocado.user_id, revocado.status), (self.duena.pk, self.trabajadora.pk, 'REVOKED'))
        assert_no_modificable(self, [concesion, revocacion])
        # Retirar al usuario de un rancho no puede borrar su cuenta ni su autoría.
        with self.assertRaises(ProtectedError):
            with transaction.atomic():
                User.objects.filter(pk=self.duena.pk).delete()


class RastroResolucionTests(BaseAuditoria):
    """Resolución, rechazo y cancelación de una solicitud (A-13; REGLAS 3.4).

    No existe el modelo Solicitud: el recurso es una referencia tipada; el ámbito sí es real.
    """

    def registrar(self, solicitud, **extra):
        with transaction.atomic():
            return registrar_auditoria(ambito=ambito_rancho(self.rancho), recurso=solicitud, actor=self.duena, **extra)

    def test_resolver_rechazar_y_cancelar_con_motivo_y_resolucion(self):
        aprobada, rechazada, cancelada = (Recurso('Solicitud', uuid.uuid4()) for _ in range(3))
        resolucion = uuid.uuid4()
        with self.assertRaises(MotivoInvalido):
            self.registrar(aprobada, accion='RESOLVE', resolution_id=resolucion)
        aprobacion = self.registrar(
            aprobada, accion='RESOLVE', resolution_id=resolucion, motivo='Aprobada: la evidencia respalda el cambio',
            version_antes=1, version_despues=2, antes={'status': 'PENDING'}, despues={'status': 'APPROVED'},
        )
        self.assertEqual((aprobacion.resolution_id, aprobacion.reason), (resolucion, 'Aprobada: la evidencia respalda el cambio'))
        with self.assertRaises(MotivoInvalido):
            self.registrar(rechazada, accion='RESOLVE', motivo='No', version_antes=1, version_despues=2)
        rechazo = self.registrar(rechazada, accion='RESOLVE', resolution_id=uuid.uuid4(),
                                 motivo='Rechazada: falta la fotografía del parto', version_antes=1, version_despues=2,
                                 antes={'status': 'PENDING'}, despues={'status': 'REJECTED'})
        self.assertEqual(rechazo.changes, [{'field': 'status', 'before': 'PENDING', 'after': 'REJECTED'}])
        with self.assertRaises(MotivoInvalido):
            self.registrar(cancelada, accion='CANCEL', version_antes=1, version_despues=2)
        cancelacion = self.registrar(cancelada, accion='CANCEL', motivo='El solicitante corrigió la captura',
                                     version_antes=1, version_despues=2,
                                     antes={'status': 'PENDING'}, despues={'status': 'CANCELLED'})
        # Una resolución no se reabre ni se borra; revertirla es una compensación del mismo recurso.
        with self.assertRaises(AuditoriaInvalida):
            self.registrar(rechazada, accion='RESOLVE', compensa=aprobacion, motivo=MOTIVO, version_antes=2, version_despues=3)
        assert_no_modificable(self, [aprobacion, rechazo, cancelacion])


class RastroAnulacionTests(BaseAuditoria):
    """Anulación de una ficha real (REGLAS 7.1 y 7.2; A-14, A-26)."""

    def test_anular_conserva_original_ficha_y_referencias(self):
        with transaction.atomic():
            ficha = crear_animal(self.trabajadora, self.rancho)
            alta = registrar_auditoria(
                ambito=ambito_rancho(self.rancho), recurso=ficha, accion='CREATE', actor=self.trabajadora,
                version_despues=1, antes={}, despues={'sex': 'FEMALE', 'registry_status': 'PROVISIONAL'},
            )
        foto = fila_cruda(alta.pk)
        estancia = EstanciaAnimal.objects.get(animal=ficha)
        motivo = 'Cría capturada dos veces por error del capturista'
        with self.assertRaises(MotivoInvalido):
            ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.duena, accion='ANNUL', compensa=alta)
        anulada = update_versioned(
            Animal.objects.all(), ficha.pk, base_version=1, changes={'registry_status': 'ANNULLED'},
            auditoria=ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.duena, accion='ANNUL',
                                        motivo=motivo, compensa=alta),
        )
        anulacion = Auditoria.objects.get(action='ANNUL')
        self.assertEqual((anulacion.compensates_id, anulacion.reason, anulacion.before_version, anulacion.after_version),
                         (alta.pk, motivo, 1, 2))
        self.assertEqual(anulacion.changes, [{'field': 'registry_status', 'before': 'PROVISIONAL', 'after': 'ANNULLED'}])
        self.assertEqual(fila_cruda(alta.pk), foto)
        self.assertTrue(Animal.objects.filter(pk=ficha.pk, registry_status='ANNULLED').exists())
        self.assertEqual(anulada.estancias.get().pk, estancia.pk)
        self.assertEqual(list(Auditoria.objects.filter(resource_id=ficha.pk).order_by('after_version')
                              .values_list('action', flat=True)), ['CREATE', 'ANNUL'])
        # Repetir la anulación no la duplica: el alta ya está compensada (REGLAS 7.2).
        with self.assertRaises(AuditoriaInvalida):
            update_versioned(
                Animal.objects.all(), ficha.pk, base_version=2, changes={'observations': 'Segundo intento'},
                auditoria=ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=self.duena, accion='ANNUL',
                                            motivo=motivo, compensa=alta),
            )
        assert_no_modificable(self, [alta, anulacion])
        with self.assertRaises(ProgrammingError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute('DELETE FROM core_auditoria WHERE id = %s', [alta.pk])


def assert_no_modificable(prueba, eventos):
    for evento in eventos:
        foto = fila_cruda(evento.pk)
        for via in (lambda e=evento: Auditoria.objects.filter(pk=e.pk).update(reason='Reescrito por error'),
                    lambda e=evento: Auditoria.objects.get(pk=e.pk).delete()):
            with prueba.assertRaises(AuditoriaInmutable):
                with transaction.atomic():
                    via()
        for sentencia in ("UPDATE core_auditoria SET reason = 'Reescrito por error' WHERE id = %s",
                          'DELETE FROM core_auditoria WHERE id = %s'):
            with prueba.assertRaises(ProgrammingError):
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute(sentencia, [evento.pk])
        prueba.assertEqual(fila_cruda(evento.pk), foto)


# ------------------------------------------------------------------------- rutas y código


def patrones(lista, prefijo=''):
    for patron in lista:
        if isinstance(patron, URLResolver):
            yield from patrones(patron.url_patterns, prefijo + str(patron.pattern))
        elif isinstance(patron, URLPattern):
            yield prefijo + str(patron.pattern), patron.callback


ESCRITURA_DE_AUDITORIA = re.compile(
    r'\bAuditoria\s*\(|\bAuditoria\s*\.\s*(objects|_base_manager|_default_manager)\s*\.\s*'
    r'(a?create|a?get_or_create|a?update_or_create|a?bulk_create|a?bulk_update|update|delete|filter\([^)]*\)\s*\.\s*(update|delete))'
    r'|core_auditoria'
)


class RutasSinEscrituraDeAuditoriaTests(SimpleTestCase):
    """La lectura de auditoría existe; ninguna ruta permite editarla o borrarla."""

    def test_ninguna_ruta_ni_vista_toca_la_auditoria(self):
        vistas = list(patrones(rutas_producto))
        self.assertTrue(vistas)
        for ruta, vista in vistas:
            with self.subTest(ruta=ruta):
                if ruta.startswith('admin/'):
                    continue
                clase = getattr(vista, 'view_class', None) or getattr(vista, 'cls', None)
                if clase is None:
                    continue
                for atributo in ('queryset', 'model'):
                    objetivo = getattr(clase, atributo, None)
                    modelo = getattr(objetivo, 'model', objetivo)
                    self.assertIsNot(modelo, Auditoria)
                serializador = getattr(clase, 'serializer_class', None)
                meta = getattr(serializador, 'Meta', None)
                self.assertIsNot(getattr(meta, 'model', None), Auditoria)
        audit = resolve(f'/api/v1/ranches/{uuid.uuid4()}/audit-events/')
        history = resolve(f'/api/v1/ranches/{uuid.uuid4()}/animals/{uuid.uuid4()}/history/')
        self.assertTrue(audit.func.view_class.__name__.endswith('AuditEventsView'))
        self.assertTrue(history.func.view_class.__name__.endswith('HistoryView'))
        for ruta in ('/api/v1/audit-events/', '/api/v1/history/', '/api/audit-events/',
                     f'/api/v1/animals/{uuid.uuid4()}/history/'):
            with self.subTest(ruta=ruta), self.assertRaises(Resolver404):
                resolve(ruta)

    def test_ningun_modulo_del_producto_escribe_auditoria_fuera_del_servicio(self):
        permitidos = {RAIZ / 'apps' / 'auditing' / nombre for nombre in ('services.py', 'models.py')}
        revisados = 0
        for carpeta in ('apps', 'config'):
            for archivo in (RAIZ / carpeta).rglob('*.py'):
                if archivo in permitidos or 'migrations' in archivo.parts or archivo.name.startswith('test'):
                    continue
                if archivo.name == 'settings_ensayo.py':
                    continue
                revisados += 1
                with self.subTest(archivo=str(archivo.relative_to(RAIZ))):
                    self.assertIsNone(ESCRITURA_DE_AUDITORIA.search(archivo.read_text(encoding='utf-8')))
        self.assertGreater(revisados, 10)
        # El detector sí reconoce una escritura.
        self.assertIsNotNone(ESCRITURA_DE_AUDITORIA.search('Auditoria.objects.create(scope="x")'))
        self.assertIsNotNone(ESCRITURA_DE_AUDITORIA.search('Auditoria.objects.filter(pk=1).update(reason="x")'))

    def test_el_admin_no_expone_la_auditoria(self):
        self.assertNotIn(Auditoria, admin.site._registry)


# ------------------------------------------------------------------------- transacciones reales


class TransaccionRealTests(TransactionTestCase):
    def setUp(self):
        self.duena = crear_usuario('qa-tx-duena')
        self.rancho = crear_rancho(self.duena)
        self.animal = crear_animal(self.duena, self.rancho)

    def test_fuera_de_transaccion_es_error_de_programacion(self):
        self.assertFalse(connection.in_atomic_block)
        with self.assertRaises(AuditoriaFueraDeTransaccion):
            registrar_auditoria(ambito=ambito_rancho(self.rancho), recurso=self.animal, accion='UPDATE',
                                actor=self.duena, version_antes=1, version_despues=2)
        self.assertEqual(Auditoria.objects.count(), 0)

    def test_ediciones_simultaneas_del_mismo_campo_dejan_un_evento(self):
        escritores = 6
        cuentas = [crear_usuario(f'qa-tx-escritor-{i}') for i in range(escritores)]
        barrera = threading.Barrier(escritores, timeout=20)

        def editar(i):
            try:
                barrera.wait()
                contexto = ContextoAuditoria(ambito=ambito_rancho(self.rancho), actor=cuentas[i])
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '15s'")
                    update_versioned(Animal.objects.all(), self.animal.pk, base_version=1,
                                     changes={'observations': f'Edición {i}'}, auditoria=contexto)
                return i, None
            except VersionConflict as exc:
                return i, exc
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=escritores) as grupo:
            resultados = list(grupo.map(editar, range(escritores)))
        ganadores = [i for i, error in resultados if error is None]
        self.assertEqual(len(ganadores), 1, resultados)
        self.assertTrue(all(isinstance(e, VersionConflict) for i, e in resultados if i not in ganadores))
        evento = Auditoria.objects.get()
        self.assertEqual((evento.before_version, evento.after_version, evento.actor_id),
                         (1, 2, cuentas[ganadores[0]].pk))
        self.assertEqual(evento.changes, [{'field': 'observations', 'before': '', 'after': f'Edición {ganadores[0]}'}])
        self.animal.refresh_from_db()
        self.assertEqual((self.animal.version, self.animal.observations), (2, f'Edición {ganadores[0]}'))

    def test_reintento_simultaneo_de_la_misma_operacion_no_choca(self):
        """A inserta y aún no confirma; B registra el mismo evento: espera, no choca y lo reutiliza."""
        operacion = crear_operacion(self.duena, self.rancho)
        insertado, liberar = threading.Event(), threading.Event()

        def datos():
            return {'ambito': ambito_rancho(self.rancho), 'recurso': self.animal, 'accion': 'UPDATE',
                    'actor': self.duena, 'version_antes': 1, 'version_despues': 2, 'operacion': operacion,
                    'antes': {'observations': ''}, 'despues': {'observations': 'Reintento'}, 'request_id': uuid.uuid4()}

        def primera():
            try:
                with transaction.atomic():
                    evento = registrar_auditoria(**datos())
                    insertado.set()
                    liberar.wait(15)
                return evento.pk
            finally:
                connections.close_all()

        def segunda():
            try:
                insertado.wait(15)
                threading.Timer(1.0, liberar.set).start()
                inicio = time.monotonic()
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '15s'")
                    evento = registrar_auditoria(**datos())
                return evento.pk, time.monotonic() - inicio
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as grupo:
            fa, fb = grupo.submit(primera), grupo.submit(segunda)
            pk_a, (pk_b, espera) = fa.result(timeout=30), fb.result(timeout=30)
        self.assertEqual(pk_a, pk_b)
        self.assertGreater(espera, 0.5)  # la segunda esperó a que la primera confirmara
        self.assertEqual(Auditoria.objects.filter(operation=operacion).count(), 1)

    def test_flush_y_truncate_de_prueba_siguen_funcionando(self):
        with transaction.atomic():
            registrar_auditoria(ambito=ambito_rancho(self.rancho), recurso=self.animal, accion='UPDATE',
                                actor=self.duena, version_antes=1, version_despues=2)
        self.assertEqual(Auditoria.objects.count(), 1)
        call_command('flush', interactive=False, verbosity=0)
        self.assertEqual(Auditoria.objects.count(), 0)


class MigracionTests(TransactionTestCase):
    """La migración 0003 con filas previas de usuario y de sistema, y su reversión."""

    anterior = [('core', '0002_scope_foreign_keys')]
    nueva = [('core', '0003_auditoria_inmutable')]

    def tearDown(self):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(executor.loader.graph.leaf_nodes())
        super().tearDown()

    def migrar(self, destino):
        executor = MigrationExecutor(connection)
        executor.loader.build_graph()
        executor.migrate(destino)
        return executor.loader.project_state(destino).apps

    def test_filas_previas_quedan_validas_y_la_reversion_las_restaura(self):
        apps = self.migrar(self.anterior)
        Auditoria0002 = apps.get_model('core', 'Auditoria')
        # accounts no se revierte: sus filas se crean con el modelo vigente y se enlazan por llave.
        persona = User.objects.create_user(username='qa-migracion')
        otra = User.objects.create_user(username='qa-migracion-otra')
        rancho_id = uuid.uuid4()

        def parto(motivo, regla='create_birth_atomic'):
            # Lo que escribía create_birth_atomic antes de API-055, con el motivo tal como llegaba.
            return Auditoria0002.objects.create(
                scope=f'ranch:{rancho_id}', resource_type='Parto', resource_id=uuid.uuid4(), action='BIRTH_CREATED',
                actor_type='USER', actor_id=persona.pk, recorded_at=timezone.now(), after_version=1,
                reason=motivo, created_by_id=persona.pk, created_by_type='USER',
                created_by_rule=regla, updated_by_id=persona.pk,
            )

        filas = {
            'parto': parto('Registro de parto'),
            'parto_espacios': parto(' Gestación previa '),
            'parto_tabulador': parto('\tGestación previa no documentada\n'),
            'parto_vacio': parto('   '),
            'parto_largo': parto('Motivo de 1000 caracteres ' + 'x' * 974),
            'cuenta': Auditoria0002.objects.create(
                scope=f'account:{persona.public_id}', resource_type='Usuario', resource_id=persona.public_id,
                action='CREATE', actor_type='USER', actor_id=persona.pk, recorded_at=timezone.now(), after_version=1,
                created_by_id=persona.pk, created_by_type='USER', created_by_rule='registro_cuenta', updated_by_id=persona.pk,
            ),
            'verificado': Auditoria0002.objects.create(
                scope=f'account:{persona.public_id}', resource_type='Usuario', resource_id=persona.public_id,
                action='PHONE_VERIFIED', actor_type='USER', actor_id=persona.pk, recorded_at=timezone.now(),
                before_version=1, after_version=2, created_by_id=persona.pk, created_by_type='USER',
                created_by_rule='verificacion_contacto', updated_by_id=persona.pk,
            ),
            'correo': Auditoria0002.objects.create(
                scope=f'account:{persona.public_id}', resource_type='Usuario', resource_id=persona.public_id,
                action='EMAIL_VERIFIED', actor_type='USER', actor_id=persona.pk, recorded_at=timezone.now(),
                before_version=2, after_version=3, created_by_id=persona.pk, created_by_type='USER',
                created_by_rule='verificacion_contacto', updated_by_id=persona.pk,
            ),
            'sistema': Auditoria0002.objects.create(
                scope=f'account:{otra.public_id}', resource_type='Usuario', resource_id=otra.public_id,
                action='PHONE_VERIFICATION_REVOKED', actor_type='SYSTEM', actor=None, recorded_at=timezone.now(),
                before_version=2, after_version=3, created_by=None, created_by_type='SYSTEM',
                created_by_rule='contacto_verificado_por_otra_cuenta', updated_by=None,
            ),
            'sistema_correo': Auditoria0002.objects.create(
                scope=f'account:{otra.public_id}', resource_type='Usuario', resource_id=otra.public_id,
                action='EMAIL_VERIFICATION_REVOKED', actor_type='SYSTEM', actor=None, recorded_at=timezone.now(),
                before_version=3, after_version=4, created_by=None, created_by_type='SYSTEM',
                created_by_rule='contacto_verificado_por_otra_cuenta', updated_by=None,
            ),
        }

        self.migrar(self.nueva)
        with connection.cursor() as cursor:
            cursor.execute('SELECT id, actor_type, system_rule, created_by_rule, reason, changes::text FROM core_auditoria')
            despues = {fila[0]: fila[1:] for fila in cursor.fetchall()}
        self.assertEqual(len(despues), len(filas))
        for clave in ('sistema', 'sistema_correo'):
            self.assertEqual(despues[filas[clave].pk],
                             ('SYSTEM', 'contacto_verificado_por_otra_cuenta', 'contacto_verificado_por_otra_cuenta', '', '[]'))
        for clave in ('parto', 'parto_espacios', 'parto_tabulador', 'parto_vacio', 'parto_largo', 'cuenta', 'verificado', 'correo'):
            self.assertEqual(despues[filas[clave].pk][:3], ('USER', '', ''), clave)
        self.assertEqual(despues[filas['parto'].pk][3], 'Registro de parto')
        self.assertEqual(despues[filas['parto_espacios'].pk][3], 'Gestación previa')
        self.assertEqual(despues[filas['parto_tabulador'].pk][3], 'Gestación previa no documentada')
        self.assertEqual(despues[filas['parto_vacio'].pk][3], '')
        self.assertEqual(len(despues[filas['parto_largo'].pk][3]), 1000)
        with self.assertRaises(ProgrammingError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("UPDATE core_auditoria SET reason = 'x' WHERE id = %s", [filas['cuenta'].pk])

        self.migrar(self.anterior)
        with connection.cursor() as cursor:
            cursor.execute('SELECT id, created_by_rule, reason FROM core_auditoria')
            revertidas = {fila[0]: fila[1:] for fila in cursor.fetchall()}
            cursor.execute("SELECT count(*) FROM pg_trigger WHERE tgname LIKE 'core_auditoria_%%'")
            self.assertEqual(cursor.fetchone()[0], 0)
            cursor.execute(
                "SELECT count(*) FROM information_schema.columns WHERE table_name = 'core_auditoria' "
                "AND column_name IN ('system_rule', 'changes', 'compensates_id')"
            )
            self.assertEqual(cursor.fetchone()[0], 0)
        self.assertEqual({k: revertidas[f.pk][0] for k, f in filas.items()}, {
            'parto': 'create_birth_atomic', 'parto_espacios': 'create_birth_atomic',
            'parto_tabulador': 'create_birth_atomic', 'parto_vacio': 'create_birth_atomic',
            'parto_largo': 'create_birth_atomic', 'cuenta': 'registro_cuenta',
            'verificado': 'verificacion_contacto', 'correo': 'verificacion_contacto',
            'sistema': 'contacto_verificado_por_otra_cuenta', 'sistema_correo': 'contacto_verificado_por_otra_cuenta',
        })
        # Documentado: los espacios quitados al motivo no se restauran al revertir.
        self.assertEqual(revertidas[filas['parto_espacios'].pk][1], 'Gestación previa')
        # Sin los disparadores la tabla vuelve a admitir cambios (estado de 0002).
        with connection.cursor() as cursor:
            cursor.execute("UPDATE core_auditoria SET reason = 'Revertida' WHERE id = %s", [filas['cuenta'].pk])
            self.assertEqual(cursor.rowcount, 1)
        self.migrar(self.nueva)
        self.assertEqual(json.loads(fila_cruda(filas['sistema'].pk))['system_rule'], 'contacto_verificado_por_otra_cuenta')
