"""Registro de cuentas y verificación de contactos (API-005, RF-01, regla 2.5).

Toda la lógica de límites y desafíos vive aquí, dentro de transacciones y
respaldada por la base (varios workers comparten los mismos límites).

Orden de bloqueo, igual en todas las operaciones (evita interbloqueos):

1. Bloqueos consultivos de PostgreSQL, siempre en este orden y solo los que
   apliquen: origen → destino (huella del contacto).
2. Filas de cuentas con ``select_for_update``, en orden de llave primaria.
3. Filas de desafíos.

- Registro: origen.
- Solicitud de desafío: origen → destino → cuenta → desafíos de la cuenta.
- Confirmación: destino → cuenta propia → desafío. Las demás cuentas que
  tengan ese contacto verificado solo se consultan: nunca se bloquean ni se
  modifican.
"""

import hashlib
import hmac
import logging
import math
import re
import secrets
import struct
import uuid
from dataclasses import dataclass
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.hashers import check_password, make_password
from django.db import IntegrityError, connection, transaction
from django.db.models.functions import Lower
from django.utils import timezone
from rest_framework.exceptions import ErrorDetail, NotFound, PermissionDenied, Throttled, ValidationError
from rest_framework_simplejwt.exceptions import TokenError as JWTTokenError
from rest_framework_simplejwt.settings import api_settings as jwt_api_settings
from rest_framework_simplejwt.tokens import RefreshToken

from apps.core.exceptions import ServiceUnavailable, StateConflict
from apps.auditing.services import ambito_cuenta, registrar_auditoria

from .contacts import ContactFormatError, canonical_contact, normalize_email, normalize_phone, same_contact
from .delivery import DeliveryUnavailable, get_delivery_backend
from .models import (
    DesafioVerificacion,
    RegistroOrigen,
    RegistroSeguridadSesion,
    SesionDispositivo,
    TokenRenovacion,
    User,
)

logger = logging.getLogger(__name__)

# Valores fijados por la regla 2.5 del SRS; no son configurables.
CHALLENGE_TTL = timedelta(minutes=10)
CHALLENGE_MAX_ATTEMPTS = 5
RESEND_INTERVAL = timedelta(seconds=60)
SENDS_PER_HOUR = 5
HOUR = timedelta(hours=1)
DAY = timedelta(days=1)
CODE_DIGITS = 6

CHANNEL_FIELDS = {
    'PHONE': ('phone', 'phone_verified', 'phone_verified_at'),
    'EMAIL': ('email', 'email_verified', 'email_verified_at'),
}


def now():
    """Reloj del servicio; las pruebas lo sustituyen con ``unittest.mock.patch``."""
    return timezone.now()


def _derived_key(purpose):
    return hmac.new(settings.SECRET_KEY.encode(), f'oviapi:{purpose}'.encode(), hashlib.sha256).digest()


def origin_fingerprint(origin_key):
    """Huella HMAC del origen (IPv4 o red IPv6 /64). La IP nunca se guarda en claro."""
    return hmac.new(_derived_key('origen'), (origin_key or '').encode(), hashlib.sha256).hexdigest()


def destination_fingerprint(channel, contact):
    """Huella HMAC del contacto canónico. El contacto no se guarda en tablas de límites."""
    value = f'{channel}:{canonical_contact(channel, contact)}'
    return hmac.new(_derived_key('destino'), value.encode(), hashlib.sha256).hexdigest()


def code_fingerprint(challenge_id, code):
    key = hmac.new(_derived_key('codigo-verificacion'), str(challenge_id).encode(), hashlib.sha256).digest()
    return hmac.new(key, code.encode(), hashlib.sha256).hexdigest()


def _advisory_lock(namespace, value):
    digest = hashlib.sha256(f'{namespace}:{value}'.encode()).digest()
    key = struct.unpack('>q', digest[:8])[0]
    with connection.cursor() as cursor:
        cursor.execute('SELECT pg_advisory_xact_lock(%s)', [key])


def _retry_after(until, current):
    return max(1, math.ceil((until - current).total_seconds()))


def _check_window(queryset, *, limit, window, current):
    recent = list(
        queryset.filter(created_at__gt=current - window).order_by('created_at')
        .values_list('created_at', flat=True)[:limit]
    )
    if len(recent) >= limit:
        raise Throttled(wait=_retry_after(recent[0] + window, current))


