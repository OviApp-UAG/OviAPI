"""Rutas de ENSAYO que ejercitan controles reales de core a través del servidor WSGI.

Solo las monta ``config.settings_ensayo``. Cada ruta llama al componente real
(``create_birth_atomic``, ``update_versioned``, restricciones del esquema); la traducción de
errores de dominio a HTTP es propia del ensayo porque el producto aún no expone esas rutas.
No se crean hilos propios: los hilos son los del servidor (Gunicorn gthread o el de ensayo).
"""

import datetime
import logging
import os
import platform
import threading
import time
import uuid
from importlib import metadata

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import DatabaseError, connection, transaction
from rest_framework import serializers
from rest_framework.exceptions import ValidationError as DRFValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.auditing.services import ContextoAuditoria, ambito_rancho
from apps.core.exceptions import ERRORS, error_payload
from apps.core.models import (
    Animal, Auditoria, AuditoriaInmutable, CriaParto, FolioEstancia, Medicion, Operacion, Parto, Ranch, Vinculo,
)
from apps.core.responses import request_id_for
from apps.reproduction.reservation_models import BirthReservation, BirthReview
from apps.reproduction.services import BirthDomainError, create_birth_atomic
from apps.core.versioning import BaseVersionField, update_versioned

from . import servidor_info
from .autenticacion import AutenticacionEnsayo
from .datos import CUENTAS_VERIFICACION

logger = logging.getLogger(__name__)

PAUSA_MAXIMA_MS = 200
CAMPOS_PARTO = (
    'mother_id', 'ranch_id', 'effective_date', 'effective_time', 'registration_kind',
    'pregnancy_id', 'evidence_pending', 'reason', 'offspring',
)


class VistaEnsayo(APIView):
    authentication_classes = [AutenticacionEnsayo]
    permission_classes = [IsAuthenticated]
    versioning_class = None


def pausa_de(valor):
    """Pausa acotada (0-200 ms) para forzar solapamiento entre peticiones."""
    if valor in (None, ''):
        return 0.0
    try:
        milisegundos = int(valor)
    except (TypeError, ValueError):
        raise DRFValidationError({'pausa_ms': ['Se requiere un entero.']}, code='invalid_format')
    if not 0 <= milisegundos <= PAUSA_MAXIMA_MS:
        raise DRFValidationError({'pausa_ms': [f'Usa de 0 a {PAUSA_MAXIMA_MS} ms.']}, code='out_of_range')
    return milisegundos / 1000


def uuid_o_none(valor):
    try:
        return uuid.UUID(str(valor))
    except (TypeError, ValueError, AttributeError):
        return None


def rancho_de(cuenta):
    return Vinculo.objects.filter(
        user=cuenta, status='ACTIVE', scope_type='RANCH',
    ).values_list('ranch_id', flat=True).first()


def respuesta_error(request, estado, codigo, detalles=None):
    respuesta = Response(error_payload(request, codigo, detalles), status=estado)
    # Evita que APIErrorMiddleware reemplace el cuerpo ya normalizado.
    respuesta._ovi_normalized_error = True
    return respuesta


def error_de_dominio(request, exc):
    codigo = exc.code if exc.code in ERRORS else 'CONFLICT'
    if codigo == 'INTERNAL_ERROR':
        logger.error('Error de persistencia en ensayo request_id=%s', request_id_for(request), exc_info=exc)
        return respuesta_error(request, 500, codigo)
    return respuesta_error(request, ERRORS[codigo][0], codigo, exc.details)


def backend_pid():
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_backend_pid()')
        return cursor.fetchone()[0]


