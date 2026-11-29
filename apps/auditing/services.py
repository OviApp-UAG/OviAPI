"""Servicio único de escritura de la auditoría de negocio (API-055, RF-19, RNF-08).

DOC-003 §1.7.18 separa el historial de negocio (qué datos o decisiones cambiaron) del
registro de seguridad (accesos y fallos). Este módulo escribe solo el primero y es la única
vía del ORM para hacerlo: ``registrar_auditoria``. Reglas que aplica:

- **Mismo bloque atómico que el hecho.** Fuera de ``transaction.atomic`` es un error de
  programación. Si la auditoría no puede guardarse, marca para revertirse el bloque atómico
  en curso, aunque quien llama capture la excepción. Por eso el hecho y su auditoría deben
  escribirse en ese mismo bloque, como hace ``apps.core.versioning.update_versioned``. Límite: si
  quien llama envuelve solo la auditoría en un ``atomic()`` interno y captura el error, se
  revierte ese bloque interno y el exterior puede confirmar el hecho sin rastro. Django no
  ofrece una forma limpia de impedirlo (ver README, «API-055»).
- **Ámbito tipado y real.** Solo ``Ambito`` construido con ``ambito_rancho``,
  ``ambito_asociacion`` o ``ambito_cuenta`` a partir de un registro que existe; nunca un
  texto del cliente.
- **Actor.** Un ``Usuario`` real **o** una regla de sistema declarada en ``REGLAS_SISTEMA``;
  nunca ambos ni ninguno, y nunca un identificador o tipo de actor leído del cuerpo.
- **Acción.** Del conjunto publicado ``ACCIONES``. Las de cambio exigen versión anterior y
  resultante; las de alta, solo la resultante.
- **Motivo.** Obligatorio (10 a 1,000 caracteres, recortado) para las acciones de
  ``ACCIONES_CON_MOTIVO`` hechas por una persona y para toda compensación. En una captura
  factual ordinaria no se inventa: va vacío, salvo que la persona haya escrito uno (máximo
  1,000). Una regla de sistema se identifica por ``system_rule``; tampoco se le inventa texto.
- **Compensación.** Refiere a un evento guardado del mismo recurso y ámbito, y cada acto se
  compensa a lo sumo una vez (la base lo respalda).
- **Cambios.** ``calcular_cambios`` produce la lista campo/antes/después con valores
  serializados de forma estable. Los campos sensibles (``es_campo_sensible``), también dentro
  de objetos y listas a cualquier profundidad, se registran sin sus valores; los binarios y
  los valores demasiado grandes, con tamaño y una huella HMAC, nunca completos.
- **Reintentos.** Con ``operacion``, un segundo registro del mismo recurso y acción con el
  mismo contenido devuelve el evento existente sin escribir otro; con otro contenido es una
  anomalía y se rechaza. Dos registros simultáneos no chocan: la alta usa
  ``INSERT … ON CONFLICT DO NOTHING`` y vuelve a leer.

La lectura (``R/audit-events/`` y ``A/history/``) está pendiente: exige sesión y permisos
por ámbito y por campo que aún no existen (API-006, API-009).
"""

import hashlib
import hmac
import json
import math
import re
import unicodedata
import uuid
from dataclasses import dataclass, field
from datetime import date, datetime, time, timezone as dt_timezone
from decimal import Decimal

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import DEFAULT_DB_ALIAS, connections, models, transaction

from apps.synchronization.models import Operacion

from .models import (
    AUDIT_ACTION_REGEX,
    AUDIT_CHANGE_ACTIONS,
    AUDIT_CREATION_ACTIONS,
    AUDIT_MAX_REASON,
    AUDIT_MIN_REASON,
    AUDIT_REASON_REQUIRED_ACTIONS,
    AUDIT_RESOURCE_TYPE_REGEX,
    AUDIT_SYSTEM_RULE_REGEX,
    Auditoria,
    AuditoriaInmutable,
)

__all__ = [
    'ACCIONES', 'ACCIONES_CON_MOTIVO', 'ACCIONES_DE_CAMBIO', 'REGLAS_SISTEMA', 'Ambito', 'Recurso',
    'ContextoAuditoria', 'AuditoriaInvalida', 'AuditoriaFueraDeTransaccion', 'MotivoInvalido',
    'AuditoriaInmutable', 'ambito_rancho', 'ambito_asociacion', 'ambito_cuenta', 'recurso_de',
    'es_campo_sensible', 'valor_auditable', 'calcular_cambios', 'normalizar_motivo', 'registrar_auditoria',
]

# --- Conjuntos publicados ----------------------------------------------------------------

