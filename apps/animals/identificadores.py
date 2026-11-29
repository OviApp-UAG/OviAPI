"""Rectificación de folio y trámites de identificadores físicos (RF-05, SRS §5.1–5.2; API-017).

Reglas que se respetan:
- La identidad interna del animal nunca cambia. Un folio o identificador
  anterior no se borra ni se reutiliza: queda como retirado, con fecha, causa
  y vínculo al mismo animal.
- Rectificar un folio exige `animals.edit`, motivo y un folio normalizado que
  no se haya usado antes en el rancho, aunque el animal ya no esté activo.
- El arete no es de edición libre: el dueño pide alta, rectificación o
  reposición con motivo y evidencia (o el motivo de no tenerla).
- Resuelve quien corresponde según el tipo: un identificador oficial
  (SINIIGA), el chip institucional o el folio genealógico los revisa un técnico
  competente; el arete de manejo interno lo confirma el dueño autorizado.
- Unicidad: arete de manejo por rancho y tipo; SINIIGA completo, chip y folio
  genealógico entre todos los animales.
- Los valores se guardan como texto (se conservan los ceros iniciales).
  OviApp no genera números ni declara un identificador validado por el
  gobierno.
"""

from dataclasses import dataclass, field, replace

from django.core.exceptions import ValidationError

from .models import normalize_folio

MANEJO = "MANEJO"
SINIIGA = "SINIIGA"
CHIP = "CHIP"
FOLIO_GENEALOGICO = "FOLIO_GENEALOGICO"
TIPOS = (MANEJO, SINIIGA, CHIP, FOLIO_GENEALOGICO)

LARGO_MAXIMO = {MANEJO: 32, SINIIGA: 32, CHIP: 64, FOLIO_GENEALOGICO: 64}
# Tipos cuya unicidad se comprueba en todos los ranchos, no solo en el propio.
UNICOS_GLOBALES = frozenset({SINIIGA, CHIP, FOLIO_GENEALOGICO})
# Tipos que exigen emisor y evidencia (o motivo de no tenerla).
INSTITUCIONALES = frozenset({SINIIGA, FOLIO_GENEALOGICO})

ALTA = "ALTA"
RECTIFICACION = "RECTIFICACION"
REPOSICION = "REPOSICION"
ACCIONES = (ALTA, RECTIFICACION, REPOSICION)

ACTIVO = "ACTIVE"
RETIRADO = "RETIRED"

PENDIENTE = "PENDING"
APROBADA = "APPROVED"
RECHAZADA = "REJECTED"
CANCELADA = "CANCELLED"

APROBAR = "APPROVE"
RECHAZAR = "REJECT"

AVISO_NO_OFICIAL = (
    "OviApp registra el trámite; no expide identificación oficial ni permiso de movilización."
)


class IdentificationError(Exception):
    code = "VALIDATION_ERROR"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or []


class IdentificationForbidden(IdentificationError):
    code = "PERMISSION_DENIED"


class IdentificationConflict(IdentificationError):
    code = "IDENTIFIER_CONFLICT"


class IdentificationStateConflict(IdentificationError):
    code = "STATE_CONFLICT"


def _detalle(campo, codigo, mensaje):
    return [{"field": campo, "code": codigo, "message": mensaje}]


def _motivo(motivo):
    texto = (motivo or "").strip() if isinstance(motivo, str) else ""
    if len(texto) < 3:
        raise IdentificationError("Falta el motivo.", _detalle("motivo", "REQUIRED", "Escribe el motivo del cambio."))
    return texto


def normalizar_folio(valor):
    try:
        return normalize_folio(valor)
    except ValidationError as error:
        raise IdentificationError(
            "El folio es inválido.", _detalle("folio", "INVALID_FORMAT", " ".join(error.messages))
        ) from error


