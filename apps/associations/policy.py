"""Autorización de API-013 (afiliación, compartición y baja institucional) sobre la política de API-009.

Cada decisión pasa por ``apps.accounts.access_policy.evaluate_access``: el vínculo debe estar
vigente, su perfil debe existir en el catálogo versionado y el permiso pedido debe estar a la
vez en el techo del perfil y en ``Vinculo.permissions`` (la concesión es obligatoria: un perfil
sin el permiso concedido no basta). La política nunca usa ``is_staff`` ni ``is_superuser`` y
deniega por omisión. Este módulo solo agrega las reglas propias de la afiliación:

- **Rutas del rancho** (``R/affiliations/``). Pide el alta o la baja quien tiene un vínculo
  vigente de perfil ``OWNER`` en el rancho con ``affiliation.request`` o
  ``affiliation.request_withdrawal`` concedido. ``Ranch.official_owner`` sin vínculo vigente no
  basta (MODELO_DE_DATOS «Dueño oficial») y un administrador institucional no pide por el rancho
  aunque su perfil tenga ese permiso en la asociación. El historial lo lee el dueño con
  ``ranch.read``.
- **Rutas de la asociación** (``S/``). ``affiliation.resolve`` para ver y resolver trámites,
  ``affiliation.read_shared`` para el expediente compartido vivo y
  ``affiliation.read_frozen_archive`` para el expediente congelado, siempre con el vínculo de
  esa asociación. Los técnicos y veterinarios requieren acreditación y un ámbito delegado.
  El veterinario exige además un vínculo individual del rancho.
- **Independencia del revisor** (REGLAS 2.3 y 3.4): quien pidió el trámite no lo resuelve
  (``self_resolution`` de API-009) y tampoco un dueño vigente del rancho.

Errores: un recurso fuera del ámbito del usuario es 404 genérico (``NoEncontrado``) sin revelar
si existe; un ámbito visible sin la facultad pedida es 403 (``PermisoDenegado``); una cuenta que
la política ya no reconoce como activa es ``NoAutenticado`` (401 del contrato).
"""

from django.db.models import Q
from django.utils import timezone

from apps.accounts.access_policy import PermissionCode, ProfileCode, evaluate_access
from apps.accounts.credentials import DatabaseAccreditationReader, ProfessionalAccreditation
from apps.accounts.sensitive_action_policy import Scope, ScopeKind
from apps.ranches.models import Ranch, Vinculo

from .models import Afiliacion, Association

PERFIL_DUENO = ProfileCode.OWNER.value

PERMISO_ALTA = PermissionCode.AFFILIATION_REQUEST
PERMISO_BAJA = PermissionCode.AFFILIATION_REQUEST_WITHDRAWAL
PERMISO_HISTORIAL = PermissionCode.RANCH_READ
PERMISO_REVISION = PermissionCode.AFFILIATION_RESOLVE
PERMISO_EXPEDIENTE = PermissionCode.AFFILIATION_READ_SHARED
PERMISO_ARCHIVO = PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE

#: Estados de afiliación con vínculo institucional vivo o en trámite.
ESTADOS_EN_CURSO = ('PENDING', 'ACTIVE', 'WITHDRAWAL_PENDING')


class DecisionDenegada(Exception):
    codigo = 'PERMISSION_DENIED'


class NoEncontrado(DecisionDenegada):
    codigo = 'NOT_FOUND'


class PermisoDenegado(DecisionDenegada):
    codigo = 'PERMISSION_DENIED'


class NoAutenticado(DecisionDenegada):
    codigo = 'AUTHENTICATION_REQUIRED'


def _ahora(ahora):
    return timezone.now() if ahora is None else ahora


def exigir_cuenta_activa(usuario):
    """Cuenta real y activa antes de mirar ningún recurso, en el mismo orden que API-009.

    ``evaluate_access`` espera una cuenta (no un anónimo) y responde 401 a una cuenta inactiva
    antes de buscar vínculos; se comprueba aquí primero para que una cuenta suspendida reciba lo
    mismo exista o no el recurso.
    """
    if usuario is None or not getattr(usuario, 'is_authenticated', False):
        raise NoAutenticado()
    if not getattr(usuario, 'is_active', False) or getattr(usuario, 'status', None) != 'ACTIVE':
        raise NoAutenticado()


def _evaluar(usuario, ambito, permiso, ahora, **contexto):
    lector = LectorInstitucional(ahora, permitir_suspendida=permiso is PERMISO_REVISION)
    return evaluate_access(usuario, ambito, permiso, now=ahora, accreditation_reader=lector, **contexto)


def _exigir(usuario, ambito, permiso, ahora, **contexto):
    """Decisión de API-009 traducida a los errores de este módulo."""
    decision = _evaluar(usuario, ambito, permiso, ahora, **contexto)
    if decision.allowed:
        return decision
    if decision.http_status == 401:
        raise NoAutenticado()
    if decision.http_status == 404:
        raise NoEncontrado()
    raise PermisoDenegado()


