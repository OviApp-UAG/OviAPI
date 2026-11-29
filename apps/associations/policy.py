"""Autorización local de API-013 (afiliación, compartición y baja institucional).

API-009 (perfiles y permisos versionados) aún no está integrada. Este módulo es deliberadamente
pequeño y sustituible: una función de decisión por acción, denegación por omisión y decisión
sobre la base en vivo (vínculo ``ACTIVE`` dentro de ``valid_from``/``valid_until`` y cuenta
activa). Nunca usa ``is_staff`` ni ``is_superuser`` como autorización de negocio. Al integrar
API-009 se reemplazan estas funciones por su política conservando las firmas.

- **Dueño** = ``Vinculo`` de ámbito RANCH con perfil ``OWNER`` vigente. ``Ranch.official_owner``
  sin vínculo vigente no basta: la custodia administrativa no sustituye al vínculo (MODELO_DE_DATOS
  «Dueño oficial»). Cualquier dueño vigente puede pedir alta o baja (REGLAS 2.4).
- **Administrador** = ``Vinculo`` de ámbito ASSOCIATION con perfil ``ASSOCIATION_ADMIN`` vigente
  (códigos de DOC-002 §1.6.2).
- **Técnico evaluador** (``EVALUATOR``): el contrato le da revisión «con asignación», pero las
  asignaciones de técnicos a ranchos son de API-014 y no existen. En esta entrega se le deniega
  resolver y consultar el expediente; ``tecnico_asignado`` es el punto de extensión.

Errores: un recurso fuera del ámbito del usuario es 404 genérico (``NoEncontrado``) sin revelar
si existe; un ámbito visible sin la facultad pedida es 403 (``PermisoDenegado``).
"""

from django.db.models import Q
from django.utils import timezone

from apps.ranches.models import Ranch, Vinculo

from .models import Afiliacion, Association

PERFIL_DUENO = 'OWNER'
PERFIL_ADMINISTRADOR = 'ASSOCIATION_ADMIN'
PERFIL_TECNICO = 'EVALUATOR'

#: Estados de afiliación con vínculo institucional vivo o en trámite.
ESTADOS_EN_CURSO = ('PENDING', 'ACTIVE', 'WITHDRAWAL_PENDING')


class DecisionDenegada(Exception):
    codigo = 'PERMISSION_DENIED'


class NoEncontrado(DecisionDenegada):
    codigo = 'NOT_FOUND'


class PermisoDenegado(DecisionDenegada):
    codigo = 'PERMISSION_DENIED'


def _ahora(ahora):
    return timezone.now() if ahora is None else ahora


def cuenta_habil(usuario):
    """Cuenta autenticada, activa en Django y con estado de negocio ACTIVE."""
    return bool(
        usuario is not None and getattr(usuario, 'is_authenticated', False)
        and getattr(usuario, 'is_active', False) and getattr(usuario, 'status', None) == 'ACTIVE'
    )


def vinculos_vigentes(usuario, ahora=None):
    ahora = _ahora(ahora)
    return Vinculo.objects.filter(
        user=usuario, status='ACTIVE', valid_from__lte=ahora,
    ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=ahora))


def _exigir_cuenta(usuario):
    if not cuenta_habil(usuario):
        raise PermisoDenegado()


def es_dueno(usuario, rancho_id, ahora=None):
    return vinculos_vigentes(usuario, ahora).filter(
        scope_type='RANCH', ranch_id=rancho_id, profile=PERFIL_DUENO,
    ).exists()


def es_administrador(usuario, asociacion_id, ahora=None):
    return vinculos_vigentes(usuario, ahora).filter(
        scope_type='ASSOCIATION', association_id=asociacion_id, profile=PERFIL_ADMINISTRADOR,
    ).exists()


def tecnico_asignado(usuario, asociacion_id, rancho_id, ahora=None):
    """Punto de extensión de API-014: hoy no existen asignaciones de técnicos a ranchos."""
    return False


def _rancho(rancho_id):
    rancho = Ranch.objects.filter(pk=rancho_id).first()
    if rancho is None:
        raise NoEncontrado()
    return rancho


