"""Afiliación, compartición y baja institucional (API-013; RF-02, RF-03; REGLAS 2.4 y 7.1).

Servicios y reglas sin HTTP. Las vistas (``apps.associations.views``) autorizan con
``apps.associations.policy`` y llaman a estas funciones; los errores de negocio son
``ErrorAfiliacion`` con el código público de ADR-002.

Ciclo de vida (MODELO_DE_DATOS §1.7, «Estados»):

- El dueño pide el alta: ``Afiliacion`` PENDING y ``Solicitud`` AFFILIATION PENDING. No cambia
  nada del rancho ni concede acceso veterinario.
- El administrador aprueba (ACTIVE, ``active_from``) o rechaza (REJECTED). Aprobar cancela las
  demás peticiones de alta pendientes del rancho: solo puede haber una afiliación activa.
- Cualquier dueño pide la baja: WITHDRAWAL_PENDING, ``withdrawal_requested_at`` y
  ``withdrawal_due_at`` (fin del quinto día hábil), ``Solicitud`` WITHDRAWAL PENDING y las
  secciones opcionales (clínica y finanzas) dejan de compartirse.
- La salida surte efecto (ENDED) al confirmarla el administrador o al vencer el plazo. En la
  misma transacción se congela el expediente compartido (``ArchivoAfiliacion``) y se cierran
  los trámites pendientes entre el rancho y esa asociación. Nada se borra.

Vencimiento: una afiliación WITHDRAWAL_PENDING con ``withdrawal_due_at`` cumplido ya se trata
como terminada en toda lectura de las rutas de afiliación (estado efectivo calculado, sin
escribir) y toda acción institucional sobre ella primero la termina de forma atómica e
idempotente (``vencer_si_corresponde``). El comando ``vencer_bajas_afiliacion`` hace lo mismo
para todas. En ambos casos ``ended_at`` es la fecha límite exacta, no el instante en que se
materializa. La política común, ranchos, altas y partos calculan también el corte efectivo;
el comando materializa el expediente y la auditoría sin prolongar el acceso institucional.
"""

import hashlib
import uuid
from dataclasses import dataclass
from datetime import date, datetime, time, timedelta, timezone as dt_timezone
from zoneinfo import ZoneInfo

from django.conf import settings
from django.db import IntegrityError, models, transaction
from django.db.models import Case, F, Q, Value, When
from django.utils import timezone

from apps.animals.models import EstanciaAnimal, FolioEstancia
from apps.auditing.models import Auditoria
from apps.auditing.services import (
    MotivoInvalido, ambito_asociacion, ambito_rancho, normalizar_motivo, registrar_auditoria,
)
from apps.ranches.models import Ranch
from apps.reproduction.models import CriaParto, Parto
from apps.synchronization.models import Operacion
from apps.synchronization.services import fingerprint_payload

from .models import Afiliacion, ArchivoAfiliacion, Association, Solicitud

ZONA_INSTITUCIONAL = ZoneInfo('America/Mexico_City')
DIAS_HABILES_BAJA = 5

#: Catálogo SECTION de las secciones que una afiliación puede compartir. DOC-002 nombra el
#: catálogo pero no publica sus códigos; estos traducen REGLAS 2.4. Las institucionales forman el
#: expediente que concede toda afiliación; las opcionales solo por concesión expresa.
SECCIONES_INSTITUCIONALES = ('IDENTIFICATION', 'INVENTORY', 'BIRTHS', 'FILIATION', 'PROCEDURES')
SECCIONES_OPCIONALES = ('HEALTH', 'FINANCE')
SECCIONES = SECCIONES_INSTITUCIONALES + SECCIONES_OPCIONALES

#: ``affiliation_status`` de DOC-002 §1.6.2.G.
ESTADOS_AFILIACION = ('PENDING', 'ACTIVE', 'REJECTED', 'WITHDRAWAL_PENDING', 'ENDED')
ESTADOS_VIVOS = ('ACTIVE', 'WITHDRAWAL_PENDING')
#: Estados de solicitud de DOC-002 §1.6.2 «Códigos iniciales».
ESTADOS_SOLICITUD = ('PENDING', 'APPROVED', 'REJECTED', 'CANCELLED')
DECISIONES = ('APPROVE', 'REJECT')

REGLA_VENCIMIENTO = 'vencimiento_baja_afiliacion'
REGLA_OTRA_APROBADA = 'afiliacion_aprobada_en_otra_asociacion'
REGLA_CIERRE_SALIDA = 'cierre_tramites_por_salida'

#: Explicación que el sistema deja en la solicitud que cierra (no es un motivo de persona).
EXPLICACIONES_SISTEMA = {
    REGLA_VENCIMIENTO: 'La salida surtió efecto al vencer el plazo de cinco días hábiles sin confirmación.',
    # Visible para la asociación cuya petición se cancela: no revela que el rancho se afilió a otra.
    # La causa exacta queda solo en la bitácora interna (``system_rule``), que no se expone.
    REGLA_OTRA_APROBADA: 'Cancelada por el sistema.',
    REGLA_CIERRE_SALIDA: 'Cerrada por el sistema: la afiliación con esta asociación terminó.',
}

TIPOS_OPERACION = {
    'alta': 'AFFILIATION_REQUEST',
    'resolver': 'AFFILIATION_RESOLVE',
    'baja': 'AFFILIATION_WITHDRAW',
    'confirmar': 'AFFILIATION_CONFIRM_WITHDRAWAL',
}

#: Estado del acuse de cada tipo cuando la operación se aplica (ADR-005 «Acuse y estados»).
#: La baja responde 202: la salida aún no surte efecto, espera la confirmación o el plazo.
ESTADO_ACUSE = {
    TIPOS_OPERACION['alta']: 'CONFIRMED', TIPOS_OPERACION['resolver']: 'CONFIRMED',
    TIPOS_OPERACION['baja']: 'UNDER_REVIEW', TIPOS_OPERACION['confirmar']: 'CONFIRMED',
}
ESTADOS_ACUSE_APLICADO = frozenset(ESTADO_ACUSE.values())

ESQUEMA_ARCHIVO = '1'


# --- Errores ------------------------------------------------------------------------------


class ErrorAfiliacion(Exception):
    """Error de negocio con código público de ADR-002. ``detalles``: [(campo, código)]."""

    codigo = 'INVALID_REQUEST'
    durable = False

    def __init__(self, mensaje='', detalles=None):
        super().__init__(mensaje)
        self.mensaje = mensaje
        self.detalles = list(detalles or [])
        #: ``Operacion`` con el acuse durable de este rechazo o conflicto (ADR-005), si lo hay.
        self.operacion = None


class Validacion(ErrorAfiliacion):
    codigo = 'VALIDATION_ERROR'
    durable = True


class ConflictoEstado(ErrorAfiliacion):
    codigo = 'STATE_CONFLICT'
    durable = True


class ConflictoVersion(ErrorAfiliacion):
    codigo = 'VERSION_CONFLICT'
    durable = True


class ConflictoIdempotencia(ErrorAfiliacion):
    codigo = 'IDEMPOTENCY_CONFLICT'


class ServicioNoDisponible(ErrorAfiliacion):
    codigo = 'SERVICE_UNAVAILABLE'


class _VencidaDuranteLaAccion(Exception):
    """La afiliación venció entre la comprobación previa y el bloqueo: se termina y se informa 409."""

    def __init__(self, afiliacion_id):
        super().__init__()
        self.afiliacion_id = afiliacion_id


ERRORES_DURABLES = {cls.codigo: cls for cls in (Validacion, ConflictoEstado, ConflictoVersion)}

#: Restricciones de la base que solo se alcanzan en una carrera ya cubierta por los bloqueos.
RESTRICCIONES_DE_ESTADO = frozenset({
    'uniq_active_afiliacion_ranch', 'uniq_pending_afiliacion_ranch_association',
    'uniq_pending_alta_ranch_association', 'uniq_solicitud_tipo_por_afiliacion',
    'core_archivoafiliacion_afiliacion_id_key',
})


# --- Tiempo y días hábiles -------------------------------------------------------------


def _ahora(ahora):
    return timezone.now() if ahora is None else ahora


