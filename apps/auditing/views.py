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


SECTION_PERMISSIONS = {
    "HEALTH": PermissionCode.HEALTH_READ,
    "REPRODUCTION": PermissionCode.REPRODUCTION_READ,
    "FINANCE": PermissionCode.FINANCE_READ,
    "NUTRITION": PermissionCode.NUTRITION_READ,
    "FILIATION": PermissionCode.ANIMAL_READ,
    "IDENTIFICATION": PermissionCode.ANIMAL_READ,
}

RESOURCE_PERMISSIONS = {
    "ANIMAL": (PermissionCode.ANIMAL_READ, "IDENTIFICATION"),
    "ANIMALFACT": (PermissionCode.ANIMAL_READ, "INVENTORY"),
    "FOLIOESTANCIA": (PermissionCode.ANIMAL_READ, "IDENTIFICATION"),
    "PARTO": (PermissionCode.REPRODUCTION_READ, "REPRODUCTION"),
    "GESTACION": (PermissionCode.REPRODUCTION_READ, "REPRODUCTION"),
    "REPRODUCTIVEASSESSMENT": (PermissionCode.REPRODUCTION_READ, "REPRODUCTION"),
    "PARENTAGE": (PermissionCode.ANIMAL_READ, "FILIATION"),
    "HEALTHAPPLICATION": (PermissionCode.HEALTH_READ, "HEALTH"),
    "WITHDRAWALALERT": (PermissionCode.HEALTH_READ, "HEALTH"),
    "FINANCIALENTRY": (PermissionCode.FINANCE_READ, "FINANCE"),
    "FORMULAVERSION": (PermissionCode.NUTRITION_READ, "NUTRITION"),
}

FIELD_SECTIONS = {
    "HEALTH": "HEALTH", "TREATMENT": "HEALTH", "WITHDRAWAL": "HEALTH", "SANIDAD": "HEALTH",
    "HEALTHRESULT": "HEALTH", "CLINICAL": "HEALTH",
    "REPRODUCTIVEASSESSMENT": "REPRODUCTION", "PREGNANCY": "REPRODUCTION", "GESTATION": "REPRODUCTION",
    "BIRTH": "REPRODUCTION", "PARENTAGE": "REPRODUCTION", "FILIATION": "REPRODUCTION",
    "FINANCE": "FINANCE", "FINANCIALENTRY": "FINANCE", "PAYMENT": "FINANCE",
    "NUTRITION": "NUTRITION", "FORMULA": "NUTRITION",
}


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
    visible = {"IDENTIFICATION", "INVENTORY", "BIRTHS", "FILIATION", "PROCEDURES"}
    for section, permission in SECTION_PERMISSIONS.items():
        if section in ("IDENTIFICATION", "FILIATION"):
            continue
        try:
            require_access(actor, ranch_id, permission, section=section)
            visible.add(section)
        except Exception as exc:
            if getattr(exc, "status_code", None) not in (403, 404):
                raise
    # Association members may read only the frozen shared sections and only before exit.
    decision = evaluate_access(
        actor, Scope(ScopeKind.RANCH, ranch_id), PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
        event_effective_at=_event_date(event), section="IDENTIFICATION",
    )
    if decision.allowed:
        for section in ("HEALTH", "REPRODUCTION", "FINANCE", "NUTRITION", "FILIATION"):
            archived = evaluate_access(
                actor, Scope(ScopeKind.RANCH, ranch_id), PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
                event_effective_at=_event_date(event), section=section,
            )
            if archived.allowed:
                visible.add(section)
    historical_link = Vinculo.objects.filter(
        user=actor, ranch_id=ranch_id, scope_type="RANCH", status="REVOKED",
        valid_until__gte=_event_date(event),
    ).order_by("-valid_until").first()
    if historical_link:
        profile = PROFILE_CATALOG.get(historical_link.profile_version, {}).get(historical_link.profile)
        effective = set(historical_link.permissions or [])
        if profile:
            for section, permission in SECTION_PERMISSIONS.items():
                if permission in profile.max_permissions and permission.value in effective:
                    visible.add(section)
    return visible


