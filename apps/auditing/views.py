from datetime import date
import re
from uuid import UUID

from django.db.models import Q
from django.db.models.functions import Upper
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PermissionCode, effective_vinculo_permissions
from apps.associations import policy as affiliation_policy
from apps.associations.models import ArchivoAfiliacion
from apps.core.domain import DomainAPIView, require_access, actor_stay
from apps.core.models import Auditoria
from apps.ranches.models import Vinculo
from apps.core.pagination import StrictPageNumberPagination


from .transfer_history import shared_event, shared_history
from .history import (
    RESOURCE_PERMISSIONS, SECTION_PERMISSIONS, animal_resources, archive_permissions,
    archived_animal_resources, project_archive, project_event,
)


def _parse_query(request, allowed):
    allowed = {*allowed, "page", "page_size", "ordering"}
    values = {}
    for key, value in request.query_params.items():
        if key not in allowed or not value or len(request.query_params.getlist(key)) != 1:
            raise ValidationError({key: "Parámetro desconocido, repetido o vacío."})
        values[key] = value
    parsed = {}
    for key in ("fecha_desde", "fecha_hasta"):
        if key in values:
            if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", values[key]):
                raise ValidationError({key: "Usa una fecha YYYY-MM-DD válida."})
            try:
                parsed[key] = date.fromisoformat(values[key])
            except ValueError as exc:
                raise ValidationError({key: "Usa una fecha YYYY-MM-DD válida."}) from exc
    if parsed.get("fecha_desde") and parsed.get("fecha_hasta") and parsed["fecha_desde"] > parsed["fecha_hasta"]:
        raise ValidationError({"fecha_hasta": "La fecha final no puede preceder a la fecha inicial."})
    if values.get("ordering") not in (None, "fecha_registro", "-fecha_registro"):
        raise ValidationError({"ordering": "El campo de orden no está permitido."})
    if 'resource_id' in values:
        try:
            parsed['resource_id'] = str(UUID(values['resource_id']))
        except ValueError as exc:
            raise ValidationError({'resource_id': 'Se requiere un UUID válido.'}) from exc
    parsed.update({k: v for k, v in values.items() if k not in parsed})
    return parsed


def _current_access(actor, ranch_id, association_id=None):
    # Resolve each distinct permission/section once per request, including resources
    # that share a section but require different grants (animal/measurement).
    allowed = set()
    for permission, section in set(RESOURCE_PERMISSIONS.values()) | {
        (permission, section) for section, permission in SECTION_PERMISSIONS.items()
    }:
        try:
            require_access(actor, ranch_id, permission, section=section, institutional_association_id=association_id)
        except (PermissionDenied, NotFound):
            continue
        allowed.add((permission, section))
    return allowed


def _archive(actor, ranch_id, animal_id=None):
    now = timezone.now()
    associations = affiliation_policy.vinculos_vigentes(actor, now).filter(
        scope_type='ASSOCIATION').values_list('association_id', flat=True)
    archives = ArchivoAfiliacion.objects.filter(
        ranch_id=ranch_id, association_id__in=associations, afiliacion__status='ENDED')
    history, authorized = {}, False
    for archive in archives:
        try:
            affiliation_policy.autorizar_archivo(actor, archive.association_id, now)
        except (affiliation_policy.PermisoDenegado, affiliation_policy.NoEncontrado):
            continue
        assigned = affiliation_policy.ranchos_asignados(actor, archive.association_id, now)
        if assigned is not None and ranch_id not in assigned:
            continue
        authorized = True
        _, content = project_archive(archive, archive_permissions(actor, archive.association_id, now))
        related = archived_animal_resources(archive, content, animal_id) if animal_id else None
        for event in content['history']:
            if related is not None and (event['resource_type'].upper(), event['resource_id']) not in related:
                continue
            history[event['id']] = event
    if not authorized:
        raise NotFound()
    return list(history.values())