def instante(valor):
    """Instante en UTC con sufijo Z (DOC-002 §1.6.2.B); None se conserva."""
    if valor is None:
        return None
    texto = valor.astimezone(dt_timezone.utc).isoformat()
    return texto[:-6] + 'Z' if texto.endswith('+00:00') else texto


def dias_inhabiles_configurados():
    dias = set()
    for valor in getattr(settings, 'AFFILIATION_NON_WORKING_DAYS', ()) or ():
        dias.add(valor if isinstance(valor, date) else date.fromisoformat(str(valor)))
    return frozenset(dias)


def es_dia_habil(dia, dias_inhabiles):
    return dia.weekday() < 5 and dia not in dias_inhabiles


def fecha_limite_baja(solicitada_en, dias_inhabiles=None, dias=DIAS_HABILES_BAJA):
    """Fin del plazo de baja de cinco días hábiles (REGLAS 2.4).

    Días hábiles: lunes a viernes en America/Mexico_City, sin las fechas de
    ``AFFILIATION_NON_WORKING_DAYS``. El plazo empieza a contar el día hábil siguiente al de la
    solicitud (aunque ese día sea inhábil) y vence al terminar el quinto día hábil, es decir, al
    inicio del día natural siguiente en esa zona. Devuelve un instante con zona.
    """
    if solicitada_en.tzinfo is None:
        raise ValueError('La solicitud de baja requiere un instante con zona.')
    inhabiles = dias_inhabiles_configurados() if dias_inhabiles is None else frozenset(dias_inhabiles)
    dia = solicitada_en.astimezone(ZONA_INSTITUCIONAL).date()
    contados = 0
    while contados < dias:
        dia += timedelta(days=1)
        if es_dia_habil(dia, inhabiles):
            contados += 1
    return datetime.combine(dia + timedelta(days=1), time(0, 0), tzinfo=ZONA_INSTITUCIONAL)


# --- Estado efectivo (lectura sin escribir) ------------------------------------------------


def vencida(afiliacion, ahora=None):
    return (
        afiliacion.status == 'WITHDRAWAL_PENDING' and afiliacion.withdrawal_due_at is not None
        and afiliacion.withdrawal_due_at <= _ahora(ahora)
    )


def estado_efectivo(afiliacion, ahora=None):
    return 'ENDED' if vencida(afiliacion, ahora) else afiliacion.status


def termino_efectivo(afiliacion, ahora=None):
    return afiliacion.withdrawal_due_at if vencida(afiliacion, ahora) else afiliacion.ended_at


def q_viva(ahora, prefijo=''):
    """Afiliación iniciada y sin una baja efectiva al instante consultado."""
    return Q(**{f'{prefijo}active_from__lte': ahora}) & (
        Q(**{f'{prefijo}status': 'ACTIVE'})
        | Q(**{f'{prefijo}status': 'WITHDRAWAL_PENDING', f'{prefijo}withdrawal_due_at__gt': ahora})
    )


def anotar_estado_afiliacion(queryset, ahora):
    return queryset.annotate(estado_efectivo=Case(
        When(status='WITHDRAWAL_PENDING', withdrawal_due_at__lte=ahora, then=Value('ENDED')),
        default=F('status'), output_field=models.CharField(),
    ))


def anotar_estado_solicitud(queryset, ahora):
    """Una baja pendiente cuyo plazo venció ya surtió efecto (APPROVED por el sistema)."""
    return queryset.annotate(estado_efectivo=Case(
        When(kind='WITHDRAWAL', status='PENDING', afiliacion__withdrawal_due_at__lte=ahora, then=Value('APPROVED')),
        default=F('status'), output_field=models.CharField(),
    ))


def normalizar_secciones(codigos):
    """Secciones efectivas en el orden del catálogo: las institucionales siempre (DOC-002
    §1.6.2.C: ``[]`` retira la compartición opcional, no el expediente obligatorio)."""
    pedidas = set(codigos)
    return [s for s in SECCIONES if s in SECCIONES_INSTITUCIONALES or s in pedidas]


def validar_motivo(motivo, campo='motivo'):
    try:
        return normalizar_motivo(motivo, requerido=True)
    except MotivoInvalido as exc:
        raise Validacion('El motivo no es válido.', [(campo, exc.code)]) from exc


# --- Operación central (ADR-005) -------------------------------------------------------


@dataclass
class Resultado:
    estado_http: int
    solicitud: Solicitud
    afiliacion: Afiliacion
    operacion: Operacion
    repetida: bool = False


def recibo(operacion):
    """``meta.receipt`` de ADR-005 para una escritura en línea con resultado durable."""
    return {
        'operation_id': str(operacion.operation_id),
        'status': operacion.status,
        'received_at': instante(operacion.received_at),
        'resource_id': str(operacion.resource_id) if operacion.resource_id else None,
        'resource_version': operacion.resource_version,
    }


def _nombre_restriccion(exc):
    causa = exc.__cause__ or exc
    return getattr(getattr(causa, 'diag', None), 'constraint_name', None)


def _error_guardado(operacion):
    error = operacion.safe_error or {}
    clase = ERRORES_DURABLES.get(error.get('code'), ConflictoEstado)
    detalles = [(d.get('field'), d.get('code')) for d in error.get('details', [])]
    return clase('Resultado registrado de esta operación.', detalles)


#: Estado HTTP de la respuesta inicial de cada tipo (ADR-005 «Acuse y estados»).
ESTADO_HTTP = {
    TIPOS_OPERACION['alta']: 201, TIPOS_OPERACION['resolver']: 200,
    TIPOS_OPERACION['baja']: 202, TIPOS_OPERACION['confirmar']: 200,
}


def _estado_http_registrado(tipo, operacion):
    """Estado HTTP de una repetición: el del acuse vigente de la operación.

    ADR-005: un resultado terminal sin cambios mantiene su estado HTTP; si una revisión cambia
    el resultado «se devuelve o consulta el acuse actualizado con el estado HTTP
    correspondiente». La baja se recibe con 202 (``UNDER_REVIEW``) y, cuando la salida surte
    efecto, su acuse pasa a ``CONFIRMED`` (``_actualizar_acuse_de_baja``): desde entonces la
    repetición responde 200, el estado de una actualización confirmada.
    """
    if tipo == TIPOS_OPERACION['baja'] and operacion.status == 'CONFIRMED':
        return 200
    return ESTADO_HTTP[tipo]


#: Las escrituras de afiliación son en línea y no reciben dispositivo (no usan el ``device_id``
#: de la sesión de API-006 ni la sincronización de API-028), así que guardan ``device_id`` nulo. La restricción ``operation_device_or_online_result`` (API-011,
#: ``core.0004``) exige entonces un resultado en línea no nulo en ``response_data``. Este valor
#: acompaña a la fila solo dentro de la transacción que la crea; al terminar se reemplaza por el
#: resultado durable (``_resultado_en_linea``) o la transacción entera se revierte.
RESULTADO_EN_CURSO = {}


def _resultado_en_linea(*, solicitud=None, afiliacion=None, error=None):
    """Resultado durable de una escritura en línea, guardado en ``Operacion.response_data``.

    No es el cuerpo de la respuesta: una repetición responde con el recurso actual y el acuse de
    esta entrega. Identifica qué produjo la operación (el trámite y su afiliación) o con qué
    error conocido terminó, sin datos personales.
    """
    if error is not None:
        return {'error': error}
    return {'request_id': str(solicitud.pk), 'affiliation_id': str(afiliacion.pk)}


def _registrar_rechazo(operacion, error):
    """Acuse durable de un rechazo o conflicto conocido (ADR-005), en la transacción de la operación."""
    operacion.status = 'CONFLICT' if error.codigo in ('STATE_CONFLICT', 'VERSION_CONFLICT') else 'REJECTED'
    operacion.safe_error = {
        'code': error.codigo,
        'details': [{'field': campo, 'code': codigo} for campo, codigo in error.detalles],
    }
    operacion.response_data = _resultado_en_linea(error=operacion.safe_error)
    operacion.save(update_fields=['status', 'safe_error', 'response_data', 'updated_at'])
    error.operacion = operacion


