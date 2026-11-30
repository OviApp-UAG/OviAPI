"""Vigencia y avisos de retiro sanitario (RF-08, SRS §6.1).

El periodo de retiro lo registra el veterinario: días de espera para carne y
para leche, contados desde la última aplicación. Este módulo calcula el fin
más restrictivo por destino y los avisos que debe reconocer un movimiento.

Reglas que se respetan:
- Un retiro desconocido (None) es "Retiro no verificado", nunca cero.
- Cero días solo vale cuando se registró explícitamente.
- Varios tratamientos a la vez: se muestra el fin más restrictivo de cada destino.
- El aviso no impide registrar un hecho real (venta, sacrificio); se reconoce
  con responsable y motivo, sin declarar autorización sanitaria.
- Nunca se calcula "apto para consumo".
"""

from dataclasses import dataclass
from datetime import date, timedelta
import json
from uuid import NAMESPACE_URL, uuid5

CARNE = "CARNE"
LECHE = "LECHE"
DESTINOS = (CARNE, LECHE)
CAMPO_DIAS = {CARNE: "retiro_carne_dias", LECHE: "retiro_leche_dias"}

# Estados por destino.
EN_RETIRO = "ACTIVE"
NO_VERIFICADO = "NOT_VERIFIED"
CONCLUIDO = "ENDED"
SIN_REGISTRO = "NO_RECORD"

# Movimientos que generan aviso. Todos sacan al animal del control del rancho
# y su destino alimentario puede ser carne o leche.
MOVIMIENTOS_CON_AVISO = {"VENTA", "SACRIFICIO", "DONACION", "TRANSFERENCIA"}


class WithdrawalValidationError(Exception):
    code = "VALIDATION_ERROR"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or []


@dataclass(frozen=True)
class Aplicacion:
    id: str
    animal_id: str
    producto_id: str
    producto_version: int
    fecha: date
    retiro_carne_dias: int | None = None
    retiro_leche_dias: int | None = None
    anulada: bool = False

    def dias(self, destino):
        return getattr(self, CAMPO_DIAS[destino])


def _validate_days(value, field_name):
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        raise WithdrawalValidationError(
            "El periodo de retiro tiene un valor inválido.",
            [{"field": field_name, "code": "OUT_OF_RANGE", "message": "Usa un entero de días mayor o igual a 0, o déjalo desconocido."}],
        )
    return value


def build_application(datos):
    """Valida y crea una aplicación a partir del contrato de Sanidad."""
    if not isinstance(datos.get("fecha"), date):
        raise WithdrawalValidationError(
            "La aplicación necesita su fecha.",
            [{"field": "fecha", "code": "REQUIRED", "message": "Indica la fecha de aplicación."}],
        )
    return Aplicacion(
        id=str(datos["id"]),
        animal_id=str(datos["animal_id"]),
        producto_id=str(datos["producto_id"]),
        producto_version=int(datos["producto_version"]),
        fecha=datos["fecha"],
        retiro_carne_dias=_validate_days(datos.get("retiro_carne_dias"), "retiro_carne_dias"),
        retiro_leche_dias=_validate_days(datos.get("retiro_leche_dias"), "retiro_leche_dias"),
        anulada=bool(datos.get("anulada", False)),
    )


def end_date(aplicacion, destino):
    """Último día con aviso de retiro: fecha de aplicación + días de espera.

    El aviso se mantiene hasta ese día inclusive, por ser la lectura más
    restrictiva. Devuelve None cuando el retiro es desconocido.
    """
    dias = aplicacion.dias(destino)
    if dias is None:
        return None
    return aplicacion.fecha + timedelta(days=dias)


def _active_applications(aplicaciones):
    """Conserva los tratamientos: una versión nueva no acorta un retiro previo.

    Una fila repetida por una unión no representa otra aplicación. Una corrección
    debe proporcionar la versión vigente de cada aplicación desde su repositorio.
    """
    ultimas = {}
    for aplicacion in aplicaciones:
        if aplicacion.anulada:
            continue
        clave = aplicacion.id
        actual = ultimas.get(clave)
        if actual is not None and actual != aplicacion:
            raise WithdrawalValidationError("La aplicación tiene datos contradictorios.")
        ultimas[clave] = aplicacion
    return list(ultimas.values())


