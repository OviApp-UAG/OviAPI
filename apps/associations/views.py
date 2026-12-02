"""Rutas de API-013 bajo /api/v1/ (DOC-002 §1.6.4, tabla de afiliación).

Cada vista: autoriza con ``apps.associations.policy``, que decide con la política de API-009
(404 fuera de ámbito, 403 sin facultad),
valida la entrada con ``apps.associations.serializers`` y llama a ``apps.associations.services``. Las
respuestas usan el envoltorio de ADR-001; las listas, la paginación estricta de ADR-003; las
escrituras con resultado durable (aplicado, rechazado o en conflicto) devuelven además
``meta.receipt`` (ADR-005).
"""

from django.utils import timezone
from rest_framework import exceptions
from rest_framework.exceptions import ErrorDetail, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.parsers import SafeJSONParser
from apps.core.exceptions import IdempotencyConflict, ServiceUnavailable, StateConflict, VersionConflict
from apps.core.pagination import StrictPageNumberPagination

from . import policy as P
from . import serializers as S
from . import services as A
from .models import Afiliacion, Association, Solicitud

ORDEN_PREDETERMINADO = '-created_at'


def _validar_codigo(opciones):
    def validar(valor):
        if valor not in opciones:
            raise ValidationError('Valor no permitido.', code='invalid_value')
        return valor
    return validar


def _validar_nombre(valor):
    # DOC-002 §1.6.2.B: ``nombre`` es texto de 2–120 caracteres recortado.
    valor = valor.strip()
    if not 2 <= len(valor) <= 120:
        raise ValidationError('Fuera de rango.', code='out_of_range')
    return valor


def _validar_uuid(valor):
    try:
        return S.uuid4_de_texto(valor)
    except ValidationError:
        raise ValidationError('Se requiere un UUID versión 4.', code='invalid_format') from None


def _validar_orden(valor):
    # DOC-002 §1.6.1: orden predeterminado por fecha de registro descendente y UUID de desempate;
    # otros órdenes requieren enumeración expresa, que estas rutas no tienen.
    if valor != ORDEN_PREDETERMINADO:
        raise ValidationError('Orden no permitido.', code='invalid_value')
    return valor


def traducir(exc):
    """Error de la política o del servicio → excepción de DRF con el código de ADR-002."""
    if isinstance(exc, P.NoAutenticado):
        # 401 del contrato: con el autenticador JWT de API-006 DRF lo entrega como 401.
        return exceptions.NotAuthenticated()
    if isinstance(exc, P.NoEncontrado):
        return exceptions.NotFound()
    if isinstance(exc, P.PermisoDenegado):
        return exceptions.PermissionDenied()
    if isinstance(exc, A.Validacion):
        return ValidationError({
            campo: [ErrorDetail(exc.mensaje or 'Dato inválido.', code=codigo.lower())] for campo, codigo in exc.detalles
        } or {'non_field_errors': [ErrorDetail(exc.mensaje, code='invalid_value')]})
    if isinstance(exc, A.ConflictoVersion):
        return VersionConflict()
    if isinstance(exc, A.ConflictoEstado):
        return StateConflict()
    if isinstance(exc, A.ConflictoIdempotencia):
        return IdempotencyConflict()
    if isinstance(exc, A.ServicioNoDisponible):
        return ServiceUnavailable()
    return exc