def _con_operacion(*, actor, operation_id, tipo, rancho_id, contenido, base_version, accion):
    """Ejecuta ``accion(operacion)`` una sola vez por cuenta y ``operation_id`` (ADR-005).

    La operación, el cambio de negocio y la auditoría se confirman juntos. Misma operación y
    mismo contenido: devuelve el resultado durable sin ejecutar de nuevo, también un rechazo o
    conflicto conocido, que se guarda en la misma transacción que la operación (el cambio se
    revierte a un punto de guardado). Contenido distinto: 409 IDEMPOTENCY_CONFLICT. La
    autorización se revisa antes de llegar aquí en cada envío, también en una repetición, y
    ``accion`` la repite con los bloqueos tomados (``_reautorizar``).
    """
    huella = fingerprint_payload({'kind': tipo, 'ranch_id': str(rancho_id), **contenido})
    error = None
    with transaction.atomic():
        operacion, creada = Operacion.objects.get_or_create(
            author=actor, operation_id=operation_id,
            defaults={
                'device_id': None, 'response_data': RESULTADO_EN_CURSO,
                'ranch_id': rancho_id, 'kind': tipo, 'normalized_fingerprint': huella,
                'status': 'RECEIVED', 'received_at': timezone.now(), 'base_version': base_version,
                'created_by': actor, 'created_by_type': 'USER', 'created_by_rule': '', 'updated_by': actor,
            },
        )
        operacion = Operacion.objects.select_for_update().get(pk=operacion.pk)
        if not creada:
            if operacion.normalized_fingerprint != huella:
                raise ConflictoIdempotencia('La operación ya fue recibida con otro contenido.')
            if operacion.status in ESTADOS_ACUSE_APLICADO and operacion.resource_id:
                solicitud = Solicitud.objects.select_related('afiliacion').get(pk=operacion.resource_id)
                return Resultado(
                    _estado_http_registrado(tipo, operacion), solicitud, solicitud.afiliacion, operacion,
                    repetida=True,
                )
            if operacion.safe_error:
                guardado = _error_guardado(operacion)
                guardado.operacion = operacion
                raise guardado
        try:
            with transaction.atomic():
                solicitud, afiliacion, estado = accion(operacion)
        except ErrorAfiliacion as exc:
            if not exc.durable:
                raise
            error = exc
        except IntegrityError as exc:
            if _nombre_restriccion(exc) not in RESTRICCIONES_DE_ESTADO:
                raise
            error = ConflictoEstado('El estado actual impide la operación.')
        except _VencidaDuranteLaAccion as exc:
            # Venció entre la comprobación previa y el bloqueo: se termina por plazo aquí mismo.
            vencer_si_corresponde(exc.afiliacion_id)
            error = ConflictoEstado('La baja ya surtió efecto al vencer el plazo.')
        if error is not None:
            _registrar_rechazo(operacion, error)
        else:
            operacion.status = ESTADO_ACUSE[tipo]
            operacion.resource_id = solicitud.pk
            operacion.resource_version = solicitud.version
            operacion.response_data = _resultado_en_linea(solicitud=solicitud, afiliacion=afiliacion)
            operacion.save(
                update_fields=['status', 'resource_id', 'resource_version', 'response_data', 'updated_at'],
            )
            return Resultado(estado, solicitud, afiliacion, operacion)
    raise error


# --- Utilidades de escritura -----------------------------------------------------------------


def _metadatos(actor, regla):
    if actor is not None:
        return {'created_by': actor, 'created_by_type': 'USER', 'created_by_rule': '', 'updated_by': actor}
    return {'created_by': None, 'created_by_type': 'SYSTEM', 'created_by_rule': regla, 'updated_by': None}


def _guardar(registro, campos, actor):
    registro.version += 1
    registro.updated_by = actor
    registro.save(update_fields=[*campos, 'version', 'updated_by', 'updated_at'])


def _foto(registro, campos):
    """Valores para la auditoría; una cuenta se identifica por ``public_id``, nunca por su llave."""
    valores = {}
    for campo in campos:
        valor = getattr(registro, campo)
        valores[campo] = str(valor.public_id) if hasattr(valor, 'public_id') else valor
    return valores


CAMPOS_AFILIACION = ('status', 'shared_sections', 'active_from', 'withdrawal_requested_at', 'withdrawal_due_at', 'ended_at')
CAMPOS_SOLICITUD = ('status', 'decision', 'resolved_by', 'resolved_by_rule', 'resolved_at', 'resolution_reason')


def _auditar_cambio(*, ambito, registro, accion, antes, version_antes, campos, actor, regla, motivo,
                    operacion, resolucion=None, hora_efectiva=None):
    registrar_auditoria(
        ambito=ambito, recurso=registro, accion=accion, actor=actor, regla_sistema=regla,
        motivo=motivo if actor is not None else '', antes=antes, despues=_foto(registro, campos),
        version_antes=version_antes, version_despues=registro.version,
        operacion=operacion if actor is not None else None,
        resolution_id=resolucion.pk if resolucion is not None else None,
        fecha_efectiva=hora_efectiva.astimezone(ZONA_INSTITUCIONAL).date() if hora_efectiva else None,
        hora_efectiva=hora_efectiva,
    )


def _bloquear(rancho_id):
    """Orden fijo de bloqueos de toda transición de afiliación: Rancho, afiliaciones del rancho
    por identidad y solicitudes del rancho por identidad. ``FOR NO KEY UPDATE`` en el rancho no
    bloquea las altas de otros registros que lo referencian."""
    Ranch.objects.select_for_update(no_key=True).filter(pk=rancho_id).first()
    afiliaciones = {a.pk: a for a in Afiliacion.objects.select_for_update().filter(ranch_id=rancho_id).order_by('id')}
    solicitudes = {
        s.pk: s for s in Solicitud.objects.select_for_update().filter(ranch_id=rancho_id, status='PENDING').order_by('id')
    }
    return afiliaciones, solicitudes


def _reautorizar(autorizar):
    """Repite la autorización de la ruta dentro de la transacción, con los bloqueos ya tomados.

    ADR-004: «Las comprobaciones de una transición sensible se repiten al guardar dentro de la
    operación transaccional». ``autorizar`` es la misma decisión de ``policy`` que la vista ya
    tomó antes de entrar; si ahora deniega (el vínculo o el permiso se retiró entretanto), su
    excepción revierte toda la transacción, también la ``Operacion``: una denegación no deja
    acuse ni cambio.
    """
    if autorizar is not None:
        autorizar()


def _cancelar_por_sistema(solicitud, afiliacion, regla, ahora):
    """Cierra expresamente una petición de alta pendiente (y su afiliación PENDING)."""
    ambito = ambito_asociacion(solicitud.association_id)
    antes_s, version_s = _foto(solicitud, CAMPOS_SOLICITUD), solicitud.version
    solicitud.status = 'CANCELLED'
    solicitud.resolved_by_rule = regla
    solicitud.resolved_at = ahora
    solicitud.resolution_reason = EXPLICACIONES_SISTEMA[regla]
    _guardar(solicitud, ['status', 'resolved_by_rule', 'resolved_at', 'resolution_reason'], None)
    _auditar_cambio(ambito=ambito, registro=solicitud, accion='CANCEL', antes=antes_s, version_antes=version_s,
                    campos=CAMPOS_SOLICITUD, actor=None, regla=regla, motivo='', operacion=None)
    if afiliacion.status == 'PENDING':
        antes_a, version_a = _foto(afiliacion, CAMPOS_AFILIACION), afiliacion.version
        afiliacion.status = 'REJECTED'
        _guardar(afiliacion, ['status'], None)
        _auditar_cambio(ambito=ambito, registro=afiliacion, accion='CANCEL', antes=antes_a, version_antes=version_a,
                        campos=CAMPOS_AFILIACION, actor=None, regla=regla, motivo='', operacion=None)


def _exigir_version_objetivo(solicitud, afiliacion):
    """La afiliación objetivo sigue en la versión con que se pidió el trámite (MODELO_DE_DATOS
    «Solicitud PENDING … versión objetivo vigente» y el caso «Solicitud con versión objetivo ya
    cambiada → Conflicto, sin aplicar ni duplicar resolución»)."""
    if afiliacion.version != solicitud.resource_version:
        raise ConflictoVersion('La afiliación cambió desde que se pidió el trámite.')


