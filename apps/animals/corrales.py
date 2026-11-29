"""Corral actual del animal (RF-08, SRS §5.3; API-039).

Reglas que se respetan:
- La ubicación es una dimensión aparte: «Corral actual» o «Sin corral
  asignado». No se mezcla con etapa, sanidad, reproducción ni inventario.
- Se guarda solo el corral actual. Los eventos (sanidad, pesos, destete)
  copian el corral que tenía el animal en ese momento como contexto, pero no
  se inventa un historial físico completo de cambios de corral.
- El dueño crea, renombra y desactiva corrales. Desactivar un corral con
  animales exige una reubicación explícita (a otro corral o a «Sin corral»).
- Asignar exige permiso de ubicación (`animals.edit`), un corral activo del
  mismo rancho y una fecha que no esté en el futuro.
"""

from dataclasses import dataclass, replace
from datetime import date

SIN_CORRAL = "SIN_CORRAL"
_NO_INDICADO = object()


class CorralError(Exception):
    code = "VALIDATION_ERROR"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or []


class CorralForbidden(CorralError):
    code = "PERMISSION_DENIED"


class CorralStateConflict(CorralError):
    code = "STATE_CONFLICT"


def _detalle(campo, codigo, mensaje):
    return [{"field": campo, "code": codigo, "message": mensaje}]


@dataclass(frozen=True)
class Actor:
    id: str
    rancho_id: str
    permisos: frozenset = frozenset()
    es_dueno: bool = False


@dataclass(frozen=True)
class Corral:
    id: str
    rancho_id: str
    nombre: str
    activo: bool = True
    version: int = 1


@dataclass(frozen=True)
class Ubicacion:
    animal_id: str
    corral_id: str = None
    nombre: str = None
    desde: date = None
    responsable_id: str = None

    @property
    def etiqueta(self):
        return self.nombre if self.corral_id else "Sin corral asignado"


def _nombre(valor):
    texto = valor.strip() if isinstance(valor, str) else ""
    if not 2 <= len(texto) <= 120:
        raise CorralError("Nombre inválido.", _detalle("nombre", "LENGTH", "Usa de 2 a 120 caracteres."))
    return texto