#: Acciones generales de DOC-003 §1.7.18 más las específicas que publican los servicios.
ACCIONES = frozenset({
    'CREATE', 'UPDATE', 'ANNUL', 'RESOLVE', 'TRANSFER', 'PAYMENT', 'CLOSE', 'REOPEN',
    'GRANT', 'REVOKE', 'LINK_EVIDENCE', 'VALIDATE',
    # Corrección de un hecho ya confirmado (REGLAS 3.4, 7.2; DOC-003 §1.7.17 «Cambio
    # autorizado»). Se distingue de UPDATE, la edición ordinaria de un dato mutable.
    'CORRECT',
    # Cancelación de un trámite o propuesta (solicitud, invitación, transferencia) y retiro o
    # salida (afiliación). CONTRATOS_API las pide con Motivo.
    'CANCEL', 'WITHDRAW',
    # Cambio de permisos de un vínculo existente (PATCH R/members/{id}/permissions/, con
    # Motivo). El servicio futuro debe usar esta acción, no UPDATE, para que la base exija el
    # motivo; la concesión inicial es GRANT y el retiro es REVOKE.
    'CHANGE_PERMISSIONS',
    # Específicas ya publicadas por servicios existentes.
    'BIRTH_CREATED',                                    # apps.reproduction.services.create_birth_atomic
    'PHONE_VERIFIED', 'EMAIL_VERIFIED',                 # apps.accounts.services (API-005)
    # Posesión probada sin marcar el contacto, porque otra cuenta lo conserva verificado.
    # No cambia la cuenta: el evento no lleva versiones.
    'PHONE_VERIFICATION_WITHHELD', 'EMAIL_VERIFICATION_WITHHELD',
    # Ya no las emite ningún servicio: la confirmación ordinaria dejó de retirar el contacto
    # a otra cuenta (revisión del PR de API-005). Siguen publicadas porque una base que
    # corrió la versión anterior puede conservar estos eventos, que no se reescriben, y
    # porque el retiro autorizado de un contacto (API-007) las necesitará.
    'PHONE_VERIFICATION_REVOKED', 'EMAIL_VERIFICATION_REVOKED',
})

#: Acciones que, hechas por una persona, exigen Motivo (CONTRATOS_API §1.6.2: «10–1,000
#: caracteres para correcciones, anulaciones, resoluciones y revocaciones»; los contratos de
#: cierre, reapertura, validación, cancelación, retiro y cambio de permisos también lo piden).
#: Una compensación siempre lo exige. La base aplica la misma regla.
ACCIONES_CON_MOTIVO = frozenset(AUDIT_REASON_REQUIRED_ACTIONS)

#: Acciones sobre un recurso existente: exigen versión anterior y resultante.
ACCIONES_DE_CAMBIO = frozenset(AUDIT_CHANGE_ACTIONS)

#: Reglas internas que pueden actuar como actor de sistema. Un código que no esté aquí se
#: rechaza: nadie puede convertir un texto arbitrario en «sistema».
REGLAS_SISTEMA = frozenset({
    # La usó apps.accounts.services._confirm (API-005) al retirar un contacto; hoy ningún servicio
    # la emite. Se conserva por los eventos históricos, igual que sus acciones.
    'contacto_verificado_por_otra_cuenta',
    # API-013 (apps.associations.services): la baja surte efecto al vencer el plazo de 5 días hábiles
    # sin confirmación (REGLAS 2.4), por el comando vencer_bajas_afiliacion o al tratar
    # institucionalmente una afiliación vencida.
    'vencimiento_baja_afiliacion',
    # API-013: al aprobarse una afiliación, las demás peticiones de alta pendientes del mismo
    # rancho se cancelan (máximo una afiliación activa, REGLAS 2.4).
    'afiliacion_aprobada_en_otra_asociacion',
    # API-013: al hacerse efectiva la salida, los trámites pendientes entre el rancho y esa
    # asociación se cierran expresamente (REGLAS 2.4).
    'cierre_tramites_por_salida',
})

TIPOS_AMBITO = {'RANCH': 'ranch', 'ASSOCIATION': 'association', 'ACCOUNT': 'account'}

#: Límite de un texto que se guarda completo dentro de ``changes``. Cubre las observaciones de
#: la ficha (2,000) y el Motivo; lo que lo supere se guarda como tamaño y huella.
MAX_TEXTO_CAMBIO = 2000
#: Límite de la forma JSON de una lista u objeto (por ejemplo, permisos de un vínculo).
MAX_JSON_CAMBIO = 4000
MAX_CAMPOS_CAMBIO = 100
#: Tope de toda la lista ``changes`` en JSON compacto. La base tiene otro, mayor, como respaldo.
MAX_TOTAL_CAMBIOS = 60_000