# --- Alta ---------------------------------------------------------------------------------


def materializar_vencimientos_del_rancho(rancho_id, ahora=None):
    ahora = _ahora(ahora)
    ids = list(Afiliacion.objects.filter(
        ranch_id=rancho_id, status='WITHDRAWAL_PENDING', withdrawal_due_at__lte=ahora,
    ).values_list('pk', flat=True))
    for afiliacion_id in ids:
        vencer_si_corresponde(afiliacion_id, ahora)


def solicitar_afiliacion(*, actor, rancho, asociacion_id, secciones, terms_version, operation_id, autorizar=None):
    """POST R/affiliations/ (dueño ya autorizado). 201 con la Solicitud PENDING."""
    vigente = getattr(settings, 'AFFILIATION_TERMS_VERSION', '')
    if not vigente:
        # Estado del servicio, no un resultado de negocio de esta operación: no deja acuse.
        raise ServicioNoDisponible('No hay condiciones de afiliación publicadas.')
    secciones_efectivas = normalizar_secciones(secciones)
    materializar_vencimientos_del_rancho(rancho.pk)

    def accion(operacion):
        afiliaciones, _ = _bloquear(rancho.pk)
        _reautorizar(autorizar)
        # Rechazo de negocio con acuse durable, igual que «asociación inexistente».
        if terms_version != vigente:
            raise Validacion('Las condiciones aceptadas no son las vigentes.', [('terms_version', 'INVALID_VALUE')])
        asociacion = Association.objects.filter(pk=asociacion_id).first()
        if asociacion is None:
            raise Validacion('La asociación no existe.', [('association_id', 'INVALID_VALUE')])
        if asociacion.status != 'ACTIVE':
            raise ConflictoEstado('La asociación no admite afiliaciones en su estado actual.')
        if any(a.status in ESTADOS_VIVOS for a in afiliaciones.values()):
            raise ConflictoEstado('El rancho ya tiene una afiliación activa o con salida pendiente.')
        if any(a.status == 'PENDING' and a.association_id == asociacion.pk for a in afiliaciones.values()):
            raise ConflictoEstado('Ya hay una solicitud de afiliación pendiente con esta asociación.')
        ahora = timezone.now()
        afiliacion = Afiliacion.objects.create(
            ranch=rancho, association=asociacion, status='PENDING', shared_sections=secciones_efectivas,
            terms_version=terms_version, requested_by=actor, requested_at=ahora, **_metadatos(actor, ''),
        )
        solicitud = Solicitud.objects.create(
            kind='AFFILIATION', ranch=rancho, association=asociacion, afiliacion=afiliacion,
            resource_version=afiliacion.version,
            proposed_changes=[
                {'field': 'association_id', 'value': str(asociacion.pk)},
                {'field': 'shared_sections', 'value': secciones_efectivas},
                {'field': 'terms_version', 'value': terms_version},
            ],
            status='PENDING', requested_by=actor, requested_at=ahora, **_metadatos(actor, ''),
        )
        ambito = ambito_rancho(rancho)
        for registro, campos in (
            (afiliacion, ('association_id', 'status', 'shared_sections', 'terms_version', 'requested_at')),
            (solicitud, ('kind', 'afiliacion_id', 'resource_version', 'status', 'requested_at')),
        ):
            registrar_auditoria(
                ambito=ambito, recurso=registro, accion='CREATE', actor=actor, operacion=operacion,
                version_despues=registro.version, antes={}, despues={c: getattr(registro, c) for c in campos},
            )
        return solicitud, afiliacion, 201

    return _con_operacion(
        actor=actor, operation_id=operation_id, tipo=TIPOS_OPERACION['alta'], rancho_id=rancho.pk,
        contenido={'association_id': str(asociacion_id), 'shared_sections': secciones_efectivas,
                   'terms_version': terms_version},
        base_version=None, accion=accion,
    )


# --- Resolución del alta ------------------------------------------------------------------


def resolver_solicitud(*, actor, asociacion, solicitud_id, decision, motivo, base_version, operation_id,
                       autorizar=None):
    """POST S/affiliation-requests/{id}/resolve/ (revisor ya autorizado e independiente)."""
    motivo = validar_motivo(motivo)
    previa = Solicitud.objects.get(pk=solicitud_id)
    materializar_vencimientos_del_rancho(previa.ranch_id)

    def accion(operacion):
        afiliaciones, pendientes = _bloquear(previa.ranch_id)
        _reautorizar(autorizar)
        solicitud = Solicitud.objects.select_for_update().get(pk=solicitud_id)
        if solicitud.kind != 'AFFILIATION':
            raise ConflictoEstado('La solicitud no es un alta de afiliación; una baja se confirma por su ruta.')
        if solicitud.status != 'PENDING':
            raise ConflictoEstado('La solicitud ya fue resuelta o cancelada.')
        if solicitud.version != base_version:
            raise ConflictoVersion('La solicitud cambió. Revisa su versión actual.')
        afiliacion = afiliaciones[solicitud.afiliacion_id]
        _exigir_version_objetivo(solicitud, afiliacion)
        ahora = timezone.now()
        if decision == 'APPROVE':
            if Association.objects.filter(pk=asociacion.pk, status='ACTIVE').exists() is False:
                raise ConflictoEstado('La asociación no admite afiliaciones en su estado actual.')
            if any(a.status in ESTADOS_VIVOS for a in afiliaciones.values() if a.pk != afiliacion.pk):
                raise ConflictoEstado('El rancho ya tiene otra afiliación activa.')
        antes_a, version_a = _foto(afiliacion, CAMPOS_AFILIACION), afiliacion.version
        antes_s, version_s = _foto(solicitud, CAMPOS_SOLICITUD), solicitud.version
        if decision == 'APPROVE':
            afiliacion.status, afiliacion.active_from = 'ACTIVE', ahora
            _guardar(afiliacion, ['status', 'active_from'], actor)
            solicitud.status = 'APPROVED'
        else:
            afiliacion.status = 'REJECTED'
            _guardar(afiliacion, ['status'], actor)
            solicitud.status = 'REJECTED'
        solicitud.decision, solicitud.resolved_by, solicitud.resolved_at = decision, actor, ahora
        solicitud.resolution_reason = motivo
        _guardar(solicitud, ['status', 'decision', 'resolved_by', 'resolved_at', 'resolution_reason'], actor)
        ambito = ambito_asociacion(asociacion)
        _auditar_cambio(ambito=ambito, registro=solicitud, accion='RESOLVE', antes=antes_s, version_antes=version_s,
                        campos=CAMPOS_SOLICITUD, actor=actor, regla=None, motivo=motivo, operacion=operacion,
                        resolucion=solicitud)
        _auditar_cambio(ambito=ambito, registro=afiliacion, accion='RESOLVE', antes=antes_a, version_antes=version_a,
                        campos=CAMPOS_AFILIACION, actor=actor, regla=None, motivo=motivo, operacion=operacion,
                        resolucion=solicitud, hora_efectiva=ahora if decision == 'APPROVE' else None)
        if decision == 'APPROVE':
            for otra in pendientes.values():
                if otra.pk != solicitud.pk and otra.kind == 'AFFILIATION':
                    _cancelar_por_sistema(otra, afiliaciones[otra.afiliacion_id], REGLA_OTRA_APROBADA, ahora)
        return solicitud, afiliacion, 200

    return _con_operacion(
        actor=actor, operation_id=operation_id, tipo=TIPOS_OPERACION['resolver'], rancho_id=previa.ranch_id,
        contenido={'request_id': str(solicitud_id), 'decision': decision, 'motivo': motivo, 'base_version': base_version},
        base_version=base_version, accion=accion,
    )


# --- Baja ---------------------------------------------------------------------------------