def _check_interval(queryset, *, interval, current):
    last = queryset.order_by('-created_at').values_list('created_at', flat=True).first()
    if last is not None and current - last < interval:
        raise Throttled(wait=_retry_after(last + interval, current))


def _audit(*, user, action, actor, rule, before, after, antes=None, despues=None):
    # API-055: la escribe el servicio único, en la transacción en curso. La regla solo
    # identifica al actor cuando es el sistema; con un usuario real no se guarda. El
    # instante de registro lo fija la base. ``antes``/``despues`` llevan solo indicadores e
    # instantes, nunca el teléfono ni el correo.
    registrar_auditoria(
        ambito=ambito_cuenta(user),
        recurso=user,
        accion=action,
        actor=actor,
        regla_sistema=None if actor else rule,
        version_antes=before,
        version_despues=after,
        antes=antes or {},
        despues=despues or {},
    )


# --- Registro -----------------------------------------------------------------

def current_privacy_notice_version():
    return (getattr(settings, 'PRIVACY_NOTICE_VERSION', '') or '').strip()


def register_account(*, nombre, telefono, email, password, privacy_notice_version, origin_hash):
    """Crea siempre una cuenta nueva; nunca consulta si el contacto ya existe.

    Los datos llegan validados por el serializador. Teléfono y correo quedan
    como declaración sin verificar.
    """
    limit = settings.REGISTRATION_RATE_LIMIT_PER_HOUR
    with transaction.atomic():
        _advisory_lock('origen', origin_hash)
        current = now()
        RegistroOrigen.objects.filter(created_at__lte=current - HOUR).delete()
        _check_window(RegistroOrigen.objects.filter(origin_hash=origin_hash), limit=limit, window=HOUR, current=current)

        user = User(
            nombre=nombre,
            phone=telefono,
            email=email,
            privacy_notice_version=privacy_notice_version,
            privacy_accepted_at=current,
            date_joined=current,
        )
        user.set_password(password)
        user.save()
        RegistroOrigen.objects.create(origin_hash=origin_hash, created_at=current)
        _audit(
            user=user, action='CREATE', actor=user, rule='registro_cuenta', before=None, after=user.version,
            despues={
                'status': user.status, 'phone_verified': user.phone_verified, 'email_verified': user.email_verified,
                'privacy_notice_version': user.privacy_notice_version, 'privacy_accepted_at': user.privacy_accepted_at,
            },
        )
    return user


# --- Desafíos -----------------------------------------------------------------

def _ensure_active(user):
    if user.status != 'ACTIVE' or not user.is_active:
        raise PermissionDenied()