def _ambito_rancho(rancho_id):
    return Scope(ScopeKind.RANCH, rancho_id)


def _ambito_asociacion(asociacion_id):
    return Scope(ScopeKind.ASSOCIATION, asociacion_id)


def vinculos_vigentes(usuario, ahora=None):
    ahora = _ahora(ahora)
    return Vinculo.objects.filter(
        user=usuario, status='ACTIVE', valid_from__lte=ahora,
    ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=ahora))


def es_dueno(usuario, rancho_id, ahora=None):
    """Vínculo directo y vigente de perfil OWNER en el rancho (no decide permisos)."""
    return vinculos_vigentes(usuario, ahora).filter(
        scope_type='RANCH', ranch_id=rancho_id, profile=PERFIL_DUENO,
    ).exists()


def _rancho(rancho_id):
    rancho = Ranch.objects.filter(pk=rancho_id).first()
    if rancho is None:
        raise NoEncontrado()
    return rancho


def _exigir_vinculo_en_el_rancho(usuario, rancho_id, ahora):
    """Las rutas de dueño solo son visibles para quien tiene un vínculo vigente en el rancho.

    Sin él la respuesta es 404, también para el personal de una asociación afiliada o que lo
    estuvo: su alcance sobre el rancho es institucional y se decide en ``autorizar_historial_rancho``
    y en las rutas ``S/``.
    """
    if not vinculos_vigentes(usuario, ahora).filter(scope_type='RANCH', ranch_id=rancho_id).exists():
        raise NoEncontrado()


# --- Decisiones por acción --------------------------------------------------------------


def _autorizar_dueno(usuario, rancho_id, permiso, ahora):
    ahora = _ahora(ahora)
    exigir_cuenta_activa(usuario)
    _exigir_vinculo_en_el_rancho(usuario, rancho_id, ahora)
    _exigir(usuario, _ambito_rancho(rancho_id), permiso, ahora)
    if not es_dueno(usuario, rancho_id, ahora):
        raise PermisoDenegado()
    return _rancho(rancho_id)


def autorizar_solicitar_alta(usuario, rancho_id, ahora=None):
    """POST R/affiliations/: dueño vigente con ``affiliation.request``. Otro perfil del rancho: 403."""
    return _autorizar_dueno(usuario, rancho_id, PERMISO_ALTA, ahora)


def autorizar_pedir_baja(usuario, rancho_id, ahora=None):
    """POST R/affiliations/{id}/withdraw/: dueño vigente con ``affiliation.request_withdrawal``."""
    return _autorizar_dueno(usuario, rancho_id, PERMISO_BAJA, ahora)


def asociaciones_que_revisa(usuario, ahora=None):
    """Asociaciones donde la política concede al usuario ``affiliation.resolve``."""
    ahora = _ahora(ahora)
    candidatas = vinculos_vigentes(usuario, ahora).filter(
        scope_type='ASSOCIATION',
    ).values_list('association_id', flat=True).distinct()
    return [
        asociacion_id for asociacion_id in candidatas
        if _evaluar(usuario, _ambito_asociacion(asociacion_id), PERMISO_REVISION, ahora).allowed
    ]


def autorizar_historial_rancho(usuario, rancho_id, ahora=None):
    """GET R/affiliations/. Devuelve ``(rancho, asociaciones)``.

    - Dueño vigente con ``ranch.read``: todo el historial (``asociaciones`` = None).
    - Revisor (``affiliation.resolve``) de una asociación con un trámite o vínculo en curso con
      el rancho: solo las afiliaciones con sus asociaciones. Tras la salida o el rechazo deja de
      ver la ruta viva del rancho (404) y usa el expediente congelado (S/archives/).
    - Otro perfil del rancho (trabajador, veterinario): 403, salvo que además sea revisor de una
      asociación con trámite o vínculo en curso: entonces tiene exactamente el alcance de ese
      vínculo institucional (las afiliaciones con esa asociación), no el del rancho.
    - Nadie más: 404.
    """
    ahora = _ahora(ahora)
    exigir_cuenta_activa(usuario)
    vinculado_al_rancho = vinculos_vigentes(usuario, ahora).filter(scope_type='RANCH', ranch_id=rancho_id).exists()
    if vinculado_al_rancho and es_dueno(usuario, rancho_id, ahora):
        decision = _evaluar(usuario, _ambito_rancho(rancho_id), PERMISO_HISTORIAL, ahora)
        if decision.allowed:
            return _rancho(rancho_id), None
        if decision.http_status == 401:
            raise NoAutenticado()
    revisadas = asociaciones_que_revisa(usuario, ahora)
    if revisadas:
        en_curso = Afiliacion.objects.filter(
            ranch_id=rancho_id, association_id__in=revisadas, status__in=ESTADOS_EN_CURSO,
        ).filter(Q(withdrawal_due_at__isnull=True) | Q(withdrawal_due_at__gt=ahora))
        asociaciones = sorted(set(en_curso.values_list('association_id', flat=True)))
        asociaciones = [value for value in asociaciones if en_ambito_delegado(usuario, value, rancho_id, ahora)]
        if asociaciones:
            return _rancho(rancho_id), asociaciones
    if vinculado_al_rancho:
        raise PermisoDenegado()
    raise NoEncontrado()