def solicitar_baja(*, actor, rancho, afiliacion_id, motivo, base_version, operation_id, autorizar=None):
    """POST R/affiliations/{id}/withdraw/ (dueño ya autorizado). 202 con la solicitud de baja."""
    motivo = validar_motivo(motivo)
    vencer_si_corresponde(afiliacion_id)

    def accion(operacion):
        afiliaciones, _ = _bloquear(rancho.pk)
        _reautorizar(autorizar)
        afiliacion = afiliaciones[afiliacion_id]
        if afiliacion.status != 'ACTIVE':
            raise ConflictoEstado('Solo una afiliación activa admite solicitar la baja.')
        if afiliacion.version != base_version:
            raise ConflictoVersion('La afiliación cambió. Revisa su versión actual.')
        ahora = timezone.now()
        antes, version_antes = _foto(afiliacion, CAMPOS_AFILIACION), afiliacion.version
        afiliacion.status = 'WITHDRAWAL_PENDING'
        afiliacion.withdrawal_requested_at = ahora
        afiliacion.withdrawal_due_at = fecha_limite_baja(ahora)
        # Desde este instante deja de compartirse lo opcional (clínica y finanzas).
        afiliacion.shared_sections = [s for s in afiliacion.shared_sections if s in SECCIONES_INSTITUCIONALES]
        _guardar(afiliacion, ['status', 'withdrawal_requested_at', 'withdrawal_due_at', 'shared_sections'], actor)
        solicitud = Solicitud.objects.create(
            kind='WITHDRAWAL', ranch=rancho, association_id=afiliacion.association_id, afiliacion=afiliacion,
            resource_version=afiliacion.version, proposed_changes=[{'field': 'status', 'value': 'ENDED'}],
            motivo=motivo, status='PENDING', requested_by=actor, requested_at=ahora, **_metadatos(actor, ''),
        )
        ambito = ambito_rancho(rancho)
        _auditar_cambio(ambito=ambito, registro=afiliacion, accion='WITHDRAW', antes=antes, version_antes=version_antes,
                        campos=CAMPOS_AFILIACION, actor=actor, regla=None, motivo=motivo, operacion=operacion)
        registrar_auditoria(
            ambito=ambito, recurso=solicitud, accion='CREATE', actor=actor, operacion=operacion, motivo=motivo,
            version_despues=solicitud.version, antes={},
            despues={c: getattr(solicitud, c) for c in ('kind', 'afiliacion_id', 'resource_version', 'status', 'requested_at')},
        )
        return solicitud, afiliacion, 202

    return _con_operacion(
        actor=actor, operation_id=operation_id, tipo=TIPOS_OPERACION['baja'], rancho_id=rancho.pk,
        contenido={'affiliation_id': str(afiliacion_id), 'motivo': motivo, 'base_version': base_version},
        base_version=base_version, accion=accion,
    )


def confirmar_baja(*, actor, asociacion, solicitud_id, motivo, base_version, operation_id, autorizar=None):
    """POST S/affiliation-requests/{id}/confirm-withdrawal/ (revisor ya autorizado e independiente)."""
    motivo = validar_motivo(motivo)
    previa = Solicitud.objects.get(pk=solicitud_id)
    if previa.kind != 'WITHDRAWAL':
        # Valida que la solicitud sea una baja del vínculo (DOC-002 §1.6.4); no es durable: el
        # tipo de una solicitud no cambia.
        raise ConflictoEstado('La solicitud no es una baja de afiliación.')
    vencer_si_corresponde(previa.afiliacion_id)

    def accion(operacion):
        afiliaciones, _ = _bloquear(previa.ranch_id)
        _reautorizar(autorizar)
        solicitud = Solicitud.objects.select_for_update().get(pk=solicitud_id)
        afiliacion = afiliaciones[solicitud.afiliacion_id]
        if solicitud.status != 'PENDING' or afiliacion.status != 'WITHDRAWAL_PENDING':
            raise ConflictoEstado('La baja ya surtió efecto o no está pendiente.')
        if solicitud.version != base_version:
            raise ConflictoVersion('La solicitud cambió. Revisa su versión actual.')
        _exigir_version_objetivo(solicitud, afiliacion)
        ahora = timezone.now()
        if afiliacion.withdrawal_due_at <= ahora:
            raise _VencidaDuranteLaAccion(afiliacion.pk)
        _terminar(afiliacion, solicitud, ended_at=ahora, actor=actor, regla=None, motivo=motivo, operacion=operacion)
        return solicitud, afiliacion, 200

    return _con_operacion(
        actor=actor, operation_id=operation_id, tipo=TIPOS_OPERACION['confirmar'], rancho_id=previa.ranch_id,
        contenido={'request_id': str(solicitud_id), 'motivo': motivo, 'base_version': base_version},
        base_version=base_version, accion=accion,
    )


# --- Término, vencimiento y expediente congelado ------------------------------------------


CAMPOS_ACUSE = ('status', 'resource_version')


def _actualizar_acuse_de_baja(solicitud_baja, *, ambito, actor, regla, motivo, operacion):
    """Pasa a ``CONFIRMED`` el acuse de la entrega que pidió la baja, en la transacción en curso.

    ADR-005 «Acuse y estados»: la baja se recibió con 202 y acuse ``UNDER_REVIEW`` porque la
    salida aún no surtía efecto. «La resolución autorizada confirma cambio y actualización del
    acuse en una transacción» y, si el resultado cambia, «se conserva el historial»: el cambio
    del acuse queda en la bitácora con sus versiones, lo aplique una persona (confirmación) o
    el sistema (vencimiento del plazo). Se bloquea después del rancho y sus trámites
    (``_bloquear``); una repetición de la baja que tenga bloqueado su acuse no pide después
    ningún otro bloqueo, así que no hay espera circular.
    """
    acuses = Operacion.objects.select_for_update().filter(
        kind=TIPOS_OPERACION['baja'], resource_id=solicitud_baja.pk, status='UNDER_REVIEW',
    ).order_by('id')
    for acuse in acuses:
        antes, version_antes = _foto(acuse, CAMPOS_ACUSE), acuse.version
        acuse.status = 'CONFIRMED'
        acuse.resource_version = solicitud_baja.version
        _guardar(acuse, list(CAMPOS_ACUSE), actor)
        _auditar_cambio(ambito=ambito, registro=acuse, accion='UPDATE', antes=antes, version_antes=version_antes,
                        campos=CAMPOS_ACUSE, actor=actor, regla=regla, motivo=motivo, operacion=operacion,
                        resolucion=solicitud_baja)


def _terminar(afiliacion, solicitud_baja, *, ended_at, actor, regla, motivo, operacion):
    """Pasa a ENDED, resuelve la baja, cierra trámites y congela el expediente, en la
    transacción en curso y con los bloqueos de ``_bloquear`` ya tomados."""
    from apps.commercial.availability import on_audience_ended

    ambito = ambito_asociacion(afiliacion.association_id)
    antes_a, version_a = _foto(afiliacion, CAMPOS_AFILIACION), afiliacion.version
    afiliacion.status, afiliacion.ended_at = 'ENDED', ended_at
    _guardar(afiliacion, ['status', 'ended_at'], actor)
    on_audience_ended(afiliacion, actor, regla=regla)
    antes_s, version_s = _foto(solicitud_baja, CAMPOS_SOLICITUD), solicitud_baja.version
    solicitud_baja.status = 'APPROVED'
    solicitud_baja.resolved_at = ended_at
    # La salida surte efecto: la decisión es APPROVE también cuando la aplica el sistema por plazo
    # (DOC-002 «decision» de las resoluciones; MODELO_DE_DATOS «Resolucion»: decisión requerida).
    solicitud_baja.decision = 'APPROVE'
    if actor is not None:
        solicitud_baja.resolved_by, solicitud_baja.resolution_reason = actor, motivo
    else:
        solicitud_baja.resolved_by_rule = regla
        solicitud_baja.resolution_reason = EXPLICACIONES_SISTEMA[regla]
    _guardar(solicitud_baja, ['status', 'decision', 'resolved_by', 'resolved_by_rule', 'resolved_at',
                              'resolution_reason'], actor)
    _auditar_cambio(ambito=ambito, registro=afiliacion, accion='CLOSE', antes=antes_a, version_antes=version_a,
                    campos=CAMPOS_AFILIACION, actor=actor, regla=regla, motivo=motivo, operacion=operacion,
                    resolucion=solicitud_baja, hora_efectiva=ended_at)
    _auditar_cambio(ambito=ambito, registro=solicitud_baja, accion='RESOLVE', antes=antes_s, version_antes=version_s,
                    campos=CAMPOS_SOLICITUD, actor=actor, regla=regla, motivo=motivo, operacion=operacion,
                    resolucion=solicitud_baja)
    _actualizar_acuse_de_baja(solicitud_baja, ambito=ambito, actor=actor, regla=regla, motivo=motivo,
                              operacion=operacion)
    # Trámites pendientes entre el rancho y esta asociación: se cierran expresamente (REGLAS 2.4).
    abiertas = Solicitud.objects.filter(
        ranch_id=afiliacion.ranch_id, association_id=afiliacion.association_id, status='PENDING',
    ).exclude(pk=solicitud_baja.pk).select_related('afiliacion').order_by('id')
    for pendiente in abiertas:
        _cancelar_por_sistema(pendiente, pendiente.afiliacion, REGLA_CIERRE_SALIDA, ended_at)
    _remitir_tramites_productivos(afiliacion, ended_at)
    contenido = construir_instantanea(afiliacion, ended_at)
    archivo = ArchivoAfiliacion.objects.create(
        id=identidad_del_archivo(afiliacion.pk),
        afiliacion=afiliacion, ranch_id=afiliacion.ranch_id, association_id=afiliacion.association_id,
        snapshot_at=ended_at, sections=list(contenido['sections']),
        content=contenido, **_metadatos(actor, regla or ''),
    )
    registrar_auditoria(
        ambito=ambito, recurso=archivo, accion='CREATE', actor=actor, regla_sistema=regla, operacion=operacion,
        version_despues=archivo.version, antes={},
        despues={'afiliacion_id': afiliacion.pk, 'snapshot_at': ended_at, 'sections': archivo.sections},
    )
    return archivo


