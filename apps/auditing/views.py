from datetime import date, datetime, time
import re
import unicodedata
from uuid import UUID

from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from apps.accounts.access_policy import PermissionCode, PROFILE_CATALOG, ProfileCode, evaluate_access
from apps.accounts.sensitive_action_policy import Scope, ScopeKind
from apps.core.domain import DomainAPIView, require_access, actor_stay
from apps.core.models import Auditoria, Ranch, EstanciaAnimal, Vinculo
from apps.animals.projections import detail_visibility


from .history import RESOURCE_PERMISSIONS, SECTION_PERMISSIONS, project_event, animal_resources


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
    for key, maximum in (("page", 2147483647), ("page_size", 100)):
        if key in values and (not values[key].isascii() or not values[key].isdigit() or int(values[key]) < 1 or int(values[key]) > maximum):
            raise ValidationError({key: "Se requiere un entero positivo dentro del rango permitido."})
    if values.get("ordering") not in (None, "fecha_registro", "-fecha_registro"):
        raise ValidationError({"ordering": "El campo de orden no está permitido."})
    parsed.update({k: v for k, v in values.items() if k not in parsed})
    return parsed


def _event_date(event):
    return event.effective_time or (timezone.make_aware(datetime.combine(event.effective_date, time.min))
                                   if event.effective_date else event.recorded_at)


def _visible_sections(actor, ranch_id, event):
    visible = set()
    for section, permission in SECTION_PERMISSIONS.items():
        try:
            require_access(actor, ranch_id, permission, section=section)
            visible.add(section)
        except Exception as exc:
            if getattr(exc, 'status_code', None) not in (403, 404):
                raise
    return visible


def _project_event(actor, ranch_id, event):
    return project_event(event, _visible_sections(actor, ranch_id, event))


def _current_or_frozen_read(actor, ranch_id, animal_id=None):
    try:
        if animal_id:
            actor_stay(actor, ranch_id, animal_id, PermissionCode.ANIMAL_READ, section='IDENTIFICATION')
        else:
            for section, permission in SECTION_PERMISSIONS.items():
                try:
                    require_access(actor, ranch_id, permission, section=section)
                    break
                except Exception as denied:
                    if getattr(denied, 'status_code', None) not in (403, 404):
                        raise
            else:
                raise NotFound()
        return 'current'
    except Exception as exc:
        if getattr(exc, 'status_code', None) not in (403, 404):
            raise
    # A revoked worker/vet never gains online history access. Only a current
    # institutional permission can read the materialized affiliation archive.
    from django.apps import apps
    try:
        Archive = apps.get_model('core', 'ArchivoAfiliacion')
    except LookupError:
        raise NotFound()
    archives = Archive.objects.filter(afiliacion__ranch_id=ranch_id).select_related('afiliacion')
    history, authorized = [], False
    for archive in archives:
        affiliation = archive.afiliacion
        decision = evaluate_access(actor, Scope(ScopeKind.RANCH, ranch_id),
            PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
            event_effective_at=archive.snapshot_at, section='IDENTIFICATION')
        if not decision.allowed:
            continue
        # The grant must belong to this archive's association, not another one.
        now = timezone.now()
        links = Vinculo.objects.filter(user=actor, association_id=affiliation.association_id,
            scope_type='ASSOCIATION', status='ACTIVE', valid_from__lte=now).filter(
                __import__('django.db.models', fromlist=['Q']).Q(valid_until__isnull=True)
                | __import__('django.db.models', fromlist=['Q']).Q(valid_until__gt=now))
        if not links.filter(permissions__contains=[PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE.value]).exists():
            continue
        authorized = True
        for event in archive.content.get('history', []):
            section = RESOURCE_PERMISSIONS.get(event.get('resource_type', '').upper(), (None, None))[1]
            if section not in archive.sections:
                continue
            if animal_id and event.get('resource_id') != str(animal_id):
                continue
            history.append(event)
    if not authorized:
        raise NotFound()
    return history


def _event_in_actor_window(actor, ranch_id, event, access_mode):
    permission, section = RESOURCE_PERMISSIONS.get(event.resource_type.upper(), (None, None))
    if permission is None:
        return False
    try:
        require_access(actor, ranch_id, permission, section=section)
        return True
    except Exception as exc:
        if getattr(exc, 'status_code', None) not in (403, 404):
            raise
        return False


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
        access_mode = _current_or_frozen_read(request.user, ranch_id, animal_id)
        if isinstance(access_mode, list):
            return self.list_page(_filter_archive(access_mode, params))
        stay = EstanciaAnimal.objects.filter(ranch_id=ranch_id, animal_id=animal_id).exclude(status="ANNULLED").first()
        if stay is None:
            raise NotFound()
        rows = Auditoria.objects.filter(scope=f"ranch:{ranch_id}").filter(animal_resources(ranch_id, animal_id))
        if params.get("tipo"):
            rows = rows.filter(action=params["tipo"].upper()) | rows.filter(resource_type=params["tipo"])
        if params.get("fecha_desde"):
            rows = rows.filter(recorded_at__date__gte=params["fecha_desde"])
        if params.get("fecha_hasta"):
            rows = rows.filter(recorded_at__date__lte=params["fecha_hasta"])
        result = [_project_event(request.user, ranch_id, row) for row in rows.select_related("actor").order_by("recorded_at", "id")
                  if _event_in_actor_window(request.user, ranch_id, row, access_mode)]
        return self.list_page(result)


class RanchAuditEventsView(DomainAPIView):
    filters = {key: (lambda value: value) for key in ("resource_type", "resource_id", "fecha_desde", "fecha_hasta")}
    ordering = {"fecha_registro": "fecha_registro", "created_at": "fecha_registro"}

    def get(self, request, ranch_id):
        params = _parse_query(request, {"resource_type", "resource_id", "fecha_desde", "fecha_hasta"})
        # RANCH_READ is the bounded business permission; audit is not a separate grant.
        access_mode = _current_or_frozen_read(request.user, ranch_id)
        if isinstance(access_mode, list):
            return self.list_page(_filter_archive(access_mode, params))
        if not Ranch.objects.filter(pk=ranch_id).exists():
            raise NotFound()
        rows = Auditoria.objects.filter(scope=f"ranch:{ranch_id}")
        if params.get("resource_type"):
            rows = rows.filter(resource_type=params["resource_type"])
        if params.get("resource_id"):
            try:
                UUID(params["resource_id"])
            except ValueError as exc:
                raise ValidationError({"resource_id": "Se requiere un UUID válido."}) from exc
            rows = rows.filter(resource_id=params["resource_id"])
            if not rows.exists():
                raise NotFound()
        if params.get("fecha_desde"):
            rows = rows.filter(recorded_at__date__gte=params["fecha_desde"])
        if params.get("fecha_hasta"):
            rows = rows.filter(recorded_at__date__lte=params["fecha_hasta"])
        result = [_project_event(request.user, ranch_id, row) for row in rows.select_related("actor").order_by("recorded_at", "id")
                  if _event_in_actor_window(request.user, ranch_id, row, access_mode)]
        return self.list_page(result)
