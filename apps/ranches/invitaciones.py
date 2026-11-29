"""Invitaciones por teléfono con aceptación (RF-04, SRS §2.1; API-012).

Reglas que se respetan:
- Estados: PENDING, ACCEPTED, REJECTED, CANCELLED y EXPIRED; vencen a los 7 días.
- El canal es interno: crear, reenviar o cancelar no envía SMS, WhatsApp,
  correo ni enlaces.
- Aceptar exige sesión y que el teléfono verificado del destinatario sea el
  invitado. Al aceptar se vuelve a comprobar la autoridad del emisor y que los
  permisos sigan dentro de su perfil.
- Registrarse o verificar el teléfono no acepta en automático: la invitación
  solo aparece en la lista del destinatario.
- Solo el emisor cancela, y solo mientras está pendiente.
- Reenviar conserva el historial y da una vigencia nueva, sin duplicar accesos.
- No concede acceso antes de aceptar.
"""

import re
import uuid
from dataclasses import dataclass, field, replace
from datetime import timedelta

VIGENCIA = timedelta(days=7)

PENDING = "PENDING"
ACCEPTED = "ACCEPTED"
REJECTED = "REJECTED"
CANCELLED = "CANCELLED"
EXPIRED = "EXPIRED"


class InvitationError(Exception):
    code = "VALIDATION_ERROR"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or []


class InvitationForbidden(InvitationError):
    code = "PERMISSION_DENIED"


class InvitationStateConflict(InvitationError):
    code = "STATE_CONFLICT"


def normalize_phone(value):
    """Teléfono con código de país en formato E.164 (`+` y 8–15 dígitos)."""
    if not isinstance(value, str):
        raise InvitationError("El teléfono es inválido.", [{"field": "telefono", "code": "INVALID_FORMAT", "message": "Escribe el teléfono con código de país."}])
    limpio = re.sub(r"[\s\-().]", "", value)
    if limpio.startswith("00"):
        limpio = "+" + limpio[2:]
    if not re.fullmatch(r"\+[1-9]\d{7,14}", limpio):
        raise InvitationError(
            "El teléfono es inválido.",
            [{"field": "telefono", "code": "INVALID_FORMAT", "message": "Usa el código de país, por ejemplo +52 33 1234 5678."}],
        )
    return limpio


@dataclass(frozen=True)
class Invitacion:
    id: str
    rancho_id: str
    emisor_id: str
    telefono: str
    perfil: str
    permisos: frozenset
    creada: object
    vence: object
    estado: str = PENDING
    historial: tuple = field(default_factory=tuple)
    canal: str = "INTERNAL"

    def estado_en(self, ahora):
        if self.estado == PENDING and ahora >= self.vence:
            return EXPIRED
        return self.estado


def _registro(inv, accion, actor, ahora, motivo=""):
    return inv.historial + ({"accion": accion, "actor": actor, "instante": ahora, "motivo": motivo},)