def vencer_si_corresponde(afiliacion_id, ahora=None):
    """Termina por plazo una afiliación vencida, de forma atómica e idempotente.

    Devuelve True solo si esta llamada hizo la transición. Dos llamadas simultáneas (comando y
    petición, o dos comandos) se ordenan con los mismos bloqueos que las demás transiciones:
    la segunda encuentra ENDED y no escribe nada.
    """
    ahora = _ahora(ahora)
    rancho_id = Afiliacion.objects.filter(pk=afiliacion_id).values_list('ranch_id', flat=True).first()
    if rancho_id is None:
        return False
    with transaction.atomic():
        afiliaciones, _ = _bloquear(rancho_id)
        afiliacion = afiliaciones.get(afiliacion_id)
        if afiliacion is None or not vencida(afiliacion, ahora):
            return False
        solicitud = Solicitud.objects.select_for_update().filter(afiliacion=afiliacion, kind='WITHDRAWAL').first()
        _terminar(afiliacion, solicitud, ended_at=afiliacion.withdrawal_due_at, actor=None,
                  regla=REGLA_VENCIMIENTO, motivo='', operacion=None)
        return True


def identidad_del_archivo(afiliacion_id):
    """Identidad del expediente congelado de una afiliación: un UUID derivado de la suya.

    Hay un solo expediente por afiliación. Derivar su identidad permite que la consulta de un
    término vencido y aún no registrado (``consultar_expediente``) muestre la misma identidad
    que tendrá el registro definitivo. Tiene forma de UUID versión 4 y es opaca para el cliente.
    """
    resumen = hashlib.sha256(b'oviapp:archivo-afiliacion:' + uuid.UUID(str(afiliacion_id)).bytes).digest()
    return uuid.UUID(bytes=resumen[:16], version=4)


def consultar_expediente(afiliacion, serializar, ahora=None):
    """Expediente congelado de ``afiliacion`` ya serializado, o None si no le corresponde uno.

    ADR-008: «GET consulta y no cambia negocio». Si la baja venció y la tarea del servidor
    todavía no registró el término, el expediente se arma con el mismo procedimiento del
    término (``vencer_si_corresponde``) dentro de una transacción que **siempre se revierte**:
    la respuesta es idéntica a la que dará el registro definitivo (mismo corte, mismo contenido,
    misma identidad), pero la consulta no deja afiliación terminada, archivo ni bitácora. El
    término lo registran la tarea ``vencer_bajas_afiliacion`` y las acciones POST.
    """
    ahora = _ahora(ahora)
    archivos = ArchivoAfiliacion.objects.select_related('afiliacion', 'afiliacion__requested_by')
    if not vencida(afiliacion, ahora):
        archivo = archivos.filter(afiliacion_id=afiliacion.pk).first()
        return None if archivo is None else serializar(archivo)
    with transaction.atomic():
        vencer_si_corresponde(afiliacion.pk, ahora)
        archivo = archivos.filter(afiliacion_id=afiliacion.pk).first()
        datos = None if archivo is None else serializar(archivo)
        transaction.set_rollback(True)
    return datos


def vencer_bajas_pendientes(ahora=None, al_empezar=None):
    """Tarea de operación del servidor: termina todas las bajas cuyo plazo venció.

    ``al_empezar(n)``, si se da, se llama con el número de bajas vencidas antes de procesarlas.
    """
    ahora = _ahora(ahora)
    ids = list(Afiliacion.objects.filter(
        status='WITHDRAWAL_PENDING', withdrawal_due_at__lte=ahora,
    ).order_by('withdrawal_due_at', 'id').values_list('pk', flat=True))
    if al_empezar is not None:
        al_empezar(len(ids))
    terminadas = sum(1 for afiliacion_id in ids if vencer_si_corresponde(afiliacion_id, ahora))
    return {'revisadas': len(ids), 'terminadas': terminadas}


#: Marca explícita de un campo que no se puede mostrar tal como estaba al salir (REGLAS 7.1).
MOTIVO_NO_DISPONIBLE = 'MODIFIED_AFTER_EXIT'
EXPLICACION_NO_DISPONIBLE = 'No disponible: modificado después de la salida.'

CAMPOS_RANCHO = (
    ('nombre', 'name'), ('pais', 'country'), ('estado', 'state'), ('municipio', 'municipality'),
    ('localidad', 'locality'), ('ubicacion_descriptiva', 'descriptive_location'), ('timezone', 'timezone'),
    ('upp', 'upp'),
)
CAMPOS_ANIMAL = (
    ('sexo', 'sex'), ('raza_codigo', 'breed_code'), ('color_codigo', 'color_code'),
    ('fecha_nacimiento', 'birth_date'), ('estado_registro', 'registry_status'),
)
CAMPOS_PARTO = (
    ('madre_id', 'mother_id'), ('fecha_efectiva', 'effective_date'), ('hora_efectiva', 'effective_time'),
    ('estado', 'status'),
)


def _campo_modelo(registro, atributo):
    campo = registro._meta.get_field(atributo[:-3] if atributo.endswith('_id') else atributo)
    return getattr(campo, 'target_field', None) or campo


def valores_al_corte(registro, atributos, en):
    """Valores de ``atributos`` de un registro tal como estaban en ``en``, o None si no se pueden saber.

    Sin cambios desde ``en`` (``updated_at <= en``): sus valores actuales. Modificado después:
    se reconstruye con la bitácora inmutable (``Auditoria``) solo si sus eventos posteriores a
    ``en`` forman una cadena de versiones completa (cada ``before_version`` es el
    ``after_version`` del anterior y el último llega a la versión actual): entonces cada
    atributo tocado toma el ``before`` del primer evento posterior que lo cambió, y los demás
    conservan su valor. Sin eventos, con un hueco en la cadena o con un valor redactado no hay
    reconstrucción confiable y se devuelve None: nunca se muestra el valor nuevo.
    """
    actuales = {atributo: getattr(registro, atributo) for atributo in atributos}
    if registro.updated_at <= en:
        return actuales
    eventos = [
        evento for evento in Auditoria.objects.filter(
            resource_type=type(registro).__name__, resource_id=registro.pk, recorded_at__gt=en,
        ).order_by('recorded_at', 'id')
        if evento.before_version is not None or evento.after_version is not None
    ]
    if not eventos:
        return None
    esperada = eventos[0].before_version
    for evento in eventos:
        if evento.before_version is None or evento.after_version is None or evento.before_version != esperada:
            return None
        esperada = evento.after_version
    if esperada != registro.version:
        return None
    alias = {}
    for atributo in atributos:
        alias[atributo] = atributo
        if atributo.endswith('_id'):
            alias[atributo[:-3]] = atributo
    valores, pendientes = dict(actuales), set(atributos)
    for evento in eventos:
        for cambio in evento.changes or []:
            atributo = alias.get(cambio.get('field'))
            if atributo not in pendientes:
                continue
            if 'before' not in cambio:
                return None
            valores[atributo] = _campo_modelo(registro, atributo).to_python(cambio['before'])
            pendientes.discard(atributo)
    return valores