ACCION_RE = re.compile(AUDIT_ACTION_REGEX)
TIPO_RECURSO_RE = re.compile(AUDIT_RESOURCE_TYPE_REGEX)
REGLA_RE = re.compile(AUDIT_SYSTEM_RULE_REGEX)
CAMPO_RE = re.compile(r'^[A-Za-z_][A-Za-z0-9_.\[\]-]{0,99}$')
REDACTADO = {'redacted': 'SENSITIVE'}


# --- Errores ---------------------------------------------------------------------------


class AuditoriaInvalida(ValueError):
    """Uso incorrecto del servicio: un error de programación, no una entrada del cliente."""


class AuditoriaFueraDeTransaccion(AuditoriaInvalida):
    """La auditoría debe confirmarse en el mismo bloque atómico que el hecho."""


class MotivoInvalido(AuditoriaInvalida):
    """El motivo falta o no cumple 10 a 1,000 caracteres (o 1,000 si es opcional)."""

    def __init__(self, message, code):
        super().__init__(message)
        self.field = 'motivo'
        self.code = code


# --- Ámbito y recurso --------------------------------------------------------------------


@dataclass(frozen=True)
class Ambito:
    """Ámbito histórico de la acción. Se construye solo con las ayudas de abajo."""

    tipo: str
    id: uuid.UUID

    def __post_init__(self):
        if self.tipo not in TIPOS_AMBITO or not isinstance(self.id, uuid.UUID):
            raise AuditoriaInvalida('Ámbito no tipado: usa ambito_rancho, ambito_asociacion o ambito_cuenta.')

    @property
    def scope(self):
        return f'{TIPOS_AMBITO[self.tipo]}:{self.id}'


def _guardada(instancia):
    return instancia.pk is not None and not instancia._state.adding


def _ambito_de(modelo, tipo, valor, nombre):
    """Ámbito de un registro que existe: instancia guardada del modelo o UUID existente."""
    if isinstance(valor, models.Model):
        if not isinstance(valor, modelo) or not _guardada(valor):
            raise AuditoriaInvalida(f'{nombre} requiere un {modelo.__name__} guardado.')
        return Ambito(tipo, valor.pk)
    if not isinstance(valor, uuid.UUID) or not modelo.objects.filter(pk=valor).exists():
        raise AuditoriaInvalida(f'{nombre} requiere un {modelo.__name__} existente.')
    return Ambito(tipo, valor)


def ambito_rancho(rancho):
    from apps.ranches.models import Ranch

    return _ambito_de(Ranch, 'RANCH', rancho, 'ambito_rancho')


def ambito_asociacion(asociacion):
    from apps.associations.models import Association

    return _ambito_de(Association, 'ASSOCIATION', asociacion, 'ambito_asociacion')


def ambito_cuenta(usuario):
    """Ámbito de una cuenta: usa ``public_id``; la llave interna nunca sale del servidor."""
    if not isinstance(usuario, get_user_model()) or not _guardada(usuario):
        raise AuditoriaInvalida('ambito_cuenta requiere un Usuario guardado.')
    return Ambito('ACCOUNT', usuario.public_id)


@dataclass(frozen=True)
class Recurso:
    tipo: str
    id: uuid.UUID

    def __post_init__(self):
        if not isinstance(self.tipo, str) or not TIPO_RECURSO_RE.fullmatch(self.tipo):
            raise AuditoriaInvalida('Tipo de recurso con forma inválida.')
        if not isinstance(self.id, uuid.UUID):
            raise AuditoriaInvalida('El identificador del recurso debe ser un UUID.')


def recurso_de(objeto):
    """Recurso exacto a partir de una instancia guardada o de un ``Recurso`` explícito."""
    if isinstance(objeto, Recurso):
        return objeto
    if isinstance(objeto, get_user_model()):
        if not _guardada(objeto):
            raise AuditoriaInvalida('El usuario debe estar guardado.')
        return Recurso('Usuario', objeto.public_id)
    if isinstance(objeto, models.Model):
        if not _guardada(objeto) or not isinstance(objeto.pk, uuid.UUID):
            raise AuditoriaInvalida('El recurso debe estar guardado y tener UUID antes de auditarse.')
        return Recurso(type(objeto).__name__, objeto.pk)
    raise AuditoriaInvalida('Recurso no reconocido: pasa una instancia guardada o un Recurso.')


# --- Campos sensibles ----------------------------------------------------------------------

