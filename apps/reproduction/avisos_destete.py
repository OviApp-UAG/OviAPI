"""Avisos productivos de destete (RF-11/16, SRS §6.4; API-039).

Reglas que se respetan:
- Referencia inicial de 75 días desde el nacimiento; cada cría usa la
  referencia con la que quedó (versión del rancho), no la que se cambie después.
- Aviso dentro de la app 7 días antes, en la fecha prevista y después como
  pendiente. Un aviso nunca cambia el estado: la cría sigue Lactante hasta que
  se registre su destete real.
- Solo hay aviso para crías conocidas, vivas, sin destete y con fecha de
  nacimiento exacta; una edad estimada no produce fecha prevista.
- Reciben el dueño y los miembros con `weaning.capture` y vínculo vigente.
- Silenciar es por persona y no confirma un destete.
"""

from dataclasses import dataclass, field
from datetime import date, timedelta

DIAS_REFERENCIA_INICIAL = 75
ANTICIPACION = timedelta(days=7)

PROXIMO = "PROXIMO"
EN_FECHA = "EN_FECHA"
PENDIENTE = "PENDIENTE"

LACTANTE = "LACTANTE"


class WeaningAlertError(Exception):
    code = "VALIDATION_ERROR"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or []


@dataclass(frozen=True)
class Cria:
    animal_id: str
    rancho_id: str
    nacimiento: date = None  # None si solo hay edad estimada
    dias_referencia: int = DIAS_REFERENCIA_INICIAL
    viva: bool = True
    destetada: bool = False

    @property
    def etapa(self):
        return LACTANTE if self.viva and not self.destetada else None


@dataclass(frozen=True)
class Miembro:
    id: str
    rancho_id: str
    permisos: frozenset = frozenset()
    es_dueno: bool = False
    vigente: bool = True


@dataclass
class Aviso:
    id: str
    animal_id: str
    rancho_id: str
    fecha_prevista: date
    momento: str
    destinatarios: tuple
    silenciado_por: set = field(default_factory=set)

    def visible_para(self, miembro_id):
        return miembro_id in self.destinatarios and miembro_id not in self.silenciado_por


def fecha_prevista(cria):
    if cria.nacimiento is None:
        return None
    if not isinstance(cria.dias_referencia, int) or cria.dias_referencia < 1:
        raise WeaningAlertError(
            "Referencia inválida.",
            [{"field": "dias_referencia", "code": "MIN_VALUE", "message": "El destete exige al menos 1 día."}],
        )
    return cria.nacimiento + timedelta(days=cria.dias_referencia)


def momento(cria, hoy):
    prevista = fecha_prevista(cria)
    if prevista is None or cria.etapa != LACTANTE:
        return None
    if hoy < prevista - ANTICIPACION:
        return None
    if hoy < prevista:
        return PROXIMO
    if hoy == prevista:
        return EN_FECHA
    return PENDIENTE


def destinatarios(rancho_id, miembros):
    return tuple(
        sorted(
            m.id
            for m in miembros
            if m.rancho_id == rancho_id and m.vigente and (m.es_dueno or "weaning.capture" in m.permisos)
        )
    )


class WeaningAlerts:
    def __init__(self):
        self.avisos = {}

    def actualizar(self, crias, miembros, hoy):
        """Recalcula los avisos del día; conserva quién ya los silenció."""
        vigentes = {}
        for cria in crias:
            cuando = momento(cria, hoy)
            if cuando is None:
                continue
            clave = f"destete-{cria.animal_id}"
            anterior = self.avisos.get(clave)
            vigentes[clave] = Aviso(
                clave,
                cria.animal_id,
                cria.rancho_id,
                fecha_prevista(cria),
                cuando,
                destinatarios(cria.rancho_id, miembros),
                set(anterior.silenciado_por) if anterior else set(),
            )
        self.avisos = vigentes
        return list(vigentes.values())

    def para(self, miembro_id):
        return [a for a in self.avisos.values() if a.visible_para(miembro_id)]

    def silenciar(self, miembro_id, aviso_id):
        aviso = self.avisos.get(aviso_id)
        if aviso is None or miembro_id not in aviso.destinatarios:
            raise WeaningAlertError("No se encontró el aviso.", [{"field": "id", "code": "NOT_FOUND", "message": "Revisa el aviso."}])
        aviso.silenciado_por.add(miembro_id)
        return aviso