def _marcar_no_disponible(registro, campos):
    """Deja en null los campos y lo declara en el propio registro (no es una omisión silenciosa)."""
    if not campos:
        return registro
    for campo in campos:
        registro[campo] = None
    anteriores = registro.get('no_disponible', {}).get('campos', [])
    registro['no_disponible'] = {
        'campos': [*anteriores, *campos], 'motivo': MOTIVO_NO_DISPONIBLE, 'explicacion': EXPLICACION_NO_DISPONIBLE,
    }
    return registro


def _fecha(valor):
    return valor.isoformat() if valor is not None else None


def _identificacion_al_corte(rancho, en):
    valores = valores_al_corte(rancho, [atributo for _, atributo in CAMPOS_RANCHO], en)
    registro = {'id': str(rancho.pk)}
    if valores is None:
        return _marcar_no_disponible(registro, [clave for clave, _ in CAMPOS_RANCHO])
    registro.update({clave: valores[atributo] for clave, atributo in CAMPOS_RANCHO})
    registro['upp'] = registro['upp'] or None
    return registro


def _folio_al_corte(estancia, en):
    """(folio vigente en ``en`` o None, confiable)."""
    vigentes = []
    for folio in FolioEstancia.objects.filter(estancia=estancia, created_at__lte=en).order_by('id'):
        datos = valores_al_corte(folio, ('folio', 'valid_from', 'valid_until', 'status'), en)
        if datos is None:
            return None, False
        if datos['status'] != 'ANNULLED' and datos['valid_from'] <= en and (
                datos['valid_until'] is None or datos['valid_until'] > en):
            vigentes.append(datos)
    if not vigentes:
        return None, True
    return max(vigentes, key=lambda d: d['valid_from'])['folio'], True


def _inventario_al_corte(rancho, en, dia):
    registros = []
    campos_inventario = ['folio', *[clave for clave, _ in CAMPOS_ANIMAL], 'fecha_ingreso']
    estancias = EstanciaAnimal.objects.filter(ranch=rancho, created_at__lte=en).select_related('animal')
    for estancia in estancias.order_by('animal_id', 'id'):
        animal = estancia.animal
        estado = valores_al_corte(estancia, ('entry_date', 'exit_date', 'status'), en)
        if estado is None:
            # No se sabe si la estancia seguía vigente: se declara en lugar de omitirla.
            registros.append(_marcar_no_disponible({'animal_id': str(animal.pk)}, campos_inventario))
            continue
        if estado['status'] == 'ANNULLED' or estado['entry_date'] > dia or (
                estado['exit_date'] is not None and estado['exit_date'] < dia):
            continue
        folio, folio_confiable = _folio_al_corte(estancia, en)
        datos_animal = valores_al_corte(animal, [atributo for _, atributo in CAMPOS_ANIMAL], en)
        registro = {'animal_id': str(animal.pk), 'folio': folio}
        if datos_animal is not None:
            for clave, atributo in CAMPOS_ANIMAL:
                valor = datos_animal[atributo]
                registro[clave] = _fecha(valor) if atributo == 'birth_date' else valor
        else:
            registro.update({clave: None for clave, _ in CAMPOS_ANIMAL})
        registro['fecha_ingreso'] = _fecha(estado['entry_date'])
        # Mismo orden de llaves que una ficha completa.
        registro = {clave: registro[clave] for clave in ['animal_id', 'folio', 'sexo', 'raza_codigo', 'color_codigo',
                                                         'fecha_ingreso', 'fecha_nacimiento', 'estado_registro']}
        _marcar_no_disponible(registro, ([] if folio_confiable else ['folio'])
                              + ([] if datos_animal is not None else [clave for clave, _ in CAMPOS_ANIMAL]))
        registros.append(registro)
    return registros


def _partos_al_corte(rancho, en):
    filas = []
    for parto in Parto.objects.filter(ranch=rancho, created_at__lte=en).order_by('id'):
        datos = valores_al_corte(parto, [atributo for _, atributo in CAMPOS_PARTO], en)
        condiciones = []
        crias = CriaParto.objects.filter(birth=parto, created_at__lte=en).select_related('animal').order_by('id')
        for cria in crias:
            estado = valores_al_corte(cria.animal, ('registry_status',), en)
            if estado is None:
                condiciones.append(None)
            elif estado['registry_status'] != 'ANNULLED':
                condiciones.append(valores_al_corte(cria, ('birth_condition',), en))
        registro = {'id': str(parto.pk)}
        if datos is not None:
            registro.update({
                'madre_id': str(datos['mother_id']), 'fecha_efectiva': _fecha(datos['effective_date']),
                'hora_efectiva': instante(datos['effective_time']), 'estado': datos['status'],
            })
        else:
            registro.update({clave: None for clave, _ in CAMPOS_PARTO})
        conteos_confiables = all(c is not None for c in condiciones)
        registro['nacidos_vivos'] = sum(1 for c in condiciones if c and c['birth_condition'] == 'LIVE')
        registro['mortinatos'] = sum(1 for c in condiciones if c and c['birth_condition'] == 'STILLBORN')
        _marcar_no_disponible(registro, ([] if datos is not None else [clave for clave, _ in CAMPOS_PARTO])
                              + ([] if conteos_confiables else ['nacidos_vivos', 'mortinatos']))
        filas.append(((datos['effective_date'] if datos else date.max), str(parto.pk), registro))
    return [registro for _, _, registro in sorted(filas, key=lambda f: (f[0], f[1]))]


def _filiaciones_al_corte(rancho, en):
    from apps.animals.domain_models import Parentage

    campos = ('kind', 'certainty', 'parent_id', 'external_parent_id')
    # Una sustitución posterior al corte no retira de este expediente el vínculo anterior.
    relaciones = Parentage.objects.filter(ranch=rancho, created_at__lte=en).filter(
        Q(active=True) | Q(retired_at__gt=en),
    ).order_by('animal_id', 'role', 'id')
    registros = []
    for relacion in relaciones:
        registro = {'id': str(relacion.pk), 'animal_id': str(relacion.animal_id), 'rol': relacion.role}
        datos = valores_al_corte(relacion, campos, en)
        if datos is None:
            _marcar_no_disponible(registro, ['tipo', 'certeza', 'progenitor_id', 'referencia_externa_id'])
        else:
            registro.update({
                'tipo': datos['kind'], 'certeza': datos['certainty'],
                'progenitor_id': str(datos['parent_id']) if datos['parent_id'] else None,
                'referencia_externa_id': str(datos['external_parent_id']) if datos['external_parent_id'] else None,
            })
        registros.append(registro)
    return registros