class VistaAfiliacion(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [SafeJSONParser]
    query_param_validators = {}

    def handle_exception(self, exc):
        respuesta = super().handle_exception(traducir(exc))
        # ADR-005 «Acuse y estados»: un rechazo o conflicto con resultado durable conserva el error
        # de ADR-002 y agrega su acuse (CONFLICT/REJECTED), también al repetir la operación.
        operacion = getattr(exc, 'operacion', None)
        if operacion is not None and isinstance(respuesta.data, dict) and isinstance(respuesta.data.get('meta'), dict):
            respuesta.data['meta']['receipt'] = A.recibo(operacion)
        return respuesta

    def entrada(self, clase):
        serializer = clase(data=self.request.data)
        serializer.is_valid(raise_exception=True)
        return serializer.validated_data

    def parametro(self, nombre):
        """Valor validado de un filtro único; los repetidos o desconocidos los rechaza la paginación."""
        valores = self.request.query_params.getlist(nombre)
        if len(valores) != 1 or not valores[0]:
            return None
        try:
            return self.query_param_validators[nombre](valores[0])
        except ValidationError as exc:
            raise ValidationError({nombre: exc.detail}) from None

    def paginar(self, queryset, serializar):
        if self.request.query_params.getlist('ordering'):
            self.parametro('ordering')
        paginador = StrictPageNumberPagination()
        pagina = paginador.paginate_queryset(queryset, self.request, view=self)
        return paginador.get_paginated_response([serializar(registro) for registro in pagina])

    def escritura(self, res, ahora, datos=None):
        return Response(
            {'success': True, 'data': datos if datos is not None else S.resultado(res, ahora),
             'meta': {'receipt': A.recibo(res.operacion)}},
            status=res.estado_http,
        )


class AfiliacionesRanchoView(VistaAfiliacion):
    """GET y POST ``ranches/{ranch_id}/affiliations/``."""

    http_method_names = ['get', 'post', 'options']
    query_param_validators = {'status': _validar_codigo(A.ESTADOS_AFILIACION), 'ordering': _validar_orden}

    def get(self, request, ranch_id):
        ahora = timezone.now()
        rancho, asociaciones = P.autorizar_historial_rancho(request.user, ranch_id, ahora)
        consulta = A.anotar_estado_afiliacion(
            Afiliacion.objects.filter(ranch=rancho).select_related('requested_by', 'association'), ahora,
        )
        if asociaciones is not None:
            consulta = consulta.filter(association_id__in=asociaciones)
        estado = self.parametro('status')
        if estado:
            consulta = consulta.filter(estado_efectivo=estado)
        return self.paginar(consulta.order_by('-created_at', 'id'), lambda a: {
            **S.datos_afiliacion(a, ahora), 'association_name': a.association.name,
        })

    def post(self, request, ranch_id):
        rancho = P.autorizar_solicitar_alta(request.user, ranch_id)
        datos = self.entrada(S.AltaSerializer)
        res = A.solicitar_afiliacion(
            actor=request.user, rancho=rancho, asociacion_id=datos['association_id'],
            secciones=datos['shared_sections'], terms_version=datos['terms_version'],
            operation_id=datos['operation_id'],
            autorizar=lambda: P.autorizar_solicitar_alta(request.user, ranch_id),
        )
        ahora = timezone.now()
        return self.escritura(res, ahora, S.datos_solicitud(res.solicitud, ahora))


class BajaAfiliacionView(VistaAfiliacion):
    """POST ``ranches/{ranch_id}/affiliations/{affiliation_id}/withdraw/``: 202."""

    http_method_names = ['post', 'options']

    def post(self, request, ranch_id, affiliation_id):
        rancho = P.autorizar_pedir_baja(request.user, ranch_id)
        if not Afiliacion.objects.filter(pk=affiliation_id, ranch=rancho).exists():
            raise P.NoEncontrado()
        datos = self.entrada(S.BajaSerializer)
        res = A.solicitar_baja(
            actor=request.user, rancho=rancho, afiliacion_id=affiliation_id, motivo=datos['motivo'],
            base_version=datos['base_version'], operation_id=datos['operation_id'],
            autorizar=lambda: P.autorizar_pedir_baja(request.user, ranch_id),
        )
        ahora = timezone.now()
        return self.escritura(res, ahora, {
            'withdrawal_request_id': str(res.solicitud.pk), **S.resultado(res, ahora),
        })


class DirectorioAsociacionesView(VistaAfiliacion):
    http_method_names = ['get', 'options']
    query_param_validators = {'nombre': _validar_nombre, 'ordering': _validar_orden}

    def get(self, request):
        P.exigir_cuenta_activa(request.user)
        consulta = Association.objects.filter(status='ACTIVE').only('id', 'name')
        nombre = self.parametro('nombre')
        if nombre:
            consulta = consulta.filter(name__icontains=nombre)
        return self.paginar(consulta.order_by('-created_at', 'id'),
                            lambda asociacion: {'id': str(asociacion.pk), 'nombre': asociacion.name})


class RanchosAsociacionView(VistaAfiliacion):
    """GET ``associations/{association_id}/ranches/``: expediente compartido vivo."""

    http_method_names = ['get', 'options']
    query_param_validators = {
        'nombre': _validar_nombre, 'affiliation_status': _validar_codigo(A.ESTADOS_AFILIACION),
        'ordering': _validar_orden,
    }

    def get(self, request, association_id):
        ahora = timezone.now()
        asociacion = P.autorizar_expediente_compartido(request.user, association_id, ahora)
        consulta = A.anotar_estado_afiliacion(
            Afiliacion.objects.filter(association=asociacion).filter(A.q_viva(ahora)).select_related('ranch'), ahora,
        )
        assigned = P.ranchos_asignados(request.user, association_id, ahora)
        if assigned is not None:
            consulta = consulta.filter(ranch_id__in=assigned)
        nombre = self.parametro('nombre')
        if nombre:
            consulta = consulta.filter(ranch__name__icontains=nombre)
        estado = self.parametro('affiliation_status')
        if estado:
            consulta = consulta.filter(estado_efectivo=estado)
        consulta = consulta.order_by('-ranch__created_at', 'ranch_id')
        return self.paginar(consulta, lambda a: S.datos_rancho_compartido(a, ahora))


class SolicitudesAsociacionView(VistaAfiliacion):
    """GET ``associations/{association_id}/affiliation-requests/``."""

    http_method_names = ['get', 'options']
    query_param_validators = {
        'status': _validar_codigo(A.ESTADOS_SOLICITUD), 'ranch_id': _validar_uuid, 'ordering': _validar_orden,
    }

    def get(self, request, association_id):
        ahora = timezone.now()
        asociacion = P.autorizar_revision(request.user, association_id, ahora)
        consulta = A.anotar_estado_solicitud(
            Solicitud.objects.filter(association=asociacion).select_related('afiliacion', 'ranch', 'requested_by', 'resolved_by'),
            ahora,
        )
        assigned = P.ranchos_asignados(request.user, association_id, ahora, permitir_suspendida=True)
        if assigned is not None:
            consulta = consulta.filter(ranch_id__in=assigned)
        estado = self.parametro('status')
        if estado:
            consulta = consulta.filter(estado_efectivo=estado)
        rancho = self.parametro('ranch_id')
        if rancho:
            consulta = consulta.filter(ranch_id=rancho)
        return self.paginar(consulta.order_by('-created_at', 'id'), lambda s: S.datos_solicitud(s, ahora, nombre_rancho=True))


def _solicitud_de(asociacion, request_id):
    solicitud = Solicitud.objects.filter(pk=request_id, association=asociacion).first()
    if solicitud is None:
        raise P.NoEncontrado()
    return solicitud


def _autorizar_resolucion(usuario, association_id, solicitud):
    """Facultad de revisar en la asociación e independencia frente a ``solicitud``.

    La vista lo exige antes de validar la entrada y el servicio lo repite dentro de su
    transacción (ADR-004).
    """
    P.autorizar_revision(usuario, association_id)
    P.autorizar_resolver(usuario, solicitud)


class ResolverSolicitudView(VistaAfiliacion):
    """POST ``associations/{association_id}/affiliation-requests/{request_id}/resolve/``."""

    http_method_names = ['post', 'options']

    def post(self, request, association_id, request_id):
        asociacion = P.autorizar_revision(request.user, association_id)
        solicitud = _solicitud_de(asociacion, request_id)
        P.autorizar_resolver(request.user, solicitud)
        datos = self.entrada(S.ResolverSerializer)
        res = A.resolver_solicitud(
            actor=request.user, asociacion=asociacion, solicitud_id=solicitud.pk, decision=datos['decision'],
            motivo=datos['motivo'], base_version=datos['base_version'], operation_id=datos['operation_id'],
            autorizar=lambda: _autorizar_resolucion(request.user, association_id, solicitud),
        )
        return self.escritura(res, timezone.now())


class ConfirmarBajaView(VistaAfiliacion):
    """POST ``associations/{association_id}/affiliation-requests/{request_id}/confirm-withdrawal/``."""

    http_method_names = ['post', 'options']

    def post(self, request, association_id, request_id):
        asociacion = P.autorizar_revision(request.user, association_id)
        solicitud = _solicitud_de(asociacion, request_id)
        P.autorizar_resolver(request.user, solicitud)
        datos = self.entrada(S.ConfirmarBajaSerializer)
        res = A.confirmar_baja(
            actor=request.user, asociacion=asociacion, solicitud_id=solicitud.pk, motivo=datos['motivo'],
            base_version=datos['base_version'], operation_id=datos['operation_id'],
            autorizar=lambda: _autorizar_resolucion(request.user, association_id, solicitud),
        )
        return self.escritura(res, timezone.now())


class ArchivoAfiliacionView(VistaAfiliacion):
    """GET ``associations/{association_id}/archives/{affiliation_id}/``: expediente congelado.

    Solo existe para una afiliación terminada de esa asociación. Si la baja venció y la tarea
    del servidor aún no registró el término, responde con el expediente al corte sin escribir
    nada (ADR-008: GET no cambia negocio; ver ``services.consultar_expediente``).
    """

    http_method_names = ['get', 'options']

    def get(self, request, association_id, affiliation_id):
        ahora = timezone.now()
        asociacion = P.autorizar_archivo(request.user, association_id, ahora)
        afiliacion = Afiliacion.objects.filter(pk=affiliation_id, association=asociacion).first()
        if afiliacion is None or not P.en_ambito_delegado(request.user, association_id, afiliacion.ranch_id, ahora):
            raise P.NoEncontrado()
        if request.query_params:
            raise ValidationError({'query': 'Esta consulta no admite filtros.'})
        datos = A.consultar_expediente(afiliacion, lambda archivo: S.datos_archivo(archivo, ahora, actor=request.user), ahora)
        if datos is None:
            raise P.NoEncontrado()
        return Response(datos)


# Institutional member administration (API-014).
from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone
from rest_framework.exceptions import NotAuthenticated, NotFound, PermissionDenied

from apps.accounts.access_policy import (
    PermissionCode, ProfileCode, effective_vinculo_permissions, evaluate_access, vinculo_is_active,
)
from apps.accounts.sensitive_action_policy import Scope, ScopeKind
from apps.accounts.serializers import instant
from apps.ranches.models import Vinculo
from apps.ranches.services import PROFILE_PUBLIC, base_data, member_display_name
from apps.ranches.views import RanchAPIView, options

INSTITUTIONAL_PROFILES = (
    ProfileCode.ASSOCIATION_ADMIN.value,
    ProfileCode.EVALUATOR_TECH.value,
    ProfileCode.ASSOCIATION_VET.value,
)
PUBLIC_PROFILES = {PROFILE_PUBLIC.get(profile, profile): profile for profile in INSTITUTIONAL_PROFILES}


def institutional_member_data(link, now, *, display=False):
    permissions = effective_vinculo_permissions(link) if vinculo_is_active(link, now) else ()
    assignments = link.delegated_ranches.all()
    labels = {}
    if display:
        from .members import assignment_ranch_names

        labels = {'nombre': member_display_name(link, now), 'ranch_names': assignment_ranch_names(assignments)}
    return {
        **base_data(link),
        'user_id': str(link.user.public_id),
        'profile': PROFILE_PUBLIC.get(link.profile, link.profile),
        'permissions': sorted(permission.value for permission in permissions),
        'status': link.status,
        'valid_from': instant(link.valid_from),
        'valid_until': instant(link.valid_until),
        'ranch_ids': sorted(str(ranch.pk) for ranch in assignments),
        **labels,
    }


class AssociationMembersView(RanchAPIView):
    filters = {
        'profile': options(PUBLIC_PROFILES),
        'status': options(dict(Vinculo.STATUS_CHOICES)),
    }

    @transaction.atomic
    def get(self, request, association_id):
        if not Association.objects.filter(pk=association_id, status='ACTIVE').exists():
            raise NotFound()

        members = Vinculo.objects.filter(scope_type='ASSOCIATION', association_id=association_id)
        # API-009 grant/revoke locks the same row. Hold only the actor's active
        # link until the filtered page and its public representation are materialized.
        actor_link = members.select_for_update(of=('self',)).filter(user=request.user, status='ACTIVE').first()
        if actor_link is None:
            raise NotFound()
        now = timezone.now()

        decision = evaluate_access(
            request.user, Scope(ScopeKind.ASSOCIATION, association_id), PermissionCode.VINCULO_READ,
            session=getattr(request, 'acting_session', None),
            required_profile=ProfileCode.ASSOCIATION_ADMIN, now=now,
        )
        if not decision.allowed:
            if decision.http_status == 404:
                raise NotFound()
            if decision.http_status == 401:
                raise NotAuthenticated()
            raise PermissionDenied()

        from .members import named_assignment_ranches

        queryset = members.filter(profile__in=INSTITUTIONAL_PROFILES).select_related('user').prefetch_related(
            Prefetch('delegated_ranches', queryset=named_assignment_ranches(association_id, now)),
        )
        profile = request.query_params.get('profile')
        if profile in PUBLIC_PROFILES:
            queryset = queryset.filter(profile=PUBLIC_PROFILES[profile])
        status = request.query_params.get('status')
        if status in dict(Vinculo.STATUS_CHOICES):
            queryset = queryset.filter(status=status)
        return self.page(queryset, lambda link: institutional_member_data(link, now, display=True))