#: Indican un secreto aunque formen parte de una palabra (``newpassword``, ``refreshToken``).
SENSIBLES_SUBCADENA = (
    'password', 'passwd', 'passphrase', 'passcode', 'contrasena', 'secret', 'token', 'apikey',
    'authorization', 'bearer', 'credential', 'credencial', 'cookie', 'signature', 'privatekey',
)
#: Indican un secreto como palabra completa del nombre (``mfa_seed``, ``code_sha256``).
SENSIBLES_PALABRA = frozenset({
    'pwd', 'otp', 'totp', 'hotp', 'mfa', 'seed', 'salt', 'hash', 'digest', 'hmac', 'sha1', 'sha256',
    'sha512', 'md5', 'jwt', 'cvv', 'cvc', 'firma', 'nonce', 'pem',
})
#: Solo son secretos si van solos o junto a un calificador de credencial (``api_key``,
#: ``clave_s3``, ``verification_code``); ``clave_upp``, ``sort_key`` o ``breed_code`` no.
SENSIBLES_DEBILES = frozenset({
    'key', 'keys', 'clave', 'claves', 'llave', 'pin', 'nip', 'pass', 'refresh', 'code', 'codigo',
})
CALIFICADORES_CREDENCIAL = frozenset({
    'api', 'secret', 'secreto', 'secreta', 'private', 'privada', 'privado', 'access', 'acceso',
    'signing', 'firma', 'cifrado', 'encryption', 'crypto', 'verification', 'verificacion',
    'recovery', 'recuperacion', 'reset', 'auth', 'login', 'mfa', 'otp', 'sms', 'session', 'sesion',
    'challenge', 'desafio', 's3', 'aws', 'bearer', 'client', 'master', 'maestra', 'ssh', 'gpg',
    'one', 'time', 'unico',
})
#: Último término que describe un metadato del secreto, no el secreto: ``tokens_used``,
#: ``password_changed_at``, ``token_type``, ``refresh_interval``.
SUFIJOS_METADATO = frozenset({
    'used', 'count', 'total', 'num', 'numero', 'cantidad', 'limit', 'limite', 'max', 'min', 'length',
    'longitud', 'len', 'size', 'tamano', 'at', 'en', 'fecha', 'date', 'ttl', 'interval', 'intervalo',
    'expires', 'expira', 'expiry', 'vencimiento', 'type', 'tipo', 'version', 'enabled', 'habilitado',
    'required', 'requerido', 'policy', 'politica', 'attempts', 'intentos', 'changed', 'set', 'status', 'estado',
})
#: Palabras de negocio que contienen una subcadena sensible.
NO_SENSIBLES = frozenset({'secretaria', 'secretario', 'secretarias', 'secretarios', 'secretariado'})


def _normalizar(texto):
    sin_acentos = unicodedata.normalize('NFKD', texto)
    return ''.join(c for c in sin_acentos if not unicodedata.combining(c)).casefold()


def _palabras(nombre):
    separado = re.sub(r'([a-z0-9])([A-Z])', r'\1_\2', str(nombre))
    return [p for p in re.split(r'[^0-9a-z]+', _normalizar(separado)) if p]


def es_campo_sensible(nombre, adicionales=()):
    """Criterio único de campo sensible. Ver README, «API-055», «Secretos y binarios».

    Ante la duda, un servicio declara sus campos con ``adicionales`` (``sensibles=``).
    """
    if nombre in set(adicionales):
        return True
    palabras = _palabras(nombre)
    if not palabras:
        return False
    if len(palabras) > 1 and palabras[-1] in SUFIJOS_METADATO:
        return False
    for palabra in palabras:
        if palabra in NO_SENSIBLES:
            continue
        if palabra in SENSIBLES_PALABRA or any(s in palabra for s in SENSIBLES_SUBCADENA):
            return True
    if any(p in SENSIBLES_DEBILES for p in palabras):
        otras = [p for p in palabras if p not in SENSIBLES_DEBILES]
        return not otras or any(p in CALIFICADORES_CREDENCIAL for p in otras)
    return False


# --- Valores -------------------------------------------------------------------------------


def _clave_huella():
    return hmac.new(settings.SECRET_KEY.encode(), b'oviapi:auditoria-huella', hashlib.sha256).digest()


def _omitido(motivo, datos):
    """Tamaño y huella HMAC-SHA256 con una clave derivada del servidor: un valor corto (un
    código de 6 dígitos) no se puede recuperar por fuerza bruta sin la clave."""
    return {
        'omitido': motivo,
        'tamano_bytes': len(datos),
        'huella': hmac.new(_clave_huella(), datos, hashlib.sha256).hexdigest(),
    }