def construir_instantanea(afiliacion, en):
    """Expediente compartido tal como estaba en ``en`` (lo mínimo verificable que hoy existe).

    RF-03 y REGLAS 7.1: el archivo no incluye cambios posteriores a la salida. Los registros
    creados después de ``en`` (``created_at``) se excluyen. Los creados antes y modificados
    después (``updated_at > en``, posible cuando el término por plazo se materializa tarde) se
    muestran con sus valores en ``en`` reconstruidos de la bitácora (``valores_al_corte``); si no
    hay reconstrucción confiable, sus campos quedan en null con la marca ``no_disponible``
    (``MODIFIED_AFTER_EXIT``), nunca con el valor nuevo. La vigencia de estancias y folios se
    decide con esos mismos valores en ``en``. Los trámites (``PROCEDURES``) son los de esta
    afiliación con su estado al cerrarla, que el propio término fija.
    """
    from apps.auditing.history import freeze_business_history, frozen_animal_index, local_date_at_cut
    secciones = list(afiliacion.shared_sections)
    if afiliacion.withdrawal_requested_at:
        # La baja retira la compartición futura. El evento inmutable permite conservar
        # las secciones efectivamente compartidas antes, incluso en bajas ya iniciadas.
        cambios = Auditoria.objects.filter(scope=f'ranch:{afiliacion.ranch_id}', resource_type='Afiliacion',
            resource_id=afiliacion.pk, action='WITHDRAW').values_list('changes', flat=True).first() or []
        previas = next((c.get('before') for c in cambios if c.get('field') == 'shared_sections'), None)
        if isinstance(previas, list):
            secciones.extend(s for s in SECCIONES_OPCIONALES if s in previas and s not in secciones)
    rancho = Ranch.objects.get(pk=afiliacion.ranch_id)
    dia = local_date_at_cut(rancho, en)
    contenido = {}
    for seccion in SECCIONES:
        if seccion not in secciones:
            continue
        contenido[seccion] = {'status': 'NOT_AVAILABLE', 'records': []}
    if 'IDENTIFICATION' in contenido:
        contenido['IDENTIFICATION'] = {'status': 'INCLUDED', 'records': [_identificacion_al_corte(rancho, en)]}
    if 'INVENTORY' in contenido:
        contenido['INVENTORY'] = {'status': 'INCLUDED', 'records': _inventario_al_corte(rancho, en, dia)}
    if 'BIRTHS' in contenido:
        contenido['BIRTHS'] = {'status': 'INCLUDED', 'records': _partos_al_corte(rancho, en)}
    if 'FILIATION' in contenido:
        relaciones = _filiaciones_al_corte(rancho, en)
        if relaciones:
            contenido['FILIATION'] = {'status': 'INCLUDED', 'records': relaciones}
    if 'PROCEDURES' in contenido:
        from apps.reproduction.correction_models import BirthCorrectionRequest
        procedures = list(Solicitud.objects.filter(afiliacion=afiliacion, requested_at__lte=en).values_list(
            'requested_at', 'pk', 'kind', 'status', 'resolved_at'))
        corrections = BirthCorrectionRequest.objects.filter(affiliation=afiliacion, created_at__lte=en
            ).values_list('created_at', 'pk', 'status', 'resolved_at')
        procedures.extend((opened, pk, 'BIRTH_CORRECTION', status, resolved)
                          for opened, pk, status, resolved in corrections)
        records = []
        for opened, pk, kind, status, resolved in sorted(procedures, key=lambda row: (row[0], row[1])):
            completed = resolved is not None and resolved <= en
            records.append({'id': str(pk), 'kind': kind, 'status': status if completed else 'PENDING',
                'requested_at': instante(opened), 'resolved_at': instante(resolved) if completed else None})
        contenido['PROCEDURES'] = {'status': 'INCLUDED', 'records': records}
    history = freeze_business_history(afiliacion.ranch_id, en, secciones, since=afiliacion.active_from,
        optional_until=afiliacion.withdrawal_requested_at, ranch=rancho)
    return {
        'history': history, 'animal_index': frozen_animal_index(afiliacion.ranch_id, history, en),
        'schema_version': ESQUEMA_ARCHIVO,
        'as_of': instante(en),
        'ranch_id': str(rancho.pk),
        'association_id': str(afiliacion.association_id),
        'sections': contenido,
    }


# --- Edición de nacimientos según el periodo de vínculo (REGLAS 2.4 y 3.4, A-15) ----------


@dataclass(frozen=True)
class ReglaEdicion:
    """``requiere_correccion_institucional``: el cambio va por solicitud a la asociación."""

    requiere_correccion_institucional: bool
    afiliacion_id: uuid.UUID = None


def afiliacion_vigente_en(rancho_id, en):
    """Afiliación con vínculo vigente en el instante ``en`` (activa, con salida pendiente no
    vencida, o terminada después de ``en``), o None."""
    return Afiliacion.objects.filter(
        ranch_id=rancho_id, status__in=('ACTIVE', 'WITHDRAWAL_PENDING', 'ENDED'),
        active_from__isnull=False, active_from__lte=en,
    ).filter(
        Q(ended_at__isnull=True) | Q(ended_at__gt=en),
    ).filter(
        Q(withdrawal_due_at__isnull=True) | Q(withdrawal_due_at__gt=en),
    ).order_by('-active_from').first()


def regla_edicion_nacimiento(*, rancho_id, registrado_en, en=None):
    """¿Editar un nacimiento exige corrección institucional? (REGLAS 2.4, 3.4; A-15).

    Se usa la fecha de registro central del nacimiento (``Parto.created_at``), no su fecha
    efectiva: las reglas hablan de nacimientos «registrados durante una afiliación activa», y el
    instante del servidor no lo elige quien captura. Requiere corrección si en ``en`` (ahora por
    omisión) hay un vínculo institucional vigente y el nacimiento se registró desde que ese mismo
    vínculo empezó. Anteriores a la afiliación, posteriores a la salida o de un vínculo ya
    terminado (aunque haya una reafiliación posterior con su nueva fecha efectiva): edición
    directa con historial.
    """
    en = _ahora(en)
    afiliacion = afiliacion_vigente_en(rancho_id, en)
    if afiliacion is not None and registrado_en >= afiliacion.active_from:
        return ReglaEdicion(True, afiliacion.pk)
    return ReglaEdicion(False, None)


def regla_edicion_parto(parto, en=None):
    """Atajo de ``regla_edicion_nacimiento`` para un ``Parto`` guardado (API-025/026)."""
    return regla_edicion_nacimiento(rancho_id=parto.ranch_id, registrado_en=parto.created_at, en=en)


def requiere_correccion_animal(rancho_id, animal):
    """La protección sigue el registro central del nacimiento, nunca una fecha editable."""
    from apps.reproduction.models import CriaParto
    birth = CriaParto.objects.filter(animal=animal).exclude(birth__status='ANNULLED').select_related('birth').first()
    registered = birth.birth.created_at if birth is not None else animal.registered_at
    return regla_edicion_nacimiento(rancho_id=rancho_id, registrado_en=registered).requiere_correccion_institucional


def _remitir_tramites_productivos(afiliacion, ended_at):
    """Cierra o remite los trámites del vínculo y conserva el contenido y la autoría."""
    from apps.animals.domain_models import ParentageChangeRequest
    from apps.reproduction.correction_models import AnimalConsolidationRequest, BirthCorrectionRequest
    from apps.reproduction.reservation_models import BirthReview
    from apps.health.death_models import DeathCorrectionRequest
    candidates = (
        (DeathCorrectionRequest.objects.filter(affiliation=afiliacion, status='PENDING'),
         {'status': 'CANCELLED', 'resolved_at': ended_at,
          'decision_reason': EXPLICACIONES_SISTEMA[REGLA_CIERRE_SALIDA]}),
        (BirthCorrectionRequest.objects.filter(affiliation=afiliacion, status='PENDING'),
         {'status': 'CANCELLED', 'resolved_at': ended_at,
          'decision_reason': EXPLICACIONES_SISTEMA[REGLA_CIERRE_SALIDA]}),
        (ParentageChangeRequest.objects.filter(ranch_id=afiliacion.ranch_id, status='PENDING'),
         {'status': 'REFERRED'}),
        (BirthReview.objects.filter(ranch_id=afiliacion.ranch_id, status='UNDER_REVIEW',
                                   reason='INSTITUTIONAL_REVIEW'),
         {'reason': 'AFFILIATION_ENDED_OWNER_REVIEW'}),
        (AnimalConsolidationRequest.objects.filter(ranch_id=afiliacion.ranch_id, status='PENDING'),
         {'status': 'CANCELLED', 'resolved_at': ended_at,
          'decision_reason': EXPLICACIONES_SISTEMA[REGLA_CIERRE_SALIDA]}),
    )
    for queryset, changes in candidates:
        queryset = queryset.filter(created_at__gte=afiliacion.active_from, created_at__lte=ended_at)
        for record in queryset.select_for_update().order_by('id'):
            before = {field: getattr(record, field) for field in changes}
            version = record.version
            for field, value in changes.items():
                setattr(record, field, value)
            _guardar(record, list(changes), None)
            registrar_auditoria(
                ambito=ambito_rancho(afiliacion.ranch_id), recurso=record, accion='UPDATE',
                regla_sistema=REGLA_CIERRE_SALIDA, version_antes=version,
                version_despues=record.version, antes=before, despues=changes, hora_efectiva=ended_at,
            )