class CorralService:
    def __init__(self):
        self.corrales = {}
        self._actual = {}  # animal_id -> Ubicacion; solo el presente
        self._animal_rancho = {}
        self._contador = 0

    def registrar_animal(self, animal_id, rancho_id):
        self._animal_rancho[animal_id] = rancho_id

    def _exigir_dueno(self, actor, rancho_id):
        if not actor.es_dueno or actor.rancho_id != rancho_id:
            raise CorralForbidden("Solo el dueño administra corrales.", _detalle(None, "PERMISSION_DENIED", "Pide al dueño este cambio."))

    def crear(self, actor, nombre):
        self._exigir_dueno(actor, actor.rancho_id)
        self._contador += 1
        corral = Corral(f"corral-{self._contador}", actor.rancho_id, _nombre(nombre))
        self.corrales[corral.id] = corral
        return corral

    def lista(self, rancho_id, solo_activos=False):
        return [c for c in self.corrales.values() if c.rancho_id == rancho_id and (c.activo or not solo_activos)]

    def _corral_vigente(self, corral_id, version):
        corral = self.corrales.get(corral_id)
        if corral is None:
            raise CorralError("No se encontró el corral.", _detalle("corral_id", "NOT_FOUND", "Revisa el corral."))
        if corral.version != version:
            raise CorralStateConflict("El corral cambió.", _detalle("version", "VERSION_CONFLICT", "Vuelve a cargarlo."))
        return corral

    def renombrar(self, actor, corral_id, version, nombre):
        corral = self._corral_vigente(corral_id, version)
        self._exigir_dueno(actor, corral.rancho_id)
        nuevo = replace(corral, nombre=_nombre(nombre), version=corral.version + 1)
        self.corrales[corral_id] = nuevo
        # La ubicación actual muestra el nombre nuevo; los eventos ya
        # guardados conservan el nombre que tenían.
        for animal_id, ubicacion in list(self._actual.items()):
            if ubicacion.corral_id == corral_id:
                self._actual[animal_id] = replace(ubicacion, nombre=nuevo.nombre)
        return nuevo

    def animales_en(self, corral_id):
        return sorted(a for a, u in self._actual.items() if u.corral_id == corral_id)

    def desactivar(self, actor, corral_id, version, fecha, reubicar_a=_NO_INDICADO):
        corral = self._corral_vigente(corral_id, version)
        self._exigir_dueno(actor, corral.rancho_id)
        if not corral.activo:
            raise CorralStateConflict("Ya está desactivado.", _detalle("activo", "STATE_CONFLICT", "El corral ya está desactivado."))
        animales = self.animales_en(corral_id)
        if animales and reubicar_a is _NO_INDICADO:
            raise CorralStateConflict(
                "El corral tiene animales.",
                _detalle("reubicar_a", "RELOCATION_REQUIRED", "Elige a dónde pasan los animales o «Sin corral»."),
            )
        destino = None if reubicar_a in (None, SIN_CORRAL, _NO_INDICADO) else reubicar_a
        if destino == corral_id:
            raise CorralError("Destino inválido.", _detalle("reubicar_a", "INVALID", "Elige un corral distinto."))
        if destino is not None:
            # Se revisa antes de mover a nadie, para no dejar la mitad reubicada.
            otro = self.corrales.get(destino)
            if otro is None or otro.rancho_id != corral.rancho_id or not otro.activo:
                raise CorralError("Destino inválido.", _detalle("reubicar_a", "INVALID", "Elige un corral activo de este rancho."))
        for animal_id in animales:
            self.asignar(actor, animal_id, destino, fecha, actor.id, hoy=fecha, permiso_verificado=True)
        nuevo = replace(corral, activo=False, version=corral.version + 1)
        self.corrales[corral_id] = nuevo
        return nuevo

    def asignar(self, actor, animal_id, corral_id, fecha, responsable_id, hoy, permiso_verificado=False):
        rancho_id = self._animal_rancho.get(animal_id)
        if rancho_id is None or actor.rancho_id != rancho_id:
            raise CorralForbidden("El animal no está en tu rancho.", _detalle("animal_id", "NOT_FOUND", "No se encontró el animal."))
        if not permiso_verificado and "animals.edit" not in actor.permisos:
            raise CorralForbidden("No puedes cambiar la ubicación.", _detalle(None, "PERMISSION_DENIED", "Necesitas permiso de ubicación."))
        if not isinstance(fecha, date):
            raise CorralError("Falta la fecha.", _detalle("fecha_efectiva", "REQUIRED", "Indica la fecha."))
        if fecha > hoy:
            raise CorralError("Fecha en el futuro.", _detalle("fecha_efectiva", "FUTURE_DATE", "La fecha no puede ser posterior a hoy."))
        if not isinstance(responsable_id, str) or not responsable_id.strip():
            raise CorralError("Falta el responsable.", _detalle("responsable_id", "REQUIRED", "Indica quién es responsable."))
        if corral_id is None:
            ubicacion = Ubicacion(animal_id, desde=fecha, responsable_id=responsable_id)
        else:
            corral = self.corrales.get(corral_id)
            # Un corral de otro rancho se trata igual que uno inexistente.
            if corral is None or corral.rancho_id != rancho_id:
                raise CorralError("No se encontró el corral.", _detalle("corral_id", "NOT_FOUND", "Revisa el corral."))
            if not corral.activo:
                raise CorralStateConflict("El corral está desactivado.", _detalle("corral_id", "STATE_CONFLICT", "Elige un corral activo."))
            ubicacion = Ubicacion(animal_id, corral.id, corral.nombre, fecha, responsable_id)
        self._actual[animal_id] = ubicacion
        return ubicacion

    def actual(self, animal_id):
        return self._actual.get(animal_id) or Ubicacion(animal_id)

    def contexto_para_evento(self, animal_id):
        """Copia del corral actual para guardarla dentro de un evento."""
        ubicacion = self.actual(animal_id)
        return {"corral_id": ubicacion.corral_id, "corral_nombre": ubicacion.nombre}