class IdentidadView(VistaEnsayo):
    """Identidad por petición, leída al inicio y al final, con una pausa intermedia."""

    def get(self, request):
        cuenta_inicio = request.user.username
        rid_inicio = request_id_for(request)
        rancho_inicio = request.query_params.get('rancho', '')
        marca = request.query_params.get('marca', '')[:64]
        pausa = pausa_de(request.query_params.get('pausa_ms'))
        t_inicio = time.time()
        pid_bd_inicio = backend_pid()
        rancho = uuid_o_none(rancho_inicio)
        vinculado = rancho is not None and Vinculo.objects.filter(
            user=request.user, ranch_id=rancho, status='ACTIVE',
        ).exists()

        time.sleep(pausa)

        cuenta_bd = get_user_model().objects.values_list('username', flat=True).get(pk=request.user.pk)
        pid_bd_final = backend_pid()
        return Response({
            'marca': marca,
            'cuenta_inicio': cuenta_inicio,
            'cuenta_final': request.user.username,
            'cuenta_bd': cuenta_bd,
            'rancho_inicio': rancho_inicio,
            'rancho_final': request.query_params.get('rancho', ''),
            'rancho_vinculado': vinculado,
            'request_id_inicio': rid_inicio,
            'request_id_final': request_id_for(request),
            'pid': os.getpid(),
            'hilo': threading.get_ident(),
            'hilo_nombre': threading.current_thread().name,
            'backend_pid_inicio': pid_bd_inicio,
            'backend_pid_final': pid_bd_final,
            't_inicio': t_inicio,
            't_fin': time.time(),
        })


class PartoView(VistaEnsayo):
    """Parto con crías sobre apps.reproduction.services.create_birth_atomic (A-06, RNF-07, unicidad de folio)."""

    def post(self, request):
        datos = request.data if isinstance(request.data, dict) else {}
        operation_id = uuid_o_none(datos.get('operation_id'))
        device_id = uuid_o_none(datos.get('device_id'))
        if operation_id is None or device_id is None:
            campo = 'operation_id' if operation_id is None else 'device_id'
            return respuesta_error(request, 400, 'VALIDATION_ERROR', [
                {'field': campo, 'code': 'INVALID_FORMAT', 'message': 'Se requiere un UUID.'},
            ])
        rancho_id = rancho_de(request.user)
        madre_id = uuid_o_none(datos.get('mother_id'))
        if rancho_id is None or uuid_o_none(datos.get('ranch_id')) != rancho_id or madre_id is None:
            return respuesta_error(request, 404, 'NOT_FOUND')
        madre = Animal.objects.filter(
            pk=madre_id, estancias__ranch_id=rancho_id, estancias__status='OPEN',
        ).first()
        if madre is None:
            return respuesta_error(request, 404, 'NOT_FOUND')

        payload = {campo: datos[campo] for campo in CAMPOS_PARTO if campo in datos}
        # Autor, responsable y custodio los fija el servidor, nunca el cuerpo.
        payload['responsible'] = request.user
        payload['custodian'] = request.user
        try:
            parto_id, version, operacion = create_birth_atomic(
                author=request.user,
                device_id=device_id,
                ranch=Ranch.objects.get(pk=rancho_id),
                mother=madre,
                payload=payload,
                operation_id=operation_id,
                base_version=None,
            )
        except BirthDomainError as exc:
            return error_de_dominio(request, exc)

        crias = []
        for cria in CriaParto.objects.filter(birth_id=parto_id).order_by('client_ref'):
            folio = FolioEstancia.objects.filter(
                estancia__animal_id=cria.animal_id, status='EFFECTIVE',
            ).values_list('folio', flat=True).first()
            crias.append({'client_ref': str(cria.client_ref), 'animal_id': str(cria.animal_id), 'folio': folio})
        return Response({
            'parto_id': str(parto_id),
            'parto_version': version,
            'operation_id': str(operacion.operation_id),
            'operacion_estado': operacion.status,
            'crias': crias,
        })


class EdicionAnimal(serializers.Serializer):
    base_version = BaseVersionField(write_only=True)
    observations = serializers.CharField(max_length=2000, required=False, allow_blank=True)
    color_code = serializers.CharField(max_length=40, required=False)


def animal_a_dict(animal):
    return {
        'id': str(animal.pk),
        'version': animal.version,
        'observations': animal.observations,
        'color_code': animal.color_code,
    }


