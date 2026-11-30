"""Reserva temporal de la madre durante la captura de un parto (SRS §3.3, API-023).

Reglas:
- En línea la reserva dura 30 segundos y el cliente la renueva cada 10.
- Salir envía liberación inmediata; si falla, la reserva caduca sola.
- Tras un cierre forzoso caduca 30 segundos después del último latido
  recibido: el servidor no puede observar el cierre, solo la falta de latidos.
- Un latido no reactiva una reserva vencida; continuar un borrador pide otra.
- Liberar nunca borra un parto.
- Offline la reserva es local del dispositivo y no pasa por aquí; al
  sincronizar se aplica la detección de duplicados (SRS §3.5).

El servicio recibe el reloj y el almacén para poder probarse sin base de datos.
La implementación con PostgreSQL debe bloquear la fila de la madre
(`select_for_update`) al reservar para que dos teléfonos no ganen a la vez.
"""

import threading
import uuid
from dataclasses import dataclass, replace
from datetime import datetime, timedelta

DURACION = timedelta(seconds=30)
LATIDO_SEGUNDOS = 10

ACTIVA = "ACTIVE"
LIBERADA = "RELEASED"
CONSUMIDA = "CONSUMED"
VENCIDA = "EXPIRED"


class ReservationError(Exception):
    code = "INVALID_REQUEST"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or []


class ReservationConflict(ReservationError):
    code = "STATE_CONFLICT"


class ReservationNotFound(ReservationError):
    code = "NOT_FOUND"


class ReservationForbidden(ReservationError):
    code = "PERMISSION_DENIED"


@dataclass(frozen=True)
class Poseedor:
    """Cuenta y dispositivo dueños de la reserva."""

    cuenta_id: str
    dispositivo_id: str


@dataclass(frozen=True)
class Reserva:
    id: str
    madre_id: str
    poseedor: Poseedor
    creada: datetime
    ultimo_latido: datetime
    estado: str = ACTIVA

    @property
    def expires_at(self):
        return self.ultimo_latido + DURACION

    def estado_en(self, ahora):
        if self.estado == ACTIVA and ahora >= self.expires_at:
            return VENCIDA
        return self.estado

    def vigente(self, ahora):
        return self.estado_en(ahora) == ACTIVA

    def como_respuesta(self, ahora):
        return {
            "id": self.id,
            "madre_id": self.madre_id,
            "status": self.estado_en(ahora),
            "expires_at": self.expires_at,
            "heartbeat_seconds": LATIDO_SEGUNDOS,
        }


class InMemoryReservationStore:
    """Almacén de pruebas. Un lock simula el bloqueo de fila de la base de datos."""

    def __init__(self):
        self._por_id = {}
        self.lock = threading.Lock()

    def get(self, reserva_id):
        return self._por_id.get(reserva_id)

    def save(self, reserva):
        self._por_id[reserva.id] = reserva

    def for_mother(self, madre_id):
        return [r for r in self._por_id.values() if r.madre_id == madre_id]


class BirthReservationService:
    def __init__(self, store, reloj, generar_id=None):
        self.store = store
        self.reloj = reloj
        self.generar_id = generar_id or (lambda: str(uuid.uuid4()))

    def reserve(self, madre_id, poseedor):
        """POST A/birth-reservations/: 201 o 409 STATE_CONFLICT si otra reserva sigue vigente."""
        madre_id = str(madre_id)
        with self.store.lock:
            ahora = self.reloj()
            vigentes = [r for r in self.store.for_mother(madre_id) if r.vigente(ahora)]
            for reserva in vigentes:
                if reserva.poseedor == poseedor:
                    # Repetir la solicitud no crea otra reserva; renueva la existente.
                    renovada = replace(reserva, ultimo_latido=ahora)
                    self.store.save(renovada)
                    return renovada.como_respuesta(ahora)
            if vigentes:
                otra = vigentes[0]
                raise ReservationConflict(
                    "Otra persona está capturando un parto de esta madre.",
                    [{"field": "madre_id", "code": "INVALID_VALUE",
                      "message": f"Intenta de nuevo después de {otra.expires_at.isoformat()}."}],
                )
            reserva = Reserva(
                id=self.generar_id(),
                madre_id=str(madre_id),
                poseedor=poseedor,
                creada=ahora,
                ultimo_latido=ahora,
            )
            self.store.save(reserva)
            return reserva.como_respuesta(ahora)

    def _own(self, reserva_id, poseedor):
        reserva = self.store.get(reserva_id)
        if reserva is None:
            raise ReservationNotFound("La reserva no existe.")
        if reserva.poseedor != poseedor:
            raise ReservationForbidden("La reserva pertenece a otra cuenta o dispositivo.")
        return reserva

    def heartbeat(self, reserva_id, poseedor):
        """POST .../heartbeat/: renueva 30 s desde este latido; no reactiva una vencida."""
        with self.store.lock:
            ahora = self.reloj()
            reserva = self._own(reserva_id, poseedor)
            if not reserva.vigente(ahora):
                raise ReservationConflict(
                    "La reserva ya no está vigente. Vuelve a reservar la madre para continuar.",
                    [{"field": "reservation_id", "code": "INVALID_VALUE", "message": reserva.estado_en(ahora)}],
                )
            renovada = replace(reserva, ultimo_latido=ahora)
            self.store.save(renovada)
            return renovada.como_respuesta(ahora)

    def release(self, reserva_id, poseedor):
        """DELETE .../: libera solo esa reserva. Repetir la liberación no falla."""
        with self.store.lock:
            ahora = self.reloj()
            reserva = self._own(reserva_id, poseedor)
            if reserva.estado == ACTIVA:
                self.store.save(replace(reserva, estado=LIBERADA))
            return None

    def check_for_birth(self, reserva_id, madre_id, poseedor):
        """Al confirmar un parto en línea con `reservation_id`: comprueba y consume la reserva.

        Sin `reservation_id` (captura offline) no se exige reserva central;
        la entrega pasa por la detección de duplicados.
        """
        if reserva_id is None:
            return None
        with self.store.lock:
            ahora = self.reloj()
            reserva = self._own(reserva_id, poseedor)
            if reserva.madre_id != str(madre_id):
                raise ReservationConflict(
                    "La reserva corresponde a otra madre.",
                    [{"field": "reservation_id", "code": "INVALID_VALUE", "message": "Usa la reserva de esta madre."}],
                )
            if not reserva.vigente(ahora):
                raise ReservationConflict(
                    "La reserva venció. Vuelve a reservar la madre antes de guardar.",
                    [{"field": "reservation_id", "code": "INVALID_VALUE", "message": reserva.estado_en(ahora)}],
                )
            self.store.save(replace(reserva, estado=CONSUMIDA))
            return reserva.id

    def resume_draft(self, madre_id, poseedor):
        """Continuar un borrador: pide una reserva nueva o manda a revisión de coincidencia.

        Nunca conserva una reserva vencida.
        """
        try:
            return {"resultado": "RESERVED", "reserva": self.reserve(madre_id, poseedor)}
        except ReservationConflict:
            return {"resultado": "MATCH_REVIEW", "reserva": None}