def request_challenge(*, user, channel, value, origin_hash):
    """Crea un desafío y entrega su código. ``value`` llega normalizado.

    Límites, todos en ventanas móviles respaldadas por la base:
    por cuenta y canal 60 s; por cuenta 5/hora; por origen 5/hora; por destino
    (huella del contacto, todas las cuentas y orígenes) intervalo, por hora y
    por día configurables.
    """
    contact_field, verified_field, _ = CHANNEL_FIELDS[channel]
    public_field = 'telefono' if channel == 'PHONE' else 'email'

    backend = get_delivery_backend()
    if not backend.available():
        # Sin proveedor no se crea el desafío ni se consumen límites.
        raise ServiceUnavailable()

    destination_hash = destination_fingerprint(channel, value)
    with transaction.atomic():
        _advisory_lock('origen', origin_hash)
        _advisory_lock('destino', destination_hash)
        account = User.objects.select_for_update().get(pk=user.pk)
        _ensure_active(account)

        declared = getattr(account, contact_field)
        if not same_contact(channel, declared, value):
            raise ValidationError({public_field: [ErrorDetail('No coincide con el contacto declarado.', code='invalid')]})
        if getattr(account, verified_field):
            # Decisión conservadora: ya verificado es un estado que impide la
            # operación (409); no se emite otro código ni se consume límite.
            raise StateConflict()

        current = now()
        own = DesafioVerificacion.objects.filter(user=account)
        _check_interval(own.filter(channel=channel), interval=RESEND_INTERVAL, current=current)
        _check_window(own, limit=SENDS_PER_HOUR, window=HOUR, current=current)
        _check_window(
            DesafioVerificacion.objects.filter(origin_hash=origin_hash),
            limit=SENDS_PER_HOUR, window=HOUR, current=current,
        )
        # Límite por destino: acota los envíos y los intentos totales contra un
        # contacto aunque lo declaren muchas cuentas desde muchos orígenes. La
        # respuesta es el mismo 429 que los demás límites (ver README).
        to_destination = DesafioVerificacion.objects.filter(destination_hash=destination_hash)
        _check_interval(
            to_destination,
            interval=timedelta(seconds=settings.VERIFICATION_DESTINATION_RESEND_SECONDS), current=current,
        )
        _check_window(to_destination, limit=settings.VERIFICATION_DESTINATION_SENDS_PER_HOUR, window=HOUR, current=current)
        _check_window(to_destination, limit=settings.VERIFICATION_DESTINATION_SENDS_PER_DAY, window=DAY, current=current)

        # Un código nuevo invalida el anterior del mismo canal.
        own.filter(channel=channel, status='PENDING').update(status='SUPERSEDED')

        challenge_id = uuid.uuid4()
        code = f'{secrets.randbelow(10 ** CODE_DIGITS):0{CODE_DIGITS}d}'
        challenge = DesafioVerificacion.objects.create(
            id=challenge_id,
            user=account,
            channel=channel,
            destination_hash=destination_hash,
            code_hash=code_fingerprint(challenge_id, code),
            created_at=current,
            expires_at=current + CHALLENGE_TTL,
            origin_hash=origin_hash,
        )
        # Pendiente con proveedor real: el envío ocurre dentro de la transacción
        # y con los bloqueos tomados (ver README).
        try:
            backend.send(channel=channel, destination=declared, code=code)
        except DeliveryUnavailable as exc:
            raise ServiceUnavailable() from exc
        except Exception as exc:  # noqa: BLE001 - cualquier fallo del proveedor es indisponibilidad
            # Solo el tipo: nunca destino, código ni mensaje del proveedor.
            logger.error('Fallo de la entrega de códigos: %s', type(exc).__name__)
            raise ServiceUnavailable() from None
    return challenge


@dataclass(frozen=True)
class ConfirmationResult:
    ok: bool
    challenge: DesafioVerificacion | None = None
    # El código era correcto, pero otra cuenta conserva ese contacto verificado.
    withheld: bool = False


def _verified_holders(channel, contact):
    """Cuentas con ese contacto verificado, con la misma forma canónica que la restricción."""
    if channel == 'EMAIL':
        return User.objects.annotate(email_canonical=Lower('email')).filter(
            email_verified=True, email_canonical=canonical_contact(channel, contact),
        )
    return User.objects.filter(phone_verified=True, phone=contact)


def _confirm(*, user, challenge_id, code):
    target = (
        DesafioVerificacion.objects.filter(pk=challenge_id, user_id=user.pk)
        .values('channel', 'destination_hash').first()
    )
    if target is None:
        raise NotFound()
    channel, destination_hash = target['channel'], target['destination_hash']
    contact_field, verified_field, verified_at_field = CHANNEL_FIELDS[channel]

    # El contacto se toma del declarado por la cuenta; si cambió desde que se
    # pidió el desafío, la huella no coincide y el desafío no sirve.
    declared = User.objects.filter(pk=user.pk).values_list(contact_field, flat=True).first()
    if not declared or destination_fingerprint(channel, declared) != destination_hash:
        return ConfirmationResult(ok=False)

    _advisory_lock('destino', destination_hash)
    account = User.objects.select_for_update().get(pk=user.pk)
    _ensure_active(account)

    challenge = DesafioVerificacion.objects.select_for_update().get(pk=challenge_id)
    current = now()
    usable = (
        challenge.status == 'PENDING'
        and current < challenge.expires_at
        and challenge.attempts < CHALLENGE_MAX_ATTEMPTS
        and same_contact(channel, getattr(account, contact_field), declared)
    )
    if not usable:
        return ConfirmationResult(ok=False)

    if not hmac.compare_digest(challenge.code_hash, code_fingerprint(challenge.id, code)):
        challenge.attempts += 1
        if challenge.attempts >= CHALLENGE_MAX_ATTEMPTS:
            challenge.status = 'LOCKED'
        challenge.save(update_fields=['attempts', 'status'])
        return ConfirmationResult(ok=False)

    # Otra cuenta conserva ese contacto verificado. La confirmación ordinaria
    # prueba la posesión, pero no reasigna el medio: la otra cuenta no se
    # consulta más que para saber que existe y no se bloquea, modifica ni
    # audita. El código queda gastado (un uso), la cuenta que confirma sigue
    # sin verificar y solo ella conserva el rastro. Reasignar un contacto exige
    # un procedimiento propio con autorización, aviso y trazabilidad (API-007).
    # El bloqueo del destino serializa esta consulta con cualquier otra
    # confirmación del mismo contacto.
    if _verified_holders(channel, declared).exclude(pk=account.pk).exists():
        challenge.status = 'WITHHELD'
        challenge.save(update_fields=['status'])
        _audit(
            user=account, action=f'{channel}_VERIFICATION_WITHHELD', actor=account,
            rule='contacto_verificado_en_otra_cuenta', before=None, after=None,
        )
        return ConfirmationResult(ok=False, withheld=True)

    challenge.status = 'VERIFIED'
    challenge.verified_at = current
    challenge.save(update_fields=['status', 'verified_at'])

    before = account.version
    antes = {verified_field: getattr(account, verified_field), verified_at_field: getattr(account, verified_at_field)}
    setattr(account, verified_field, True)
    setattr(account, verified_at_field, current)
    account.version += 1
    account.save(update_fields=[verified_field, verified_at_field, 'version', 'updated_at'])
    _audit(
        user=account, action=f'{channel}_VERIFIED', actor=account,
        rule='verificacion_contacto', before=before, after=account.version,
        antes=antes, despues={verified_field: True, verified_at_field: current},
    )
    return ConfirmationResult(ok=True, challenge=challenge)