class InvitationService:
    """`autoridad(emisor_id, rancho_id)` devuelve los permisos que el emisor puede
    conceder hoy (vacío si ya no puede invitar). `miembros(rancho_id)` devuelve
    los usuarios con vínculo activo en el rancho."""

    def __init__(self, autoridad, miembros, reloj, generar_id=None):
        self.autoridad = autoridad
        self.miembros = miembros
        self.reloj = reloj
        self.generar_id = generar_id or (lambda: str(uuid.uuid4()))
        self._todas = {}

    def _check_authority(self, emisor_id, rancho_id, permisos):
        concedibles = set(self.autoridad(emisor_id, rancho_id))
        if not concedibles:
            raise InvitationForbidden("No tienes permiso para invitar en este rancho.")
        fuera = sorted(set(permisos) - concedibles)
        if fuera:
            raise InvitationForbidden(
                "Hay permisos que no puedes conceder.",
                [{"field": "permissions", "code": "INVALID_VALUE", "message": ", ".join(fuera)}],
            )

    def create(self, emisor_id, rancho_id, telefono, perfil, permisos):
        """POST R/invitations/: Pendiente por 7 días, sin mensajes externos."""
        ahora = self.reloj()
        telefono = normalize_phone(telefono)
        permisos = frozenset(permisos)
        if not perfil:
            raise InvitationError("Elige un perfil.", [{"field": "profile", "code": "REQUIRED", "message": "Elige el perfil."}])
        self._check_authority(emisor_id, rancho_id, permisos)
        repetida = [
            i for i in self._todas.values()
            if i.rancho_id == rancho_id and i.telefono == telefono and i.estado_en(ahora) == PENDING
        ]
        if repetida:
            raise InvitationStateConflict("Ya hay una invitación pendiente para ese teléfono. Reenvíala si es necesario.")
        inv = Invitacion(
            id=self.generar_id(), rancho_id=rancho_id, emisor_id=emisor_id, telefono=telefono,
            perfil=perfil, permisos=permisos, creada=ahora, vence=ahora + VIGENCIA,
        )
        inv = replace(inv, historial=_registro(inv, "CREATE", emisor_id, ahora))
        self._todas[inv.id] = inv
        return inv

    def _get(self, invitacion_id):
        inv = self._todas.get(invitacion_id)
        if inv is None:
            raise InvitationError("La invitación no existe.", [{"field": None, "code": "INVALID_VALUE", "message": "No encontrada."}])
        return inv

    def resend(self, invitacion_id, actor_id):
        """Nueva vigencia de 7 días para una pendiente o caducada; conserva el historial."""
        ahora = self.reloj()
        inv = self._get(invitacion_id)
        if inv.estado_en(ahora) not in (PENDING, EXPIRED):
            raise InvitationStateConflict("Solo se reenvía una invitación pendiente o caducada.")
        self._check_authority(actor_id, inv.rancho_id, inv.permisos)
        nueva = replace(inv, estado=PENDING, vence=ahora + VIGENCIA, historial=_registro(inv, "RESEND", actor_id, ahora))
        self._todas[inv.id] = nueva
        return nueva

    def cancel(self, invitacion_id, actor_id, motivo):
        ahora = self.reloj()
        inv = self._get(invitacion_id)
        if actor_id != inv.emisor_id:
            raise InvitationForbidden("Solo quien envió la invitación puede cancelarla.")
        if inv.estado_en(ahora) != PENDING:
            raise InvitationStateConflict("Solo se cancela una invitación pendiente.")
        nueva = replace(inv, estado=CANCELLED, historial=_registro(inv, "CANCEL", actor_id, ahora, motivo or ""))
        self._todas[inv.id] = nueva
        return nueva

    def pending_for(self, telefono_verificado):
        """GET invitations/: las del teléfono verificado. No acepta nada."""
        if not telefono_verificado:
            return []
        ahora = self.reloj()
        telefono = normalize_phone(telefono_verificado)
        return [i for i in self._todas.values() if i.telefono == telefono and i.estado_en(ahora) == PENDING]

    def _for_recipient(self, invitacion_id, usuario):
        inv = self._get(invitacion_id)
        verificado = usuario.get("telefono_verificado")
        if not verificado or normalize_phone(verificado) != inv.telefono:
            raise InvitationForbidden("Esta invitación es para otro teléfono verificado.")
        return inv

    def accept(self, invitacion_id, usuario):
        """POST invitations/{id}/accept/: crea el vínculo tras revalidar todo."""
        ahora = self.reloj()
        inv = self._for_recipient(invitacion_id, usuario)
        estado = inv.estado_en(ahora)
        if estado != PENDING:
            raise InvitationStateConflict(f"La invitación ya no está pendiente ({estado}).")
        self._check_authority(inv.emisor_id, inv.rancho_id, inv.permisos)
        if usuario["id"] in set(self.miembros(inv.rancho_id)):
            raise InvitationStateConflict("Ya tienes acceso a este rancho.")
        aceptada = replace(inv, estado=ACCEPTED, historial=_registro(inv, "ACCEPT", usuario["id"], ahora))
        self._todas[inv.id] = aceptada
        vinculo = {
            "user_id": usuario["id"], "rancho_id": inv.rancho_id, "perfil": inv.perfil,
            "permisos": sorted(inv.permisos), "valid_from": ahora, "invitacion_id": inv.id,
        }
        return aceptada, vinculo

    def reject(self, invitacion_id, usuario, motivo=""):
        ahora = self.reloj()
        inv = self._for_recipient(invitacion_id, usuario)
        if inv.estado_en(ahora) != PENDING:
            raise InvitationStateConflict("Solo se rechaza una invitación pendiente.")
        nueva = replace(inv, estado=REJECTED, historial=_registro(inv, "REJECT", usuario["id"], ahora, motivo))
        self._todas[inv.id] = nueva
        return nueva
