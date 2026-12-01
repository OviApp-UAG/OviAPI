"""Entradas y salidas de las rutas de API-013 (DOC-002 §1.6.2 y §1.6.4).

Entradas estrictas: cuerpo JSON objeto, sin campos no enumerados, sin conversiones implícitas.
Salidas: solo los campos públicos enumerados; una cuenta se expone como «usuario mínimo»
(``id`` = ``public_id`` y ``nombre``), nunca con su llave interna ni sus contactos.
"""

import re
import uuid

from rest_framework import serializers
from rest_framework.exceptions import ErrorDetail, ValidationError

from apps.accounts.serializers import StrictBooleanField, StrictCharField, StrictSerializer

from apps.auditing.services import MotivoInvalido, normalizar_motivo
from apps.core.versioning import BaseVersionField

from . import services as A

UUID4_RE = re.compile(r'^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-4[0-9a-fA-F]{3}-[89abAB][0-9a-fA-F]{3}-[0-9a-fA-F]{12}$')
MAX_ENTERO = 2_147_483_647


def _error(codigo, mensaje='El dato no es válido.'):
    return ValidationError([ErrorDetail(mensaje, code=codigo)])


def uuid4_de_texto(valor):
    """UUID v4 de DOC-002 §1.6.2.B: 36 caracteres con guiones, versión 4 y variante estándar."""
    if not isinstance(valor, str) or not UUID4_RE.fullmatch(valor):
        raise _error('invalid_format', 'Se requiere un UUID versión 4.')
    return uuid.UUID(valor)


class UUID4Field(serializers.Field):
    def to_internal_value(self, data):
        return uuid4_de_texto(data)


class VersionField(BaseVersionField):
    def to_internal_value(self, data):
        valor = super().to_internal_value(data)
        if valor > MAX_ENTERO:
            raise _error('out_of_range', 'Versión fuera de rango.')
        return valor


class MotivoField(StrictCharField):
    """Motivo de DOC-002: texto recortado de 10 a 1,000 caracteres (no bytes)."""

    def __init__(self, **kwargs):
        super().__init__(trim_whitespace=False, allow_blank=True, **kwargs)

    def to_internal_value(self, data):
        valor = super().to_internal_value(data)
        try:
            return normalizar_motivo(valor, requerido=True)
        except MotivoInvalido as exc:
            raise _error(exc.code.lower(), str(exc)) from None


class CodigoField(StrictCharField):
    def __init__(self, opciones, **kwargs):
        self.opciones = tuple(opciones)
        super().__init__(trim_whitespace=False, **kwargs)

    def to_internal_value(self, data):
        valor = super().to_internal_value(data)
        if valor not in self.opciones:
            raise _error('invalid_value', 'El valor no está en el catálogo.')
        return valor


class SeccionesField(serializers.Field):
    """ListaCodigo del catálogo SECTION, sin repetidos (DOC-002 §1.6.2.B y C)."""

    def to_internal_value(self, data):
        if not isinstance(data, list):
            raise _error('invalid_format', 'Se requiere una lista de códigos.')
        errores, vistos = {}, set()
        for indice, codigo in enumerate(data):
            if not isinstance(codigo, str):
                errores[indice] = [ErrorDetail('Se requiere un código de texto.', code='invalid_format')]
            elif codigo not in A.SECCIONES:
                errores[indice] = [ErrorDetail('Sección desconocida.', code='invalid_value')]
            elif codigo in vistos:
                errores[indice] = [ErrorDetail('Sección repetida.', code='invalid_value')]
            vistos.add(codigo)
        if errores:
            raise ValidationError(errores)
        return list(data)


class AltaSerializer(StrictSerializer):
    operation_id = UUID4Field()
    association_id = UUID4Field()
    shared_sections = SeccionesField()
    # Mismo límite que Afiliacion.terms_version y apps.associations.settings_checks.MAX_VERSION.
    terms_version = StrictCharField(trim_whitespace=False, min_length=1, max_length=32)
    terms_accepted = StrictBooleanField()

    def validate_terms_accepted(self, valor):
        if valor is not True:
            raise _error('invalid_value', 'Debes aceptar las condiciones de afiliación.')
        return valor


class ResolverSerializer(StrictSerializer):
    operation_id = UUID4Field()
    base_version = VersionField()
    decision = CodigoField(A.DECISIONES)
    motivo = MotivoField()


class BajaSerializer(StrictSerializer):
    operation_id = UUID4Field()
    base_version = VersionField()
    motivo = MotivoField()