class AnimalView(VistaEnsayo):
    """Edición con control de versión optimista sobre apps.core.versioning.update_versioned (A-24)."""

    def animales(self, request):
        return Animal.objects.filter(
            estancias__ranch_id=rancho_de(request.user), estancias__status='OPEN',
        )

    def get(self, request, pk):
        animal = self.animales(request).filter(pk=pk).first()
        if animal is None:
            return respuesta_error(request, 404, 'NOT_FOUND')
        return Response(animal_a_dict(animal))

    def patch(self, request, pk):
        serializer = EdicionAnimal(data=request.data)
        serializer.is_valid(raise_exception=True)
        cambios = dict(serializer.validated_data)
        base_version = cambios.pop('base_version')
        rancho_id = rancho_de(request.user)
        if rancho_id is None:
            return respuesta_error(request, 404, 'NOT_FOUND')
        # API-055: actor, ámbito y request_id los fija el servidor; nunca el cuerpo.
        contexto = ContextoAuditoria(
            ambito=ambito_rancho(rancho_id), actor=request.user, accion='UPDATE',
            request_id=request_id_for(request),
        )
        animal = update_versioned(
            self.animales(request), pk, base_version=base_version, changes=cambios, auditoria=contexto,
        )
        return Response(animal_a_dict(animal))


def instante_utc(valor):
    """Instante en UTC con sufijo Z, o None si no se conoce."""
    if valor is None:
        return None
    return valor.astimezone(datetime.timezone.utc).isoformat().replace('+00:00', 'Z')


def evento_a_dict(evento):
    return {
        'id': str(evento.pk),
        'scope': evento.scope,
        'resource_type': evento.resource_type,
        'resource_id': str(evento.resource_id),
        'action': evento.action,
        'actor_type': evento.actor_type,
        'actor': evento.actor.username if evento.actor_id else None,
        'system_rule': evento.system_rule,
        'before_version': evento.before_version,
        'after_version': evento.after_version,
        'changes': evento.changes,
        'reason': evento.reason,
        'effective_date': evento.effective_date.isoformat() if evento.effective_date else None,
        'effective_time': instante_utc(evento.effective_time),
        'operation_id': str(evento.operation.operation_id) if evento.operation_id else None,
        'request_id': str(evento.request_id) if evento.request_id else None,
        'compensates': str(evento.compensates_id) if evento.compensates_id else None,
    }


def fila_cruda(evento_id):
    """La fila completa tal como está en la base, para comparar antes y después."""
    with connection.cursor() as cursor:
        cursor.execute('SELECT row_to_json(a)::text FROM core_auditoria AS a WHERE a.id = %s', [evento_id])
        fila = cursor.fetchone()
    return fila[0] if fila else None


class AuditoriaInmutableView(VistaEnsayo):
    """Intenta modificar y borrar un evento de auditoría desde el servidor (API-055).

    Cada intento corre en su propia transacción y, si la base lo aceptara, se confirmaría:
    así una protección ausente deja la fila cambiada y el conductor lo detecta. Se intenta
    por SQL directo (UPDATE y DELETE) y por el ORM (save, delete y update del queryset).
    """

    def post(self, request):
        evento_id = uuid_o_none((request.data or {}).get('evento') if isinstance(request.data, dict) else None)
        rancho_id = rancho_de(request.user)
        evento = Auditoria.objects.filter(pk=evento_id).first() if evento_id else None
        if evento is None or rancho_id is None or evento.scope != ambito_rancho(rancho_id).scope:
            return respuesta_error(request, 404, 'NOT_FOUND')
        antes = fila_cruda(evento.pk)
        intentos = {}
        sql = {
            'sql_update': ('UPDATE core_auditoria SET reason = %s, after_version = after_version + 1 WHERE id = %s',
                           ['Texto reescrito por el ensayo', evento.pk]),
            'sql_delete': ('DELETE FROM core_auditoria WHERE id = %s', [evento.pk]),
        }
        for nombre, (sentencia, parametros) in sql.items():
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute(sentencia, parametros)
                        filas = cursor.rowcount
                intentos[nombre] = {'rechazado': False, 'filas': filas}
            except DatabaseError as exc:
                intentos[nombre] = {
                    'rechazado': True,
                    'sqlstate': getattr(exc.__cause__, 'sqlstate', None),
                    'disparador': 'core_auditoria_inmutable' in str(exc),
                }
        orm = {
            'orm_save': lambda e: (setattr(e, 'reason', 'Texto reescrito por el ensayo'), e.save()),
            'orm_delete': lambda e: e.delete(),
            'orm_queryset_update': lambda e: Auditoria.objects.filter(pk=e.pk).update(reason='x'),
            'orm_queryset_delete': lambda e: Auditoria.objects.filter(pk=e.pk).delete(),
        }
        for nombre, accion in orm.items():
            copia = Auditoria.objects.filter(pk=evento.pk).first()
            if copia is None:
                intentos[nombre] = {'rechazado': None, 'nota': 'la fila ya no existe'}
                continue
            try:
                with transaction.atomic():
                    accion(copia)
                intentos[nombre] = {'rechazado': False}
            except AuditoriaInmutable:
                intentos[nombre] = {'rechazado': True, 'error': 'AuditoriaInmutable'}
            except DatabaseError as exc:
                intentos[nombre] = {'rechazado': True, 'sqlstate': getattr(exc.__cause__, 'sqlstate', None)}
        despues = fila_cruda(evento.pk)
        return Response({
            'evento': str(evento.pk), 'intentos': intentos,
            'existe': despues is not None, 'intacta': despues is not None and despues == antes,
        })