def _escalar(valor):
    if valor is None or isinstance(valor, bool):
        return valor
    if isinstance(valor, int):
        return valor
    if isinstance(valor, float):
        if not math.isfinite(valor):
            raise AuditoriaInvalida('Un valor auditado no puede ser infinito ni NaN.')
        return valor
    if isinstance(valor, Decimal):
        if not valor.is_finite():
            raise AuditoriaInvalida('Un decimal auditado debe ser finito.')
        return format(valor, 'f')
    if isinstance(valor, datetime):
        if valor.tzinfo is not None:
            valor = valor.astimezone(dt_timezone.utc)
        return valor.isoformat()
    if isinstance(valor, (date, time)):
        return valor.isoformat()
    if isinstance(valor, uuid.UUID):
        return str(valor)
    if isinstance(valor, models.Model):
        return _escalar(valor.pk)
    if isinstance(valor, (bytes, bytearray, memoryview)):
        return _omitido('BINARIO', bytes(valor))
    if isinstance(valor, str):
        if len(valor) > MAX_TEXTO_CAMBIO:
            return _omitido('DEMASIADO_GRANDE', valor.encode('utf-8'))
        return valor
    raise AuditoriaInvalida(f'Tipo no auditable: {type(valor).__name__}.')


def _arbol(valor, sensibles):
    """Objetos y listas a cualquier profundidad; las llaves sensibles pierden su valor."""
    if isinstance(valor, dict):
        resultado = {}
        for llave, contenido in valor.items():
            if not isinstance(llave, str):
                raise AuditoriaInvalida('Las llaves de un objeto auditado deben ser texto.')
            resultado[llave] = dict(REDACTADO) if es_campo_sensible(llave, sensibles) else _arbol(contenido, sensibles)
        return resultado
    if isinstance(valor, (list, tuple)):
        return [_arbol(v, sensibles) for v in valor]
    return _escalar(valor)


def valor_auditable(valor, sensibles=()):
    """Serializa un valor tipado de forma estable y acotada para guardarlo en ``changes``.

    None, booleanos y enteros quedan igual; Decimal como texto sin exponente y con su escala;
    fechas, horas e instantes en ISO 8601 (instantes en UTC); UUID como texto; instancias como
    su llave. En objetos y listas, a cualquier profundidad, una llave sensible pierde su valor.
    Binarios, textos de más de 2,000 caracteres y objetos o listas de más de 4,000 en JSON se
    sustituyen por tamaño y huella. Es idempotente: aplicarlo dos veces da lo mismo.
    """
    normalizado = _arbol(valor, sensibles)
    if isinstance(normalizado, (dict, list)):
        texto = json.dumps(normalizado, sort_keys=True, ensure_ascii=False, separators=(',', ':'))
        if len(texto) > MAX_JSON_CAMBIO:
            return _omitido('DEMASIADO_GRANDE', texto.encode('utf-8'))
    return normalizado


def _redactado(nombre):
    return {'field': nombre, 'changed': True, 'redacted': 'SENSITIVE'}


def _es_redaccion(cambio):
    return set(cambio) == {'field', 'changed', 'redacted'} and cambio['changed'] is True and cambio['redacted'] == 'SENSITIVE'


def _comprobar_total(cambios):
    if len(cambios) > MAX_CAMPOS_CAMBIO:
        raise AuditoriaInvalida(f'Demasiados campos en un evento (máximo {MAX_CAMPOS_CAMBIO}).')
    total = len(json.dumps(cambios, ensure_ascii=False, separators=(',', ':')))
    if total > MAX_TOTAL_CAMBIOS:
        raise AuditoriaInvalida(f'Los cambios de un evento superan {MAX_TOTAL_CAMBIOS} caracteres.')
    return cambios


def calcular_cambios(antes, despues, *, sensibles=()):
    """Lista ``{field, before, after}`` de los campos cuyo valor cambió, en orden alfabético.

    ``antes`` y ``despues`` son diccionarios de valores tipados (los mismos campos o un
    subconjunto). Un campo sensible se registra como ``{field, changed: true, redacted:
    "SENSITIVE"}``, sin valores ni huella. Un campo ausente de un lado cuenta como null.
    """
    if not isinstance(antes, dict) or not isinstance(despues, dict):
        raise AuditoriaInvalida('calcular_cambios recibe dos diccionarios.')
    cambios = []
    for nombre in sorted(set(antes) | set(despues), key=str):
        if not isinstance(nombre, str) or not CAMPO_RE.fullmatch(nombre):
            raise AuditoriaInvalida('Nombre de campo con forma inválida.')
        anterior, nuevo = antes.get(nombre), despues.get(nombre)
        if anterior == nuevo and type(anterior) is type(nuevo):
            continue
        if es_campo_sensible(nombre, sensibles):
            cambios.append(_redactado(nombre))
            continue
        anterior_v, nuevo_v = valor_auditable(anterior, sensibles), valor_auditable(nuevo, sensibles)
        if anterior_v == nuevo_v and type(anterior_v) is type(nuevo_v):
            continue
        cambios.append({'field': nombre, 'before': anterior_v, 'after': nuevo_v})
    return _comprobar_total(cambios)