def confirm_challenge(*, user, challenge_id, code):
    """Confirma un desafío. Todo rechazo del código usa la misma respuesta genérica.

    Incorrecto, vencido, usado, sustituido o bloqueado producen el mismo 400
    sin decir la causa. El intento fallido se guarda antes de responder.

    Con el código correcto, si otra cuenta conserva ese contacto verificado la
    respuesta es ``409 STATE_CONFLICT`` sin detalles: no dice qué cuenta es ni
    da datos suyos, y esa cuenta no cambia. Solo llega aquí quien demostró la
    posesión del contacto; antes del código correcto la respuesta es la misma
    exista o no otra cuenta.
    """
    try:
        with transaction.atomic():
            result = _confirm(user=user, challenge_id=challenge_id, code=code)
    except IntegrityError as exc:
        # No debería ocurrir: la consulta de titulares y la restricción usan la
        # misma forma canónica bajo el mismo bloqueo. Si ocurre, se revierte
        # todo y se registra solo el nombre de la restricción, nunca el contacto.
        constraint = getattr(getattr(exc.__cause__, 'diag', None), 'constraint_name', None)
        logger.error('Conflicto de unicidad al verificar un contacto: %s', constraint or 'desconocida')
        raise StateConflict() from None
    if result.withheld:
        # Fuera del bloque atómico: el código gastado y el rastro ya se confirmaron.
        raise StateConflict()
    if not result.ok:
        raise ValidationError({'code': [ErrorDetail('El código no es válido.', code='invalid')]})
    return result.challenge


# --- Acceso y sesiones de dispositivo (API-006) --------------------------------------------

SESSION_TTL = timedelta(days=30)
ACCESS_TTL = timedelta(minutes=15)
WEB_IDLE_TTL = timedelta(minutes=30)
REAUTHENTICATION_TTL = timedelta(minutes=5)
_DUMMY_PASSWORD_HASH = make_password(secrets.token_urlsafe(32))


def _security_event(*, event, origin_fingerprint_value, user=None, session=None, created_at=None):
    """Guarda únicamente tipo de evento, identidad opcional y huella HMAC de origen."""
    return RegistroSeguridadSesion.objects.create(
        event=event,
        origin_fingerprint=origin_fingerprint_value,
        user=user,
        session=session,
        created_at=created_at or now(),
    )


def _login_candidate(identifier):
    phone_like = identifier.startswith("+") or bool(re.fullmatch(r"[0-9()\s-]+", identifier))
    if phone_like:
        return "PHONE", normalize_phone(identifier)
    return "EMAIL", normalize_email(identifier).lower()