class ConteosView(VistaEnsayo):
    """Conteos en base para comprobar efectos (filas creadas o revertidas)."""

    def get(self, request):
        parametros = request.query_params
        totales = {
            'animales': Animal.objects.count(),
            'partos': Parto.objects.count(),
            'crias': CriaParto.objects.count(),
            'folios': FolioEstancia.objects.count(),
            'operaciones': Operacion.objects.count(),
            'mediciones': Medicion.objects.count(),
        }
        datos = {'totales': totales}
        operacion = uuid_o_none(parametros.get('operation_id'))
        if operacion is not None:
            datos['operaciones_con_id'] = Operacion.objects.filter(operation_id=operacion).count()
        madre = uuid_o_none(parametros.get('madre'))
        if madre is not None:
            datos['partos_madre'] = Parto.objects.filter(mother_id=madre).count()
            datos['crias_madre'] = CriaParto.objects.filter(birth__mother_id=madre).count()
            # API-021: capturas del mismo parto que quedaron en revisión, sin animales.
            datos['revisiones_madre'] = BirthReview.objects.filter(mother_id=madre).count()
        reserva = uuid_o_none(parametros.get('reserva'))
        if reserva is not None:
            datos['reserva_estado'] = BirthReservation.objects.filter(pk=reserva).values_list('status', flat=True).first()
        if parametros.get('folio'):
            filas = FolioEstancia.objects.filter(
                folio_normalizado=parametros['folio'].strip().upper(),
            ).exclude(status='ANNULLED')
            datos['folio_por_rancho'] = {
                str(rancho): filas.filter(ranch_id=rancho).count()
                for rancho in filas.values_list('ranch_id', flat=True).distinct()
            }
        recurso = uuid_o_none(parametros.get('auditoria_recurso'))
        if recurso is not None:
            eventos = Auditoria.objects.filter(resource_id=recurso).select_related('actor', 'operation')
            datos['auditoria'] = [evento_a_dict(e) for e in eventos.order_by('recorded_at', 'id')]
            # El hecho tal como quedó en la base, para compararlo con su evento.
            parto = Parto.objects.filter(pk=recurso).values('effective_date', 'effective_time').first()
            if parto is not None:
                datos['parto'] = {
                    'effective_date': parto['effective_date'].isoformat(),
                    'effective_time': instante_utc(parto['effective_time']),
                }
        rancho_afiliaciones = uuid_o_none(parametros.get('afiliaciones_rancho'))
        if rancho_afiliaciones is not None:
            datos['afiliaciones'] = afiliaciones_de(rancho_afiliaciones)
        if parametros.get('clave_canario'):
            from .models import AltaCanario  # Solo existe con la app instalada (settings_ensayo).

            filas = AltaCanario.objects.filter(clave=parametros['clave_canario'])
            datos['canario_filas'] = filas.count()
            datos['canario_pids'] = sorted(set(filas.values_list('pid', flat=True)))
        return Response(datos)