def _validar_cambios(cambios, sensibles):
    """Revisa una lista ya armada con las mismas reglas que ``calcular_cambios``.

    Acepta tal cual una entrada ya redactada (aunque quien llama no repita ``sensibles``).
    """
    if not isinstance(cambios, (list, tuple)):
        raise AuditoriaInvalida('changes debe ser una lista.')
    limpios, vistos = [], set()
    for cambio in cambios:
        if not isinstance(cambio, dict) or not isinstance(cambio.get('field'), str):
            raise AuditoriaInvalida('Cada cambio requiere field.')
        nombre = cambio['field']
        if not CAMPO_RE.fullmatch(nombre) or nombre in vistos:
            raise AuditoriaInvalida('Campo de cambio inválido o repetido.')
        vistos.add(nombre)
        if _es_redaccion(cambio) or es_campo_sensible(nombre, sensibles):
            limpios.append(_redactado(nombre))
            continue
        if set(cambio) != {'field', 'before', 'after'}:
            raise AuditoriaInvalida('Cada cambio lleva exactamente field, before y after.')
        limpios.append({
            'field': nombre,
            'before': valor_auditable(cambio['before'], sensibles),
            'after': valor_auditable(cambio['after'], sensibles),
        })
    return _comprobar_total(limpios)


# --- Motivo y actor ------------------------------------------------------------------------


def normalizar_motivo(motivo, *, requerido):
    """Motivo recortado. Requerido: 10 a 1,000 caracteres. Opcional: vacío o hasta 1,000."""
    if motivo is None:
        motivo = ''
    if not isinstance(motivo, str):
        raise MotivoInvalido('El motivo debe ser texto.', 'INVALID_FORMAT')
    if '\x00' in motivo:
        raise MotivoInvalido('El motivo contiene caracteres no permitidos.', 'INVALID_FORMAT')
    motivo = motivo.strip()
    if len(motivo) > AUDIT_MAX_REASON:
        raise MotivoInvalido(f'El motivo admite máximo {AUDIT_MAX_REASON} caracteres.', 'OUT_OF_RANGE')
    if requerido:
        if not motivo:
            raise MotivoInvalido('El motivo es obligatorio para esta acción.', 'REQUIRED')
        if len(motivo) < AUDIT_MIN_REASON:
            raise MotivoInvalido(
                f'El motivo requiere de {AUDIT_MIN_REASON} a {AUDIT_MAX_REASON} caracteres.', 'OUT_OF_RANGE',
            )
    return motivo


def _actor(actor, regla_sistema):
    if (actor is None) == (regla_sistema is None):
        raise AuditoriaInvalida('Indica un usuario real o una regla de sistema, exactamente uno.')
    if actor is not None:
        if not isinstance(actor, get_user_model()) or not _guardada(actor):
            raise AuditoriaInvalida('El actor debe ser un Usuario guardado, no un identificador.')
        return 'USER', actor, ''
    if not isinstance(regla_sistema, str) or not REGLA_RE.fullmatch(regla_sistema) or regla_sistema not in REGLAS_SISTEMA:
        raise AuditoriaInvalida('Regla de sistema no declarada en apps.auditing.services.REGLAS_SISTEMA.')
    return 'SYSTEM', None, regla_sistema


def _accion(accion):
    if not isinstance(accion, str) or not ACCION_RE.fullmatch(accion) or accion not in ACCIONES:
        raise AuditoriaInvalida('Acción no publicada en apps.auditing.services.ACCIONES.')
    return accion


def _motivo_requerido(accion, actor_tipo, exigir_motivo, compensa):
    if compensa is not None:
        return True
    if actor_tipo == 'SYSTEM':
        return False
    return exigir_motivo or accion in ACCIONES_CON_MOTIVO


# --- Contexto para servicios con control de versión ---------------------------------------