ConfirmarBajaSerializer = BajaSerializer


# --- Salidas ---------------------------------------------------------------------------------


def usuario_minimo(usuario):
    if usuario is None:
        return None
    return {'id': str(usuario.public_id), 'nombre': usuario.nombre or ''}


def _base(registro):
    return {
        'id': str(registro.pk), 'version': registro.version,
        'created_at': A.instante(registro.created_at), 'updated_at': A.instante(registro.updated_at),
    }


def datos_afiliacion(afiliacion, ahora):
    return {
        **_base(afiliacion),
        'ranch_id': str(afiliacion.ranch_id),
        'association_id': str(afiliacion.association_id),
        'status': A.estado_efectivo(afiliacion, ahora),
        'shared_sections': list(afiliacion.shared_sections),
        'terms_version': afiliacion.terms_version,
        'requested_by': usuario_minimo(afiliacion.requested_by),
        'requested_at': A.instante(afiliacion.requested_at),
        'active_from': A.instante(afiliacion.active_from),
        'withdrawal_requested_at': A.instante(afiliacion.withdrawal_requested_at),
        'withdrawal_due_at': A.instante(afiliacion.withdrawal_due_at),
        'ended_at': A.instante(A.termino_efectivo(afiliacion, ahora)),
    }


def datos_solicitud(solicitud, ahora, *, nombre_rancho=False):
    """Tipo Solicitud de DOC-002 §1.6.2.F, más ``ranch_id`` y ``association_id`` de contexto."""
    afiliacion = solicitud.afiliacion
    surtio_efecto = solicitud.kind == 'WITHDRAWAL' and solicitud.status == 'PENDING' and A.vencida(afiliacion, ahora)
    return {
        **_base(solicitud),
        'kind': solicitud.kind,
        'ranch_id': str(solicitud.ranch_id),
        **({'ranch_name': solicitud.ranch.name} if nombre_rancho else {}),
        'association_id': str(solicitud.association_id),
        'resource_id': str(solicitud.afiliacion_id),
        'resource_version': solicitud.resource_version,
        'proposed_changes': list(solicitud.proposed_changes),
        'motivo': solicitud.motivo or None,
        'evidence_ids': [],
        'status': 'APPROVED' if surtio_efecto else solicitud.status,
        'requested_by': usuario_minimo(solicitud.requested_by),
        'requested_at': A.instante(solicitud.requested_at),
        'decision': 'APPROVE' if surtio_efecto else solicitud.decision or None,
        'resolved_by': usuario_minimo(solicitud.resolved_by),
        'resolved_at': A.instante(afiliacion.withdrawal_due_at if surtio_efecto else solicitud.resolved_at),
        'resolution_reason': (A.EXPLICACIONES_SISTEMA[A.REGLA_VENCIMIENTO] if surtio_efecto
                              else solicitud.resolution_reason or None),
    }


def datos_rancho_compartido(afiliacion, ahora):
    """Tipo Rancho de DOC-002 §1.6.2.F sin dirección ni coordenadas (no se comparten)."""
    rancho = afiliacion.ranch
    return {
        **_base(rancho),
        'nombre': rancho.name, 'pais': rancho.country, 'estado': rancho.state,
        'municipio': rancho.municipality, 'localidad': rancho.locality,
        'ubicacion_descriptiva': rancho.descriptive_location, 'timezone': rancho.timezone,
        'upp': rancho.upp or None,
        'affiliation': {
            'id': str(afiliacion.pk), 'association_id': str(afiliacion.association_id),
            'status': A.estado_efectivo(afiliacion, ahora),
        },
    }


def datos_archivo(archivo, ahora, *, actor):
    from apps.auditing.history import archive_permissions, project_archive
    secciones, contenido = project_archive(archivo, archive_permissions(actor, archivo.association_id, ahora))
    afiliacion = datos_afiliacion(archivo.afiliacion, ahora)
    afiliacion['shared_sections'] = secciones
    return {
        'id': str(archivo.pk), 'version': archivo.version, 'created_at': A.instante(archivo.created_at),
        'affiliation': afiliacion,
        'snapshot_at': A.instante(archivo.snapshot_at),
        'shared_sections': secciones,
        'content': contenido,
    }


def resultado(res, ahora):
    """ResultadoResolucion (DOC-002 §1.6.2.F): la Solicitud y la afiliación afectada."""
    return {'request': datos_solicitud(res.solicitud, ahora), 'resource': datos_afiliacion(res.afiliacion, ahora)}