def _autorizar_en_la_asociacion(usuario, asociacion_id, permiso, ahora):
    """Asociación sin vínculo vigente del usuario: 404. Vínculo sin el permiso: 403."""
    ahora = _ahora(ahora)
    exigir_cuenta_activa(usuario)
    _exigir(usuario, _ambito_asociacion(asociacion_id), permiso, ahora)
    estatus = ('ACTIVE', 'SUSPENDED') if permiso is PERMISO_REVISION else ('ACTIVE',)
    asociacion = Association.objects.filter(pk=asociacion_id, status__in=estatus).first()
    if asociacion is None:
        raise NoEncontrado()
    return asociacion


def autorizar_revision(usuario, asociacion_id, ahora=None):
    """S/affiliation-requests/ y sus acciones: ``affiliation.resolve`` en esa asociación."""
    return _autorizar_en_la_asociacion(usuario, asociacion_id, PERMISO_REVISION, ahora)


def autorizar_expediente_compartido(usuario, asociacion_id, ahora=None):
    """S/ranches/: ``affiliation.read_shared`` en esa asociación."""
    return _autorizar_en_la_asociacion(usuario, asociacion_id, PERMISO_EXPEDIENTE, ahora)


def autorizar_archivo(usuario, asociacion_id, ahora=None):
    """S/archives/: ``affiliation.read_frozen_archive`` en esa asociación."""
    return _autorizar_en_la_asociacion(usuario, asociacion_id, PERMISO_ARCHIVO, ahora)


def autorizar_resolver(usuario, solicitud, ahora=None):
    """Independencia del revisor (REGLAS 2.3 y 3.4; MODELO_DE_DATOS «Solicitud PENDING»).

    Quien pidió el trámite no lo resuelve aunque además tenga ``affiliation.resolve`` (la política
    de API-009 lo deniega como autorresolución), y tampoco un dueño vigente del rancho: es parte
    interesada. Se llama después de ``autorizar_revision``.
    """
    ahora = _ahora(ahora)
    _exigir(
        usuario, _ambito_asociacion(solicitud.association_id), PERMISO_REVISION, ahora,
        requester_id=solicitud.requested_by_id,
    )
    if not en_ambito_delegado(usuario, solicitud.association_id, solicitud.ranch_id, ahora, permitir_suspendida=True):
        raise NoEncontrado()
    if es_dueno(usuario, solicitud.ranch_id, ahora):
        raise PermisoDenegado()


def ranchos_asignados(usuario, asociacion_id, ahora=None, *, permitir_suspendida=False):
    """None corresponde al administrador; profesionales reciben solo ámbitos acreditados."""
    ahora = _ahora(ahora)
    activos = vinculos_vigentes(usuario, ahora)
    estatus = ('ACTIVE', 'SUSPENDED') if permitir_suspendida else ('ACTIVE',)
    link = activos.filter(scope_type='ASSOCIATION', association_id=asociacion_id, association__status__in=estatus).first()
    if link is None:
        return set()
    if link.profile == ProfileCode.ASSOCIATION_ADMIN.value:
        return None
    asignados = link.delegated_ranches.values_list('pk', flat=True)
    acreditados = ProfessionalAccreditation.objects.filter(
        user=usuario, ranch_id__in=asignados, active=True, valid_from__lte=ahora,
    ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=ahora))
    if link.profile == ProfileCode.ASSOCIATION_VET.value:
        directos = activos.filter(scope_type='RANCH', profile=ProfileCode.ASSOCIATION_VET.value)
        acreditados = acreditados.filter(ranch_id__in=directos.values_list('ranch_id', flat=True))
    return set(acreditados.values_list('ranch_id', flat=True))


def en_ambito_delegado(usuario, asociacion_id, rancho_id, ahora=None, *, permitir_suspendida=False):
    asignados = ranchos_asignados(usuario, asociacion_id, ahora, permitir_suspendida=permitir_suspendida)
    return asignados is None or rancho_id in asignados


class LectorInstitucional:
    def __init__(self, ahora, *, permitir_suspendida=False):
        self.ahora = ahora
        self.permitir_suspendida = permitir_suspendida

    def is_verified(self, actor, scope):
        if scope.kind is ScopeKind.RANCH:
            return DatabaseAccreditationReader().is_verified(actor, scope)
        if scope.kind is ScopeKind.ASSOCIATION:
            return bool(ranchos_asignados(actor, scope.id, self.ahora, permitir_suspendida=self.permitir_suspendida))
        return False