def _live_page(view, rows, grants, params, *, local_scope=None):
    allowed_types = [name for name, requirement in RESOURCE_PERMISSIONS.items() if requirement in grants]
    rows = rows.alias(audit_type=Upper('resource_type')).filter(audit_type__in=allowed_types)
    if params.get('resource_id') and not rows.exists():
        raise NotFound()
    if params.get('fecha_desde'):
        rows = rows.filter(recorded_at__date__gte=params['fecha_desde'])
    if params.get('fecha_hasta'):
        rows = rows.filter(recorded_at__date__lte=params['fecha_hasta'])
    sign = '' if params.get('ordering') == 'fecha_registro' else '-'
    rows = rows.select_related('actor').order_by(sign + 'recorded_at', sign + 'id')
    paginator = StrictPageNumberPagination()
    page = paginator.paginate_queryset(rows, view.request, view=view)
    sections = {section for section, permission in SECTION_PERMISSIONS.items() if (permission, section) in grants}
    records = []
    for event in page:
        # A grant on an individual resource permits its own fields even if another
        # resource uses a different grant for the same section.
        base_section = RESOURCE_PERMISSIONS[event.resource_type.upper()][1]
        record = project_event(event, sections | {base_section})
        if local_scope is not None and event.scope != local_scope:
            record = shared_event(event, record)
        elif event.actor_id and event.actor.nombre:
            record['actor_name'] = event.actor.nombre
        records.append(record)
    return paginator.get_paginated_response(records)


def _filter_archive(rows, params):
    result = []
    for row in rows:
        if params.get('resource_type') and row['resource_type'] != params['resource_type']:
            continue
        if params.get('resource_id') and row['resource_id'] != params['resource_id']:
            continue
        if params.get('tipo') and params['tipo'].upper() != row['action'] and params['tipo'] != row['resource_type']:
            continue
        recorded = date.fromisoformat(row['fecha_registro'][:10])
        if params.get('fecha_desde') and recorded < params['fecha_desde']:
            continue
        if params.get('fecha_hasta') and recorded > params['fecha_hasta']:
            continue
        result.append(row)
    return result


class AnimalHistoryView(DomainAPIView):
    filters = {key: (lambda value: value) for key in ("tipo", "fecha_desde", "fecha_hasta")}
    ordering = {"fecha_registro": "fecha_registro", "created_at": "fecha_registro"}

    def get(self, request, ranch_id, animal_id):
        params = _parse_query(request, {"tipo", "fecha_desde", "fecha_hasta"})
        try:
            stay = actor_stay(request.user, ranch_id, animal_id, PermissionCode.ANIMAL_READ, section='IDENTIFICATION')
        except (PermissionDenied, NotFound):
            return self.list_page(_filter_archive(_archive(request.user, ranch_id, animal_id), params))
        grants = _current_access(request.user, ranch_id)
        scope = f'ranch:{ranch_id}'
        match = Q(scope=scope) & animal_resources(ranch_id, animal_id)
        if stay.exit_date is not None and stay.status == 'CLOSED':
            match &= Q(effective_date__isnull=True) | Q(effective_date__lte=stay.exit_date)
        now = timezone.now()
        # El historial recibido por transferencia pertenece al expediente del
        # rancho receptor y no se propaga a sus afiliaciones institucionales.
        links = Vinculo.objects.filter(user=request.user, ranch_id=ranch_id, scope_type='RANCH',
                                  status='ACTIVE', valid_from__lte=now).filter(
            Q(valid_until__isnull=True) | Q(valid_until__gt=now)
        )
        direct = {permission for link in links for permission in effective_vinculo_permissions(link)}
        if PermissionCode.ANIMAL_READ in direct:
            match |= shared_history(stay, {grant for grant in grants if grant[0] in direct})
        rows = Auditoria.objects.filter(match)
        if params.get('tipo'):
            rows = rows.filter(action=params['tipo'].upper()) | rows.filter(resource_type__iexact=params['tipo'])
        return _live_page(self, rows, grants, params, local_scope=scope)


class RanchAuditEventsView(DomainAPIView):
    filters = {key: (lambda value: value) for key in ("resource_type", "resource_id", "fecha_desde", "fecha_hasta")}
    ordering = {"fecha_registro": "fecha_registro", "created_at": "fecha_registro"}

    def get(self, request, ranch_id, association_id=None):
        params = _parse_query(request, {"resource_type", "resource_id", "fecha_desde", "fecha_hasta"})
        grants = _current_access(request.user, ranch_id, association_id)
        if not grants:
            if association_id is not None:
                raise NotFound()
            return self.list_page(_filter_archive(_archive(request.user, ranch_id), params))
        rows = Auditoria.objects.filter(scope=f'ranch:{ranch_id}')
        if params.get('resource_type'):
            rows = rows.filter(resource_type__iexact=params['resource_type'])
        if params.get('resource_id'):
            rows = rows.filter(resource_id=params['resource_id'])
        return _live_page(self, rows, grants, params)