def _field_section(event, field):
    key = re.sub(r"[^A-Z0-9]", "", unicodedata.normalize("NFKD", f"{event.resource_type}_{field}").encode("ascii", "ignore").decode().upper())
    for token, section in FIELD_SECTIONS.items():
        if token in key:
            return section
    return None


def _project_event(actor, ranch_id, event):
    visible = _visible_sections(actor, ranch_id, event)
    changes = []
    for change in event.changes:
        field = change.get("field", "")
        section = _field_section(event, field)
        if section and section not in visible:
            continue
        if change.get("redacted") == "SENSITIVE":
            continue
        changes.append(change)
    actor_public_id = str(event.actor.public_id) if event.actor_id and getattr(event.actor, "public_id", None) else None
    return {
        "id": str(event.pk), "resource_type": event.resource_type, "resource_id": str(event.resource_id),
        "action": event.action, "actor_type": event.actor_type, "actor_id": actor_public_id,
        "fecha_efectiva": event.effective_time.isoformat() if event.effective_time else (event.effective_date.isoformat() if event.effective_date else None),
        "fecha_registro": event.recorded_at.isoformat(), "motivo": event.reason, "changes": changes,
    }


def _current_or_frozen_read(actor, ranch_id, animal_id=None):
    try:
        if animal_id:
            actor_stay(actor, ranch_id, animal_id, PermissionCode.ANIMAL_READ, section="IDENTIFICATION")
        else:
            require_access(actor, ranch_id, PermissionCode.RANCH_READ)
        return "current"
    except Exception as exc:
        if getattr(exc, "status_code", None) not in (403, 404):
            raise
    # A revoked ranch link grants a frozen window only for fields its recorded
    # profile and explicit grant allowed at the event time.
    link = Vinculo.objects.filter(user=actor, ranch_id=ranch_id, scope_type="RANCH", status="REVOKED").order_by("-valid_until").first()
    if link and PermissionCode.ANIMAL_READ.value in (link.permissions or []):
        return "revoked"
    archive_grant = PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE.value
    if Vinculo.objects.filter(
        user=actor, scope_type="ASSOCIATION", status="ACTIVE", valid_from__lte=timezone.now(),
        permissions__contains=[archive_grant], association__afiliaciones__ranch_id=ranch_id,
        association__afiliaciones__status="ENDED",
    ).exists():
        return "association_archive"
    raise NotFound()


def _event_in_actor_window(actor, ranch_id, event, access_mode):
    at = _event_date(event)
    resource_permission = RESOURCE_PERMISSIONS.get(event.resource_type.upper())
    if resource_permission is None:
        return False
    permission, section = resource_permission
    if access_mode == "current":
        try:
            require_access(actor, ranch_id, permission, section=section)
            return True
        except Exception as exc:
            return False if getattr(exc, "status_code", None) in (403, 404) else (_raise(exc))
    link = Vinculo.objects.filter(user=actor, ranch_id=ranch_id, scope_type="RANCH", status="REVOKED", valid_until__gte=at).order_by("-valid_until").first()
    if link:
        profile = PROFILE_CATALOG.get(link.profile_version, {}).get(link.profile)
        return bool(profile and permission in profile.max_permissions and permission.value in (link.permissions or []))
    # Association archive access uses the policy's historical affiliation window
    # and its shared-section list.
    return evaluate_access(actor, Scope(ScopeKind.RANCH, ranch_id), PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
                           event_effective_at=at, section=section).allowed


def _raise(exc):
    raise exc


class AnimalHistoryView(DomainAPIView):
    filters = {key: (lambda value: value) for key in ("tipo", "fecha_desde", "fecha_hasta")}
    ordering = {"fecha_registro": "fecha_registro", "created_at": "fecha_registro"}

    def get(self, request, ranch_id, animal_id):
        params = _parse_query(request, {"tipo", "fecha_desde", "fecha_hasta"})
        access_mode = _current_or_frozen_read(request.user, ranch_id, animal_id)
        stay = EstanciaAnimal.objects.filter(ranch_id=ranch_id, animal_id=animal_id).exclude(status="ANNULLED").first()
        if stay is None:
            raise NotFound()
        rows = Auditoria.objects.filter(scope=f"ranch:{ranch_id}", resource_id=animal_id)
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