def normalizar_identificador(tipo, valor):
    """Texto recortado; nunca se convierte a número para no perder ceros."""
    if tipo not in TIPOS:
        raise IdentificationError("Tipo de identificador desconocido.", _detalle("tipo", "INVALID_CHOICE", "Elige un tipo válido."))
    if not isinstance(valor, str) or not valor.strip():
        raise IdentificationError("Falta el identificador.", _detalle("valor_nuevo", "REQUIRED", "Escribe el número tal como aparece."))
    texto = valor.strip()
    if len(texto) > LARGO_MAXIMO[tipo]:
        raise IdentificationError(
            "El identificador es demasiado largo.",
            _detalle("valor_nuevo", "MAX_LENGTH", f"Admite hasta {LARGO_MAXIMO[tipo]} caracteres."),
        )
    return texto


@dataclass(frozen=True)
class Folio:
    animal_id: str
    rancho_id: str
    valor: str
    estado: str = ACTIVO
    retirado_en: object = None
    causa: str = ""


@dataclass(frozen=True)
class Identificador:
    animal_id: str
    rancho_id: str
    tipo: str
    valor: str
    emisor: str = ""
    estado: str = ACTIVO
    retirado_en: object = None
    causa: str = ""
    validado_por_gobierno: bool = False


@dataclass(frozen=True)
class Solicitud:
    id: str
    animal_id: str
    rancho_id: str
    tipo: str
    accion: str
    valor_nuevo: str
    motivo: str
    solicitante_id: str
    emisor: str = ""
    evidence_ids: tuple = ()
    sin_evidencia_motivo: str = ""
    valor_anterior: str = ""
    estado: str = PENDIENTE
    version: int = 1
    resolutor_id: str = ""
    motivo_resolucion: str = ""
    historial: tuple = field(default_factory=tuple)


@dataclass(frozen=True)
class Actor:
    """Quien actúa, con lo que el servidor ya calculó de su perfil y vínculo."""

    id: str
    rancho_id: str
    permisos: frozenset = frozenset()
    es_dueno: bool = False
    es_tecnico_competente: bool = False