def withdrawal_status(aplicaciones, fecha_consulta):
    """Estado del retiro de un animal por destino en `fecha_consulta`."""
    vigentes = _active_applications([a for a in aplicaciones if a.fecha <= fecha_consulta])
    resultado = {}

    for destino in DESTINOS:
        if not vigentes:
            resultado[destino] = {"estado": SIN_REGISTRO, "fin": None, "aplicaciones": []}
            continue

        desconocidas = [a for a in vigentes if a.dias(destino) is None]
        conocidas = [a for a in vigentes if a.dias(destino) is not None]
        mas_restrictiva = max(conocidas, key=lambda a: end_date(a, destino), default=None)
        fin = end_date(mas_restrictiva, destino) if mas_restrictiva else None

        if desconocidas:
            # Un desconocido puede ser más largo que cualquier conocido: no se afirma fin.
            estado = NO_VERIFICADO
        elif fin is not None and fecha_consulta <= fin:
            estado = EN_RETIRO
        else:
            estado = CONCLUIDO

        resultado[destino] = {
            "estado": estado,
            "fin": fin,
            "aplicacion_mas_restrictiva": mas_restrictiva.id if mas_restrictiva else None,
            "ultima_aplicacion": max(a.fecha for a in vigentes),
            "aplicaciones": sorted(a.id for a in vigentes),
            "sin_dato": sorted(a.id for a in desconocidas),
        }

    resultado["apto_para_consumo"] = None  # Nunca se calcula; lo verifica el responsable competente.
    return resultado


def movement_alerts(animal_id, aplicaciones, tipo_movimiento, fecha_movimiento):
    """Avisos derivados que debe reconocer quien registra un movimiento.

    Su UUID v5 es una identidad interna reproducible del contenido. El adaptador
    HTTP pendiente debe asociarla a una alerta persistente con UUID v4 y versión,
    como exige DOC-002; este cálculo no expone por sí mismo un recurso REST.
    """
    if tipo_movimiento not in MOVIMIENTOS_CON_AVISO:
        return []
    propias = [a for a in aplicaciones if a.animal_id == str(animal_id)]
    estado = withdrawal_status(propias, fecha_movimiento)
    avisos = []
    for destino in DESTINOS:
        info = estado[destino]
        if info["estado"] not in (EN_RETIRO, NO_VERIFICADO):
            continue
        # El aviso derivado cambia de identidad cuando cambia el tratamiento que
        # se reconoce, incluso si el número de aplicaciones sigue siendo el mismo.
        contenido = sorted(
            (a.id, a.producto_id, a.producto_version, a.fecha.isoformat(), a.dias(destino))
            for a in propias if not a.anulada and a.fecha <= fecha_movimiento
        )
        identidad = json.dumps([str(animal_id), destino, info["estado"], contenido], ensure_ascii=False)
        avisos.append({
            "alerta_id": str(uuid5(NAMESPACE_URL, "oviapp:withdrawal:" + identidad)),
            "version": 1,
            "destino": destino,
            "estado": info["estado"],
            "fin": info["fin"],
            "mensaje": (
                f"Retiro de {destino.lower()} vigente hasta {info['fin'].isoformat()}."
                if info["estado"] == EN_RETIRO
                else f"Retiro de {destino.lower()} no verificado: falta el periodo registrado por el veterinario."
            ),
        })
    return avisos


def acknowledge_alerts(avisos, alertas_reconocidas, responsable_id, motivo, documentos=None):
    """Comprueba que se reconocieron todos los avisos requeridos.

    El reconocimiento no bloquea el hecho real ni lo autoriza sanitariamente:
    solo deja constancia de responsable, motivo y documentación aportada.
    """
    detalles = []
    requeridos = {(a["alerta_id"], a["version"]) for a in avisos}
    recibidos = [(str(r.get("alerta_id")), r.get("version")) for r in alertas_reconocidas or []]

    if len(set(recibidos)) != len(recibidos):
        detalles.append({"field": "alertas_reconocidas", "code": "ALREADY_EXISTS", "message": "Hay avisos repetidos."})
    faltantes = requeridos - set(recibidos)
    if faltantes:
        detalles.append({"field": "alertas_reconocidas", "code": "REQUIRED", "message": "Reconoce todos los avisos de retiro vigentes."})
    sobrantes = set(recibidos) - requeridos
    if sobrantes:
        detalles.append({"field": "alertas_reconocidas", "code": "INVALID_VALUE", "message": "Un aviso no existe o cambió de versión."})
    if avisos and not responsable_id:
        detalles.append({"field": "responsable_id", "code": "REQUIRED", "message": "Indica el responsable."})
    if avisos and not (motivo or "").strip():
        detalles.append({"field": "motivo", "code": "REQUIRED", "message": "Indica el motivo del movimiento."})

    if detalles:
        raise WithdrawalValidationError("Revisa los avisos de retiro antes de continuar.", detalles)

    return {
        "avisos": [a["alerta_id"] for a in avisos],
        "responsable_id": responsable_id if avisos else None,
        "motivo": (motivo or "").strip() if avisos else "",
        "documentos": list(documentos or []),
        "autorizacion_sanitaria": False,
    }