@dataclass(frozen=True)
class ContextoAuditoria:
    """Datos de auditoría que un servicio recibe del servidor, nunca del cuerpo de la petición.

    Se valida al construirse (actor, ámbito, acción y motivo), antes de tocar la base. Lo usa
    ``apps.core.versioning.update_versioned`` para escribir el evento en su mismo bloque atómico.
    """

    ambito: Ambito
    actor: object = None
    regla_sistema: str = None
    accion: str = 'UPDATE'
    motivo: str = ''
    exigir_motivo: bool = False
    operacion: Operacion = None
    request_id: object = None
    resolution_id: object = None
    compensa: Auditoria = None
    responsable: object = None
    fecha_efectiva: date = None
    hora_efectiva: datetime = None
    sensibles: tuple = field(default_factory=tuple)

    def __post_init__(self):
        if not isinstance(self.ambito, Ambito):
            raise AuditoriaInvalida('El ámbito debe ser un Ambito tipado.')
        tipo, _, _ = _actor(self.actor, self.regla_sistema)
        _accion(self.accion)
        motivo = normalizar_motivo(
            self.motivo, requerido=_motivo_requerido(self.accion, tipo, self.exigir_motivo, self.compensa),
        )
        object.__setattr__(self, 'motivo', motivo)

    def registrar(self, recurso, *, antes, despues, version_antes, version_despues, using=None):
        # Los cambios se calculan dentro del bloque protegido de registrar_auditoria.
        return registrar_auditoria(
            ambito=self.ambito, recurso=recurso, accion=self.accion, actor=self.actor,
            regla_sistema=self.regla_sistema, motivo=self.motivo, exigir_motivo=self.exigir_motivo,
            antes=antes, despues=despues,
            version_antes=version_antes, version_despues=version_despues, responsable=self.responsable,
            operacion=self.operacion, resolution_id=self.resolution_id, fecha_efectiva=self.fecha_efectiva,
            hora_efectiva=self.hora_efectiva, request_id=self.request_id, compensa=self.compensa,
            sensibles=self.sensibles, using=using,
        )


# --- Escritura -----------------------------------------------------------------------------


def _uuid_opcional(valor, nombre):
    if valor is None:
        return None
    if isinstance(valor, uuid.UUID):
        return valor
    if isinstance(valor, str):
        try:
            return uuid.UUID(valor)
        except ValueError:
            pass
    raise AuditoriaInvalida(f'{nombre} debe ser un UUID.')


def _version(valor, nombre):
    if valor is None:
        return None
    if type(valor) is not int or valor < 1:
        raise AuditoriaInvalida(f'{nombre} debe ser un entero positivo.')
    return valor


#: Datos que definen un evento de negocio. Un reintento con la misma operación debe coincidir
#: en todos; ``request_id`` puede cambiar en cada reintento (DOC-003 §1.7.18) y no cuenta.
CAMPOS_DEL_EVENTO = (
    'scope', 'resource_type', 'resource_id', 'action', 'actor_type', 'actor_id', 'system_rule',
    'responsable_id', 'before_version', 'after_version', 'changes', 'reason', 'resolution_id',
    'effective_date', 'effective_time', 'operation_id', 'compensates_id',
)


def _insertar(evento, using):
    """INSERT … ON CONFLICT DO NOTHING: si otra transacción ya insertó el mismo evento, espera
    a que confirme o revierta y no choca (sin IntegrityError que llegue como 500)."""
    models.QuerySet.bulk_create(Auditoria.objects.using(using).all(), [evento], ignore_conflicts=True)
    return Auditoria.objects.using(using).filter(pk=evento.pk).first()