def _eventos_minimos(recurso_id):
    return [
        {'action': e.action, 'actor_type': e.actor_type, 'system_rule': e.system_rule,
         'actor': e.actor.username if e.actor_id else None, 'before_version': e.before_version,
         'after_version': e.after_version}
        for e in Auditoria.objects.filter(resource_id=recurso_id).select_related('actor').order_by('recorded_at', 'id')
    ]


def afiliaciones_de(rancho_id):
    """API-013: estado en base de las afiliaciones de un rancho, sus trámites, eventos y archivo."""
    from apps.core.models import Afiliacion, ArchivoAfiliacion, Solicitud

    filas = []
    for afiliacion in Afiliacion.objects.filter(ranch_id=rancho_id).order_by('created_at', 'id'):
        archivos = list(ArchivoAfiliacion.objects.filter(afiliacion=afiliacion).values_list('pk', 'snapshot_at'))
        filas.append({
            'id': str(afiliacion.pk), 'association_id': str(afiliacion.association_id), 'status': afiliacion.status,
            'version': afiliacion.version, 'ended_at': instante_utc(afiliacion.ended_at),
            'withdrawal_due_at': instante_utc(afiliacion.withdrawal_due_at),
            'archivos': len(archivos),
            'archivo_snapshot_at': instante_utc(archivos[0][1]) if archivos else None,
            'eventos_archivo': _eventos_minimos(archivos[0][0]) if archivos else [],
            'eventos': _eventos_minimos(afiliacion.pk),
            'solicitudes': [
                {'id': str(s.pk), 'kind': s.kind, 'status': s.status, 'resolved_by_rule': s.resolved_by_rule,
                 'eventos': _eventos_minimos(s.pk)}
                for s in Solicitud.objects.filter(afiliacion=afiliacion).order_by('created_at', 'id')
            ],
        })
    return filas


class VerificacionEnsayoView(VistaEnsayo):
    """Estado en base de API-005 para el conductor: códigos entregados, cuentas y desafíos.

    Parámetros (todos opcionales y combinables):
    ``canal`` + ``destino``: último código que ``EntregaEnsayo`` guardó para ese destino y
    cuántos hay; ``usuarios``: lista separada por comas de cuentas de verificación;
    ``desafio``: intentos y estado de un desafío; ``email_prefijo``: cuántas cuentas tienen un
    correo con ese prefijo (altas por la ruta pública).
    """

    def get(self, request):
        from apps.accounts.models import DesafioVerificacion

        from .models import CodigoEnsayo  # Solo existe con la app instalada (settings_ensayo).

        parametros = request.query_params
        User = get_user_model()
        datos = {}
        if parametros.get('canal') and parametros.get('destino'):
            codigos = CodigoEnsayo.objects.filter(canal=parametros['canal'], destino=parametros['destino'])
            ultimo = codigos.order_by('-id').first()
            datos['codigos_entregados'] = codigos.count()
            datos['ultimo_codigo'] = ultimo.codigo if ultimo else None
        if parametros.get('usuarios'):
            nombres = [n for n in parametros['usuarios'].split(',') if n in CUENTAS_VERIFICACION]
            datos['cuentas'] = {}
            for cuenta in User.objects.filter(username__in=nombres).order_by('username'):
                acciones = Auditoria.objects.filter(scope=f'account:{cuenta.public_id}').values_list('action', flat=True)
                conteo = {}
                for accion in acciones:
                    conteo[accion] = conteo.get(accion, 0) + 1
                datos['cuentas'][cuenta.username] = {
                    'version': cuenta.version,
                    'phone_verified': cuenta.phone_verified,
                    'email_verified': cuenta.email_verified,
                    'desafios': DesafioVerificacion.objects.filter(user=cuenta).count(),
                    'auditoria': conteo,
                }
        desafio = uuid_o_none(parametros.get('desafio'))
        if desafio is not None:
            fila = DesafioVerificacion.objects.filter(pk=desafio).values('attempts', 'status').first()
            datos['desafio'] = fila
        if parametros.get('email_prefijo'):
            datos['cuentas_con_prefijo'] = User.objects.filter(email__startswith=parametros['email_prefijo']).count()
        return Response(datos)