class IdentificationService:
    """Registro en memoria; las vistas usarán la misma lógica sobre los modelos."""

    def __init__(self, nuevo_id=None):
        self.folios = []
        self.identificadores = []
        self.solicitudes = {}
        self._contador = 0
        self._nuevo_id = nuevo_id or self._siguiente

    def _siguiente(self):
        self._contador += 1
        return f"solicitud-{self._contador}"

    # --- Folios ---------------------------------------------------------

    def registrar_folio(self, animal_id, rancho_id, valor):
        folio = normalizar_folio(valor)
        self._exigir_folio_libre(rancho_id, folio)
        registro = Folio(animal_id, rancho_id, folio)
        self.folios.append(registro)
        return registro

    def _exigir_folio_libre(self, rancho_id, folio):
        # Un folio usado una vez en el rancho no vuelve a asignarse, ni siquiera
        # si su animal salió, murió o el folio quedó retirado.
        if any(f.rancho_id == rancho_id and f.valor == folio for f in self.folios):
            raise IdentificationConflict(
                "Ese folio ya se usó en este rancho.",
                _detalle("folio", "ANIMAL_FOLIO_CONFLICT", "Elige otro folio; los folios no se reutilizan."),
            )

    def folio_actual(self, animal_id, rancho_id):
        for f in self.folios:
            if f.animal_id == animal_id and f.rancho_id == rancho_id and f.estado == ACTIVO:
                return f
        return None

    def rectificar_folio(self, actor, animal_id, nuevo_valor, motivo, fecha):
        if actor.rancho_id is None or "animals.edit" not in actor.permisos:
            raise IdentificationForbidden(
                "No tienes permiso para rectificar folios.",
                _detalle(None, "PERMISSION_DENIED", "Necesitas el permiso de edición de animales."),
            )
        motivo = _motivo(motivo)
        actual = self.folio_actual(animal_id, actor.rancho_id)
        if actual is None:
            raise IdentificationError("El animal no tiene folio en este rancho.", _detalle("animal_id", "NOT_FOUND", "No se encontró el animal."))
        nuevo = normalizar_folio(nuevo_valor)
        if nuevo == actual.valor:
            raise IdentificationError("El folio nuevo es igual al actual.", _detalle("folio", "UNCHANGED", "Escribe un folio distinto."))
        self._exigir_folio_libre(actor.rancho_id, nuevo)
        indice = self.folios.index(actual)
        self.folios[indice] = replace(actual, estado=RETIRADO, retirado_en=fecha, causa=motivo)
        registro = Folio(animal_id, actor.rancho_id, nuevo)
        self.folios.append(registro)
        return registro

    def historial_folios(self, animal_id):
        return [f for f in self.folios if f.animal_id == animal_id]

    # --- Identificadores físicos ---------------------------------------

    def activos(self, animal_id, tipo=None):
        return [
            i
            for i in self.identificadores
            if i.animal_id == animal_id and i.estado == ACTIVO and (tipo is None or i.tipo == tipo)
        ]

    def historial(self, animal_id):
        return [i for i in self.identificadores if i.animal_id == animal_id]

    def _exigir_unico(self, animal_id, rancho_id, tipo, valor):
        for i in self.identificadores:
            if i.tipo != tipo or i.valor != valor:
                continue
            mismo_ambito = tipo in UNICOS_GLOBALES or i.rancho_id == rancho_id
            if mismo_ambito and (i.animal_id != animal_id or i.estado == ACTIVO):
                # El número ocupado se explica sin revelar la otra ficha.
                raise IdentificationConflict(
                    "Ese identificador ya está registrado.",
                    _detalle("valor_nuevo", "IDENTIFIER_CONFLICT", "Revisa el número; no se asigna a dos animales."),
                )

    def solicitar(
        self,
        actor,
        animal_id,
        tipo,
        accion,
        valor_nuevo,
        motivo,
        emisor="",
        evidence_ids=(),
        sin_evidencia_motivo="",
    ):
        if not actor.es_dueno:
            raise IdentificationForbidden(
                "Solo el dueño pide cambios de identificación.",
                _detalle(None, "PERMISSION_DENIED", "Pide al dueño que haga la solicitud."),
            )
        if accion not in ACCIONES:
            raise IdentificationError("Acción desconocida.", _detalle("accion", "INVALID_CHOICE", "Elige alta, rectificación o reposición."))
        valor = normalizar_identificador(tipo, valor_nuevo)
        motivo = _motivo(motivo)
        emisor = (emisor or "").strip()
        evidencias = tuple(evidence_ids or ())
        sin_evidencia = (sin_evidencia_motivo or "").strip()
        if tipo in INSTITUCIONALES:
            if not emisor:
                raise IdentificationError("Falta el emisor.", _detalle("emisor", "REQUIRED", "Indica quién emitió el identificador."))
            if not evidencias and not sin_evidencia:
                raise IdentificationError(
                    "Falta la evidencia.",
                    _detalle("evidence_ids", "REQUIRED", "Adjunta evidencia o explica por qué no la tienes."),
                )
        anteriores = self.activos(animal_id, tipo)
        if accion == ALTA and anteriores:
            raise IdentificationStateConflict(
                "El animal ya tiene ese identificador.",
                _detalle("accion", "STATE_CONFLICT", "Usa rectificación o reposición."),
            )
        if accion in (RECTIFICACION, REPOSICION) and not anteriores:
            raise IdentificationStateConflict(
                "No hay identificador que cambiar.",
                _detalle("accion", "STATE_CONFLICT", "Usa alta para el primer identificador."),
            )
        if accion == RECTIFICACION and anteriores[0].valor == valor:
            raise IdentificationError("El valor nuevo es igual al actual.", _detalle("valor_nuevo", "UNCHANGED", "Escribe el valor correcto."))
        if any(
            s.animal_id == animal_id and s.tipo == tipo and s.estado == PENDIENTE
            for s in self.solicitudes.values()
        ):
            raise IdentificationStateConflict(
                "Ya hay un trámite pendiente para ese identificador.",
                _detalle("tipo", "STATE_CONFLICT", "Espera a que se resuelva o cancélalo."),
            )
        self._exigir_unico(animal_id, actor.rancho_id, tipo, valor)
        solicitud = Solicitud(
            id=self._nuevo_id(),
            animal_id=animal_id,
            rancho_id=actor.rancho_id,
            tipo=tipo,
            accion=accion,
            valor_nuevo=valor,
            motivo=motivo,
            solicitante_id=actor.id,
            emisor=emisor,
            evidence_ids=evidencias,
            sin_evidencia_motivo=sin_evidencia,
            valor_anterior=anteriores[0].valor if anteriores else "",
            historial=(("CREATED", actor.id),),
        )
        self.solicitudes[solicitud.id] = solicitud
        return solicitud

    @staticmethod
    def puede_resolver(actor, solicitud):
        if actor.rancho_id != solicitud.rancho_id:
            return False
        if solicitud.tipo == MANEJO:
            return actor.es_dueno
        return actor.es_tecnico_competente

    def cancelar(self, actor, solicitud_id, version):
        solicitud = self._pendiente(solicitud_id, version)
        if actor.id != solicitud.solicitante_id:
            raise IdentificationForbidden("Solo quien pidió el trámite lo cancela.", _detalle(None, "PERMISSION_DENIED", "No puedes cancelar este trámite."))
        return self._guardar(
            replace(solicitud, estado=CANCELADA, version=solicitud.version + 1, historial=solicitud.historial + (("CANCELLED", actor.id),))
        )

    def resolver(self, actor, solicitud_id, version, decision, motivo, fecha):
        solicitud = self._pendiente(solicitud_id, version)
        if not self.puede_resolver(actor, solicitud):
            raise IdentificationForbidden(
                "No puedes resolver este trámite.",
                _detalle(None, "PERMISSION_DENIED", "Lo resuelve el técnico competente o el dueño, según el identificador."),
            )
        motivo = _motivo(motivo)
        if decision == RECHAZAR:
            return self._guardar(
                replace(
                    solicitud,
                    estado=RECHAZADA,
                    version=solicitud.version + 1,
                    resolutor_id=actor.id,
                    motivo_resolucion=motivo,
                    historial=solicitud.historial + (("REJECTED", actor.id),),
                )
            )
        if decision != APROBAR:
            raise IdentificationError("Decisión desconocida.", _detalle("decision", "INVALID_CHOICE", "Elige aprobar o rechazar."))
        # Se vuelve a comprobar al aplicar: pudo ocuparse mientras estaba pendiente.
        self._exigir_unico(solicitud.animal_id, solicitud.rancho_id, solicitud.tipo, solicitud.valor_nuevo)
        for anterior in self.activos(solicitud.animal_id, solicitud.tipo):
            indice = self.identificadores.index(anterior)
            self.identificadores[indice] = replace(anterior, estado=RETIRADO, retirado_en=fecha, causa=solicitud.motivo)
        self.identificadores.append(
            Identificador(
                animal_id=solicitud.animal_id,
                rancho_id=solicitud.rancho_id,
                tipo=solicitud.tipo,
                valor=solicitud.valor_nuevo,
                emisor=solicitud.emisor,
            )
        )
        return self._guardar(
            replace(
                solicitud,
                estado=APROBADA,
                version=solicitud.version + 1,
                resolutor_id=actor.id,
                motivo_resolucion=motivo,
                historial=solicitud.historial + (("APPROVED", actor.id),),
            )
        )

    def _pendiente(self, solicitud_id, version):
        solicitud = self.solicitudes.get(solicitud_id)
        if solicitud is None:
            raise IdentificationError("No se encontró el trámite.", _detalle("id", "NOT_FOUND", "Revisa el trámite."))
        if solicitud.version != version:
            raise IdentificationStateConflict(
                "El trámite cambió.", _detalle("version", "VERSION_CONFLICT", "Vuelve a cargar el trámite.")
            )
        if solicitud.estado != PENDIENTE:
            raise IdentificationStateConflict(
                "El trámite ya no está pendiente.", _detalle("estado", "STATE_CONFLICT", "Solo un trámite pendiente se resuelve o cancela.")
            )
        return solicitud

    def _guardar(self, solicitud):
        self.solicitudes[solicitud.id] = solicitud
        return solicitud