def _rancho_con_vinculo(usuario, rancho_id, ahora):
    """Rancho visible para quien tiene cualquier vínculo vigente en él; si no, 404."""
    if not vinculos_vigentes(usuario, ahora).filter(scope_type='RANCH', ranch_id=rancho_id).exists():
        raise NoEncontrado()
    return _rancho(rancho_id)


# --- Decisiones por acción --------------------------------------------------------------


def autorizar_solicitar_alta(usuario, rancho_id, ahora=None):
    """POST R/affiliations/: cualquier dueño vigente. Trabajador u otro perfil del rancho: 403."""
    ahora = _ahora(ahora)
    _exigir_cuenta(usuario)
    rancho = _rancho_con_vinculo(usuario, rancho_id, ahora)
    if not es_dueno(usuario, rancho_id, ahora):
        raise PermisoDenegado()
    return rancho


def autorizar_pedir_baja(usuario, rancho_id, ahora=None):
    """POST R/affiliations/{id}/withdraw/: cualquier dueño vigente (REGLAS 2.4)."""
    return autorizar_solicitar_alta(usuario, rancho_id, ahora)


def autorizar_historial_rancho(usuario, rancho_id, ahora=None):
    """GET R/affiliations/. Devuelve ``(rancho, asociaciones)``.

    - Dueño vigente: todo el historial (``asociaciones`` = None).
    - Administrador de una asociación con un trámite o vínculo en curso con el rancho: solo
      las afiliaciones con sus asociaciones. Tras la salida o el rechazo deja de ver la ruta
      viva del rancho (404) y usa el expediente congelado (S/archives/).
    - Otro perfil del rancho (trabajador, veterinario): 403, salvo que además sea administrador
      de una asociación con trámite o vínculo en curso: entonces tiene exactamente el alcance de
      ese vínculo institucional (las afiliaciones con esa asociación), no el del rancho.
    - Nadie más: 404.
    """
    ahora = _ahora(ahora)
    _exigir_cuenta(usuario)
    vigentes = vinculos_vigentes(usuario, ahora)
    vinculado_al_rancho = vigentes.filter(scope_type='RANCH', ranch_id=rancho_id).exists()
    if vinculado_al_rancho and es_dueno(usuario, rancho_id, ahora):
        return _rancho(rancho_id), None
    administradas = list(vigentes.filter(
        scope_type='ASSOCIATION', profile=PERFIL_ADMINISTRADOR,
    ).values_list('association_id', flat=True))
    if administradas:
        en_curso = Afiliacion.objects.filter(
            ranch_id=rancho_id, association_id__in=administradas, status__in=ESTADOS_EN_CURSO,
        ).filter(Q(withdrawal_due_at__isnull=True) | Q(withdrawal_due_at__gt=ahora))
        asociaciones = sorted(set(en_curso.values_list('association_id', flat=True)))
        if asociaciones:
            return _rancho(rancho_id), asociaciones
    if vinculado_al_rancho:
        raise PermisoDenegado()
    raise NoEncontrado()


def autorizar_revision(usuario, asociacion_id, ahora=None):
    """Rutas S/ de revisión institucional: administrador vigente de esa asociación.

    Asociación sin vínculo vigente del usuario: 404. Vínculo con otro perfil (técnico sin
    asignaciones, veterinario de asociación): 403.
    """
    ahora = _ahora(ahora)
    _exigir_cuenta(usuario)
    if not vinculos_vigentes(usuario, ahora).filter(scope_type='ASSOCIATION', association_id=asociacion_id).exists():
        raise NoEncontrado()
    asociacion = Association.objects.filter(pk=asociacion_id).first()
    if asociacion is None:
        raise NoEncontrado()
    if not es_administrador(usuario, asociacion_id, ahora):
        raise PermisoDenegado()
    return asociacion


def autorizar_resolver(usuario, solicitud, ahora=None):
    """Independencia del revisor (REGLAS 2.3 y 3.4; MODELO_DE_DATOS «Solicitud PENDING»).

    Quien pidió el trámite no lo resuelve aunque además sea administrador, y tampoco un dueño
    vigente del rancho: es parte interesada. Se llama después de ``autorizar_revision``.
    """
    if solicitud.requested_by_id == usuario.pk or es_dueno(usuario, solicitud.ranch_id, ahora):
        raise PermisoDenegado()