def login_account(*, identifier, password, client_type, device_id, device_name, origin_fingerprint_value):
    """Comprueba contacto verificado y contraseña sin revelar cuál comprobación falló."""
    try:
        channel, canonical = _login_candidate(identifier)
    except ContactFormatError:
        check_password(password, _DUMMY_PASSWORD_HASH)
        _security_event(event="LOGIN_FAILURE", origin_fingerprint_value=origin_fingerprint_value)
        return None

    if channel == "PHONE":
        user = User.objects.filter(phone=canonical, phone_verified=True).first()
    else:
        user = User.objects.annotate(email_canonical=Lower("email")).filter(
            email_canonical=canonical, email_verified=True,
        ).first()

    password_ok = check_password(password, user.password if user is not None else _DUMMY_PASSWORD_HASH)
    if user is None or not password_ok:
        _security_event(
            event="LOGIN_FAILURE", origin_fingerprint_value=origin_fingerprint_value, user=user,
        )
        return None

    with transaction.atomic():
        user = User.objects.select_for_update().filter(pk=user.pk).first()
        if user is None or user.status != "ACTIVE" or not user.is_active:
            _security_event(
                event="LOGIN_FAILURE", origin_fingerprint_value=origin_fingerprint_value, user=user,
            )
            return None
        current = now()
        session = SesionDispositivo.objects.create(
            user=user,
            device_id=device_id,
            device_name=device_name,
            client_type=client_type,
            started_at=current,
            absolute_expires_at=current + SESSION_TTL,
            last_user_activity_at=current,
            reauthenticated_at=current,
        )
        access_token, refresh_token, _ = _issue_session_tokens(session, current)
        _security_event(
            event="LOGIN_SUCCESS", origin_fingerprint_value=origin_fingerprint_value,
            user=user, session=session, created_at=current,
        )
    return session, access_token, refresh_token


def _issue_session_tokens(session, current):
    """Emite tokens Simple JWT y registra solamente el jti de renovación."""
    refresh = RefreshToken.for_user(session.user)
    refresh["session_id"] = str(session.pk)
    refresh["iat"] = int(current.timestamp())
    refresh_expiry = min(current + SESSION_TTL, session.absolute_expires_at)
    refresh["exp"] = int(refresh_expiry.timestamp())

    access = refresh.access_token
    access["session_id"] = str(session.pk)
    access["iat"] = int(current.timestamp())
    access["exp"] = int((current + ACCESS_TTL).timestamp())

    TokenRenovacion.objects.create(
        session=session,
        jti=refresh[jwt_api_settings.JTI_CLAIM],
        issued_at=current,
        expires_at=refresh_expiry,
    )
    return str(access), str(refresh), refresh_expiry


def _decode_refresh(raw_token):
    try:
        token = RefreshToken(raw_token)
        user_id = uuid.UUID(str(token.get(jwt_api_settings.USER_ID_CLAIM)))
        session_id = uuid.UUID(str(token.get("session_id")))
        jti = token.get(jwt_api_settings.JTI_CLAIM)
        if token.get("token_type") != "refresh" or not isinstance(jti, str) or not jti:
            return None
        return token, user_id, session_id, jti
    except (JWTTokenError, ValueError, TypeError, KeyError, AttributeError):
        return None


def _revoke_locked_session(session, *, current, reason, event, origin_fingerprint_value):
    if session.status == "ACTIVE":
        session.status = "REVOKED"
        session.revoked_at = current
        session.revocation_reason = reason
        session.save(update_fields=["status", "revoked_at", "revocation_reason"])
        TokenRenovacion.objects.filter(session=session, revoked_at__isnull=True).update(revoked_at=current)
        _security_event(
            event=event, origin_fingerprint_value=origin_fingerprint_value,
            user=session.user, session=session, created_at=current,
        )


def refresh_client_type(raw_token):
    decoded = _decode_refresh(raw_token)
    if decoded is None:
        return None
    _, user_id, session_id, jti = decoded
    record = TokenRenovacion.objects.select_related("session__user").filter(
        jti=jti, session_id=session_id, session__user__public_id=user_id,
    ).first()
    return record.session.client_type if record is not None else None