def registrar_auditoria(
    *, ambito, recurso, accion, actor=None, regla_sistema=None, motivo='', exigir_motivo=False,
    cambios=None, antes=None, despues=None, version_antes=None, version_despues=None, responsable=None,
    operacion=None, resolution_id=None, fecha_efectiva=None, hora_efectiva=None, request_id=None,
    compensa=None, sensibles=(), using=None,
):
    """Escribe un evento de auditoría en el bloque atómico en curso y lo devuelve.

    Los cambios llegan como lista (``cambios``, de ``calcular_cambios`` o equivalente, que se
    vuelve a revisar) o como dos diccionarios (``antes`` y ``despues``). Con ``operacion``, un
    evento idéntico ya registrado se devuelve sin escribir otro; uno distinto es una anomalía.
    Cualquier fallo marca para revertirse el bloque atómico en curso.
    """
    using = using or DEFAULT_DB_ALIAS
    if not connections[using].in_atomic_block:
        raise AuditoriaFueraDeTransaccion(
            'La auditoría debe escribirse dentro de transaction.atomic(), en el mismo bloque que el hecho.'
        )
    try:
        if not isinstance(ambito, Ambito):
            raise AuditoriaInvalida('El ámbito debe ser un Ambito tipado (ambito_rancho, ambito_asociacion o ambito_cuenta).')
        destino = recurso_de(recurso)
        accion = _accion(accion)
        actor_tipo, actor, regla = _actor(actor, regla_sistema)
        motivo = normalizar_motivo(
            motivo, requerido=_motivo_requerido(accion, actor_tipo, exigir_motivo, compensa),
        )
        version_antes = _version(version_antes, 'version_antes')
        version_despues = _version(version_despues, 'version_despues')
        if accion in AUDIT_CREATION_ACTIONS and (version_antes is not None or version_despues is None):
            raise AuditoriaInvalida('Un alta no tiene versión anterior y sí versión resultante.')
        if accion in ACCIONES_DE_CAMBIO and (version_antes is None or version_despues is None):
            raise AuditoriaInvalida('Una acción de cambio exige versión anterior y resultante.')
        if version_antes is not None and (version_despues is None or version_despues <= version_antes):
            raise AuditoriaInvalida('La versión resultante debe ser mayor que la anterior.')
        if responsable is not None and (not isinstance(responsable, get_user_model()) or not _guardada(responsable)):
            raise AuditoriaInvalida('El responsable debe ser un Usuario guardado.')
        if operacion is not None and (not isinstance(operacion, Operacion) or not _guardada(operacion)):
            raise AuditoriaInvalida('La operación debe ser una Operacion guardada.')
        if compensa is not None:
            if not isinstance(compensa, Auditoria) or not _guardada(compensa):
                raise AuditoriaInvalida('La compensación debe referir a un evento de auditoría guardado.')
            if (compensa.resource_type, compensa.resource_id, compensa.scope) != (destino.tipo, destino.id, ambito.scope):
                raise AuditoriaInvalida('La compensación debe referir a un evento del mismo recurso y ámbito.')
            if Auditoria.objects.using(using).filter(compensates=compensa).exists():
                raise AuditoriaInvalida('Ese evento ya fue compensado; una nueva reversión compensa a la compensación.')
        if fecha_efectiva is not None and (not isinstance(fecha_efectiva, date) or isinstance(fecha_efectiva, datetime)):
            raise AuditoriaInvalida('fecha_efectiva debe ser una fecha.')
        if hora_efectiva is not None and (not isinstance(hora_efectiva, datetime) or hora_efectiva.tzinfo is None):
            raise AuditoriaInvalida('hora_efectiva debe ser un instante con zona; no se completa una hora desconocida.')
        if cambios is not None and (antes is not None or despues is not None):
            raise AuditoriaInvalida('Pasa cambios o antes/despues, no ambos.')
        if cambios is None:
            cambios = calcular_cambios(antes or {}, despues or {}, sensibles=sensibles)
        cambios = _validar_cambios(list(cambios) if isinstance(cambios, (list, tuple)) else cambios, sensibles)

        evento = Auditoria(
            scope=ambito.scope,
            resource_type=destino.tipo,
            resource_id=destino.id,
            action=accion,
            actor_type=actor_tipo,
            actor=actor,
            system_rule=regla,
            responsable=responsable,
            before_version=version_antes,
            after_version=version_despues,
            changes=cambios,
            reason=motivo,
            resolution_id=_uuid_opcional(resolution_id, 'resolution_id'),
            effective_date=fecha_efectiva,
            effective_time=hora_efectiva,
            operation=operacion,
            request_id=_uuid_opcional(request_id, 'request_id'),
            compensates=compensa,
            # BaseRegistro coherente con el actor (restricción auditoria_metadatos_coherentes).
            created_by=actor,
            created_by_type=actor_tipo,
            created_by_rule=regla,
            updated_by=actor,
        )
        guardado = _insertar(evento, using)
        if guardado is not None:
            return guardado
        if operacion is None:
            raise AuditoriaInvalida('No se pudo registrar el evento: entra en conflicto con otro existente.')
        existente = Auditoria.objects.using(using).get(
            operation=operacion, resource_type=destino.tipo, resource_id=destino.id, action=accion,
        )
        if any(_valor_del_evento(existente, c) != _valor_del_evento(evento, c) for c in CAMPOS_DEL_EVENTO):
            raise AuditoriaInvalida(
                'La operación ya registró este evento con otro contenido (actor, versiones, cambios o motivo): es una anomalía.'
            )
        return existente
    except BaseException:
        # Sin rastro no hay hecho: el bloque atómico en curso no puede confirmarse, aunque se
        # capture esto. Un atomic() interno que solo envuelva la auditoría escapa a esto.
        transaction.set_rollback(True, using=using)
        raise


def _valor_del_evento(evento, campo):
    valor = getattr(evento, campo)
    if campo == 'effective_time' and valor is not None:
        return valor.astimezone(dt_timezone.utc)
    return valor