def version_de(paquete):
    try:
        return metadata.version(paquete)
    except metadata.PackageNotFoundError:
        return None


class ConfiguracionView(VistaEnsayo):
    """Configuración efectiva del proceso que atiende. Sin secretos ni credenciales."""

    def get(self, request):
        nombre_app = connection.settings_dict.get('OPTIONS', {}).get('application_name', '')
        with connection.cursor() as cursor:
            cursor.execute('SHOW server_version')
            version_pg = cursor.fetchone()[0]
            cursor.execute('SHOW max_connections')
            max_conexiones = int(cursor.fetchone()[0])
            cursor.execute(
                'SELECT count(*) FILTER (WHERE application_name = %s), count(*) '
                'FROM pg_stat_activity WHERE datname = current_database()',
                [nombre_app],
            )
            conexiones_app, conexiones_base = cursor.fetchone()
            cursor.execute('SELECT current_database()')
            base = cursor.fetchone()[0]
            # API-055: privilegios de la cuenta sobre la auditoría, solo para informar.
            cursor.execute(
                "SELECT r.rolsuper, pg_get_userbyid(c.relowner) = current_user, "
                "has_table_privilege(current_user, 'core_auditoria', 'TRUNCATE'), "
                "(SELECT bool_or(pg_get_userbyid(p.proowner) = current_user) FROM pg_proc AS p "
                " WHERE p.proname IN ('core_auditoria_inmutable', 'core_auditoria_alta')) "
                "FROM pg_roles AS r, pg_class AS c "
                "WHERE r.rolname = current_user AND c.oid = 'core_auditoria'::regclass"
            )
            superusuario, duena_tabla, puede_truncate, duena_funcion = cursor.fetchone()
        return Response({
            'servidor': dict(servidor_info.INFO),
            'wsgi': {
                'server_software': request.META.get('SERVER_SOFTWARE', ''),
                'multithread': bool(request.META.get('wsgi.multithread')),
                'multiprocess': bool(request.META.get('wsgi.multiprocess')),
            },
            'pid': os.getpid(),
            'hilo': threading.get_ident(),
            'python': platform.python_version(),
            'python_implementacion': platform.python_implementation(),
            'sistema': platform.platform(),
            'versiones': {
                paquete: version_de(paquete)
                for paquete in ('Django', 'djangorestframework', 'gunicorn', 'psycopg')
            },
            'api005': {
                'privacy_notice_version': settings.PRIVACY_NOTICE_VERSION,
                'verification_delivery_backend': settings.VERIFICATION_DELIVERY_BACKEND,
                'registration_rate_limit_per_hour': settings.REGISTRATION_RATE_LIMIT_PER_HOUR,
                'destination_resend_seconds': settings.VERIFICATION_DESTINATION_RESEND_SECONDS,
                'destination_sends_per_hour': settings.VERIFICATION_DESTINATION_SENDS_PER_HOUR,
                'destination_sends_per_day': settings.VERIFICATION_DESTINATION_SENDS_PER_DAY,
                'trusted_proxy_count': settings.TRUSTED_PROXY_COUNT,
                'debug': settings.DEBUG,
            },
            'base_datos': {
                'motor': connection.settings_dict['ENGINE'],
                'nombre': base,
                'postgresql': version_pg,
                'max_connections': max_conexiones,
                'conn_max_age': connection.settings_dict.get('CONN_MAX_AGE'),
                'conn_health_checks': connection.settings_dict.get('CONN_HEALTH_CHECKS'),
                'application_name': nombre_app,
                'auditoria_privilegios': {
                    'superusuario': superusuario, 'duena_de_la_tabla': duena_tabla,
                    'truncate': puede_truncate, 'duena_de_las_funciones': bool(duena_funcion),
                },
                'conexiones_aplicacion': conexiones_app,
                'conexiones_base_total': conexiones_base,
            },
        })