def rotate_refresh_token(*, raw_token, origin_fingerprint_value):
    """Consume exactamente una vez el refresh; en reutilización revoca toda la sesión."""
    decoded = _decode_refresh(raw_token)
    if decoded is None:
        return None
    _, user_id, session_id, jti = decoded
    reused = False
    result = None
    with transaction.atomic():
        session = SesionDispositivo.objects.select_for_update().select_related("user").filter(
            pk=session_id,
        ).first()
        if session is None:
            return None
        token_record = TokenRenovacion.objects.select_for_update().filter(
            jti=jti, session=session,
        ).first()
        if token_record is None:
            return None
        current = now()
        if session.status == "ACTIVE" and current >= session.absolute_expires_at:
            session.status = "EXPIRED"
            session.save(update_fields=["status"])
            TokenRenovacion.objects.filter(session=session, revoked_at__isnull=True).update(revoked_at=current)
            return None
        if token_record.consumed_at is not None:
            reused = True
            _revoke_locked_session(
                session, current=current, reason="REFRESH_REUSE_DETECTED",
                event="REFRESH_REUSE_DETECTED", origin_fingerprint_value=origin_fingerprint_value,
            )
        elif (
            token_record.revoked_at is not None
            or current >= token_record.expires_at
            or session.status != "ACTIVE"
            or current >= session.absolute_expires_at
            or session.user.public_id != user_id
            or session.user.status != "ACTIVE"
            or not session.user.is_active
            or (
                session.client_type == "WEB"
                and current - session.last_user_activity_at >= WEB_IDLE_TTL
            )
        ):
            return None
        else:
            token_record.consumed_at = current
            token_record.save(update_fields=["consumed_at"])
            access_token, refresh_token, _ = _issue_session_tokens(session, current)
            _security_event(
                event="REFRESH_ROTATED", origin_fingerprint_value=origin_fingerprint_value,
                user=session.user, session=session, created_at=current,
            )
            result = session, access_token, refresh_token
    if reused:
        return "REUSE_DETECTED"
    return result


def resolve_refresh_session(*, raw_token, origin_fingerprint_value):
    """Resuelve únicamente el refresh actual, para logout sin credencial Bearer."""
    decoded = _decode_refresh(raw_token)
    if decoded is None:
        return None
    _, user_id, session_id, jti = decoded
    with transaction.atomic():
        session = SesionDispositivo.objects.select_for_update().select_related("user").filter(
            pk=session_id,
        ).first()
        if session is None:
            return None
        token_record = TokenRenovacion.objects.select_for_update().filter(
            jti=jti, session=session,
        ).first()
        if token_record is None or token_record.consumed_at is not None or token_record.revoked_at is not None:
            return None
        current = now()
        if (
            token_record.session_id != session.pk
            or token_record.expires_at <= current
            or session.absolute_expires_at <= current
            or session.status != "ACTIVE"
            or session.user.public_id != user_id
            or session.user.status != "ACTIVE"
            or not session.user.is_active
        ):
            return None
        _revoke_locked_session(
            session, current=current, reason="LOGOUT", event="SESSION_REVOKED",
            origin_fingerprint_value=origin_fingerprint_value,
        )
        return session


def revoke_device_session(*, session, origin_fingerprint_value, reason="LOGOUT"):
    current = now()
    with transaction.atomic():
        locked = SesionDispositivo.objects.select_for_update().filter(
            pk=session.pk, status="ACTIVE",
        ).first()
        if locked is not None:
            _revoke_locked_session(
                locked, current=current, reason=reason, event="SESSION_REVOKED",
                origin_fingerprint_value=origin_fingerprint_value,
            )
    return current


def revoke_user_sessions(*, user, origin_fingerprint_value, reason="LOGOUT_ALL"):
    current = now()
    with transaction.atomic():
        sessions = list(
            SesionDispositivo.objects.select_for_update().filter(user=user, status="ACTIVE").order_by("id")
        )
        for session in sessions:
            _revoke_locked_session(
                session, current=current, reason=reason, event="SESSION_REVOKED",
                origin_fingerprint_value=origin_fingerprint_value,
            )
    return current


def reauthenticate_session(*, session, password, origin_fingerprint_value):
    """Revalida contraseña, actualiza actividad y evidencia reciente sin ampliar la sesión."""
    with transaction.atomic():
        locked = SesionDispositivo.objects.select_for_update().select_related("user").filter(
            pk=session.pk, status="ACTIVE",
        ).first()
        if locked is None:
            return None
        current = now()
        if (
            locked.absolute_expires_at <= current
            or locked.user.status != "ACTIVE"
            or not locked.user.is_active
            or not check_password(password, locked.user.password)
        ):
            return None
        locked.reauthenticated_at = current
        locked.last_user_activity_at = current
        locked.save(update_fields=["reauthenticated_at", "last_user_activity_at"])
        _security_event(
            event="REAUTHENTICATED", origin_fingerprint_value=origin_fingerprint_value,
            user=locked.user, session=locked, created_at=current,
        )
        return current
