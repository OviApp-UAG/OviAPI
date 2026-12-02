"""API-009 versioned profile and linkage access policy.

This module is a server-side policy adapter. It resolves live Django records;
it never treats staff/superuser flags as business authorization.
"""

from dataclasses import dataclass
from datetime import timedelta
from enum import Enum
from typing import Protocol, Iterable, Mapping, Any
from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .sensitive_action_policy import (
    ActingSession,
    ActingSessionState,
    Scope,
    ScopeKind,
)


class ProfileCode(str, Enum):
    OWNER = "OWNER"
    WORKER = "WORKER"
    PRIVATE_VET = "PRIVATE_VET"
    ASSOCIATION_ADMIN = "ASSOCIATION_ADMIN"
    EVALUATOR_TECH = "EVALUATOR_TECH"
    ASSOCIATION_VET = "ASSOCIATION_VET"


class PermissionCode(str, Enum):
    RANCH_READ = "ranch.read"
    RANCH_MANAGE = "ranch.manage"
    VINCULO_READ = "vinculo.read"
    VINCULO_MANAGE_WORKERS = "vinculo.manage_workers"
    VINCULO_MANAGE_VETS = "vinculo.manage_vets"
    VINCULO_INVITE_CO_OWNER = "vinculo.invite_co_owner"
    VINCULO_REVOKE_CO_OWNER = "vinculo.revoke_co_owner"
    VINCULO_MANAGE_INSTITUTIONAL_MEMBERS = "vinculo.manage_institutional_members"
    ANIMAL_READ = "animal.read"
    ANIMAL_CAPTURE = "animal.capture"
    ANIMAL_EDIT_DIRECT = "animal.edit_direct"
    MEASUREMENT_READ = "measurement.read"
    MEASUREMENT_CAPTURE = "measurement.capture"
    BIRTH_READ = "birth.read"
    BIRTH_CAPTURE = "birth.capture"
    BIRTH_ATTACH_EVIDENCE = "birth.attach_evidence"
    HEALTH_READ = "health.read"
    HEALTH_CAPTURE = "health.capture"
    HEALTH_VALIDATE_CLINICAL = "health.validate_clinical"
    ISOLATION_READ = "isolation.read"
    ISOLATION_CAPTURE = "isolation.capture"
    REPRODUCTION_READ = "reproduction.read"
    REPRODUCTION_CAPTURE_EVENT = "reproduction.capture_event"
    REPRODUCTION_VALIDATE_APTITUDE = "reproduction.validate_aptitude"
    NUTRITION_READ = "nutrition.read"
    NUTRITION_MANAGE_DRAFT = "nutrition.manage_draft"
    NUTRITION_VALIDATE = "nutrition.validate"
    FINANCE_READ = "finance.read"
    FINANCE_VIEW = "finance.view"
    FINANCE_CAPTURE = "finance.capture"
    FINANCE_AUTHORIZE = "finance.authorize"
    FINANCE_CLOSE = "finance.close"
    MORTALITY_CAPTURE = "mortality.capture"
    MORTALITY_ANNUL_DIRECT = "mortality.annul_direct"
    MOVEMENT_READ = "movement.read"
    MOVEMENT_DRAFT = "movement.draft"
    MOVEMENT_CONFIRM = "movement.confirm"
    MOVEMENT_ACCEPT = "movement.accept"
    AFFILIATION_REQUEST = "affiliation.request"
    AFFILIATION_REQUEST_WITHDRAWAL = "affiliation.request_withdrawal"
    AFFILIATION_RESOLVE = "affiliation.resolve"
    AFFILIATION_READ_SHARED = "affiliation.read_shared"
    AFFILIATION_READ_FROZEN_ARCHIVE = "affiliation.read_frozen_archive"
    CORRECTION_REQUEST = "correction.request"
    CORRECTION_RESOLVE = "correction.resolve"
    EXPORT_READ_ALLOWED = "export.read_allowed"
    EXPORT_EXECUTE = "export.execute"
    DATA_IMPORT = "data.import"


@dataclass(frozen=True)
class ProfileVersion:
    version: str
    max_permissions: frozenset[PermissionCode]
    requires_professional_accreditation: bool = False


# Catalogs are immutable by convention and runtime: nested permissions are frozen.
PROFILE_CATALOG: Mapping[str, Mapping[str, ProfileVersion]] = {
    "1.0": {
        "OWNER": ProfileVersion("1.0", frozenset({
            PermissionCode.RANCH_READ, PermissionCode.RANCH_MANAGE,
            PermissionCode.VINCULO_READ, PermissionCode.VINCULO_MANAGE_WORKERS,
            PermissionCode.VINCULO_MANAGE_VETS, PermissionCode.VINCULO_INVITE_CO_OWNER,
            PermissionCode.VINCULO_REVOKE_CO_OWNER,
            PermissionCode.ANIMAL_READ, PermissionCode.ANIMAL_CAPTURE,
            PermissionCode.ANIMAL_EDIT_DIRECT, PermissionCode.MEASUREMENT_READ,
            PermissionCode.MEASUREMENT_CAPTURE, PermissionCode.BIRTH_READ,
            PermissionCode.BIRTH_CAPTURE, PermissionCode.BIRTH_ATTACH_EVIDENCE,
            PermissionCode.HEALTH_READ, PermissionCode.HEALTH_CAPTURE,
            PermissionCode.ISOLATION_READ, PermissionCode.ISOLATION_CAPTURE,
            PermissionCode.REPRODUCTION_READ, PermissionCode.REPRODUCTION_CAPTURE_EVENT,
            PermissionCode.NUTRITION_READ, PermissionCode.NUTRITION_MANAGE_DRAFT,
            PermissionCode.FINANCE_READ, PermissionCode.FINANCE_VIEW, PermissionCode.FINANCE_CAPTURE,
            PermissionCode.FINANCE_AUTHORIZE,
            PermissionCode.FINANCE_CLOSE,
            PermissionCode.MORTALITY_CAPTURE, PermissionCode.MORTALITY_ANNUL_DIRECT,
            PermissionCode.MOVEMENT_READ, PermissionCode.MOVEMENT_DRAFT,
            PermissionCode.MOVEMENT_CONFIRM, PermissionCode.MOVEMENT_ACCEPT,
            PermissionCode.AFFILIATION_REQUEST, PermissionCode.AFFILIATION_REQUEST_WITHDRAWAL,
            PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
            PermissionCode.CORRECTION_REQUEST, PermissionCode.CORRECTION_RESOLVE,
            PermissionCode.EXPORT_READ_ALLOWED,
            PermissionCode.EXPORT_EXECUTE,
            PermissionCode.DATA_IMPORT,
        }), False),
        "WORKER": ProfileVersion("1.0", frozenset({
            PermissionCode.RANCH_READ, PermissionCode.ANIMAL_READ,
            PermissionCode.ANIMAL_CAPTURE, PermissionCode.MEASUREMENT_READ,
            PermissionCode.MEASUREMENT_CAPTURE, PermissionCode.BIRTH_READ,
            PermissionCode.BIRTH_CAPTURE, PermissionCode.BIRTH_ATTACH_EVIDENCE,
            PermissionCode.HEALTH_READ, PermissionCode.HEALTH_CAPTURE,
            PermissionCode.ISOLATION_READ, PermissionCode.ISOLATION_CAPTURE,
            PermissionCode.REPRODUCTION_READ, PermissionCode.REPRODUCTION_CAPTURE_EVENT,
            PermissionCode.NUTRITION_READ, PermissionCode.NUTRITION_MANAGE_DRAFT,
            PermissionCode.MORTALITY_CAPTURE, PermissionCode.MOVEMENT_READ,
            PermissionCode.MOVEMENT_DRAFT,
            PermissionCode.DATA_IMPORT,
        }), False),
        "PRIVATE_VET": ProfileVersion("1.0", frozenset({
            PermissionCode.RANCH_READ, PermissionCode.ANIMAL_READ,
            PermissionCode.HEALTH_READ, PermissionCode.HEALTH_CAPTURE,
            PermissionCode.HEALTH_VALIDATE_CLINICAL, PermissionCode.ISOLATION_READ,
            PermissionCode.ISOLATION_CAPTURE, PermissionCode.REPRODUCTION_READ,
            PermissionCode.REPRODUCTION_CAPTURE_EVENT,
            PermissionCode.REPRODUCTION_VALIDATE_APTITUDE,
            PermissionCode.NUTRITION_READ, PermissionCode.NUTRITION_VALIDATE,
            PermissionCode.MEASUREMENT_READ, PermissionCode.MEASUREMENT_CAPTURE,
        }), True),
        "ASSOCIATION_ADMIN": ProfileVersion("1.0", frozenset({
            PermissionCode.VINCULO_READ, PermissionCode.VINCULO_MANAGE_INSTITUTIONAL_MEMBERS,
            PermissionCode.AFFILIATION_REQUEST, PermissionCode.AFFILIATION_REQUEST_WITHDRAWAL,
            PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
            PermissionCode.AFFILIATION_RESOLVE, PermissionCode.AFFILIATION_READ_SHARED,
            PermissionCode.CORRECTION_REQUEST, PermissionCode.CORRECTION_RESOLVE,
            PermissionCode.EXPORT_READ_ALLOWED,
        }), False),
        "EVALUATOR_TECH": ProfileVersion("1.0", frozenset({
            PermissionCode.RANCH_READ, PermissionCode.ANIMAL_READ,
            PermissionCode.MEASUREMENT_READ, PermissionCode.BIRTH_READ,
            PermissionCode.HEALTH_READ, PermissionCode.REPRODUCTION_READ,
            PermissionCode.REPRODUCTION_VALIDATE_APTITUDE,
            PermissionCode.AFFILIATION_READ_SHARED, PermissionCode.EXPORT_READ_ALLOWED,
        }), True),
        "ASSOCIATION_VET": ProfileVersion("1.0", frozenset({
            PermissionCode.RANCH_READ, PermissionCode.ANIMAL_READ,
            PermissionCode.HEALTH_READ, PermissionCode.HEALTH_CAPTURE,
            PermissionCode.HEALTH_VALIDATE_CLINICAL, PermissionCode.ISOLATION_READ,
            PermissionCode.ISOLATION_CAPTURE, PermissionCode.REPRODUCTION_READ,
            PermissionCode.REPRODUCTION_CAPTURE_EVENT,
            PermissionCode.REPRODUCTION_VALIDATE_APTITUDE,
            PermissionCode.AFFILIATION_READ_SHARED,
        }), True),
    }
}

# Version 1.1 adds review authority only with an explicit individual grant.
# Institutional technicians never acquire clinical validation by their profile.
PROFILE_CATALOG['1.1'] = {
    code: ProfileVersion('1.1', definition.max_permissions, definition.requires_professional_accreditation)
    for code, definition in PROFILE_CATALOG['1.0'].items()
}
_technical_permissions = PROFILE_CATALOG['1.0']['EVALUATOR_TECH'].max_permissions - {
    PermissionCode.REPRODUCTION_VALIDATE_APTITUDE,
}
PROFILE_CATALOG['1.1']['WORKER'] = ProfileVersion('1.1', PROFILE_CATALOG['1.0']['WORKER'].max_permissions | {
    PermissionCode.ANIMAL_EDIT_DIRECT, PermissionCode.CORRECTION_REQUEST,
}, False)
PROFILE_CATALOG['1.0']['EVALUATOR_TECH'] = ProfileVersion('1.0', frozenset(_technical_permissions), True)
PROFILE_CATALOG['1.1']['EVALUATOR_TECH'] = ProfileVersion('1.1', frozenset(_technical_permissions | {
    PermissionCode.AFFILIATION_RESOLVE, PermissionCode.CORRECTION_RESOLVE,
    PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
}), True)
_administrative_permissions = PROFILE_CATALOG['1.0']['ASSOCIATION_ADMIN'].max_permissions
PROFILE_CATALOG['1.1']['ASSOCIATION_ADMIN'] = ProfileVersion('1.1', _administrative_permissions | {
    PermissionCode.RANCH_READ, PermissionCode.ANIMAL_READ, PermissionCode.BIRTH_READ,
    PermissionCode.HEALTH_READ, PermissionCode.FINANCE_READ, PermissionCode.FINANCE_VIEW,
}, False)

_OPTIONAL_SHARED_PERMISSIONS = {
    PermissionCode.FINANCE_VIEW: 'FINANCE',
    PermissionCode.FINANCE_READ: 'FINANCE',
    PermissionCode.HEALTH_READ: 'HEALTH',
}


# Restricted/amplified examples demonstrate versioned ceilings; 1.1 never grants
# by itself because vinculo.permissions remains a separate mandatory grant set.

@dataclass(frozen=True)
class AccessDecision:
    allowed: bool
    http_status: int
    error_code: str | None
    reason: str
    effective_permissions: frozenset[PermissionCode]
    access_revision: int | None
    requires_review: bool


@dataclass(frozen=True)
class OfflineCaptureContext:
    captured_at: Any
    estimated_server_time: Any
    clock_uncertainty: timedelta
    access_revision: int


class AccreditationReader(Protocol):
    def is_verified(self, actor: Any, scope: Scope) -> bool:
        ...


class AuditWriter(Protocol):
    def write(self, **kwargs: Any) -> Any:
        ...


class DefaultAuditWriter:
    def write(
        self,
        *,
        scope_type: str,
        ranch_id: int | None,
        association_id: int | None,
        target_vinculo: Any,
        action: str,
        actor: Any,
        reason: str,
        antes: dict[str, Any],
        despues: dict[str, Any],
        before_version: int,
        after_version: int,
    ) -> Any:
        from apps.auditing.services import (
            ambito_asociacion,
            ambito_rancho,
            recurso_de,
            registrar_auditoria,
        )

        if scope_type == "RANCH":
            ambito = ambito_rancho(ranch_id)
        elif scope_type == "ASSOCIATION":
            ambito = ambito_asociacion(association_id)
        else:
            raise ValueError(f"Unsupported vinculo scope: {scope_type}")

        return registrar_auditoria(
            ambito=ambito,
            recurso=recurso_de(target_vinculo),
            accion=action,
            actor=actor,
            motivo=reason,
            antes=antes,
            despues=despues,
            version_antes=before_version,
            version_despues=after_version,
        )


def _now(now):
    return timezone.now() if now is None else now


def _profile_for(profile_code: str, profile_version: str, catalog):
    if catalog is None:
        catalog = PROFILE_CATALOG
    if not isinstance(catalog, Mapping):
        return None

    # Supported shape: {PROFILE: {VERSION: ProfileVersion, ...}}
    profile_entry = catalog.get(profile_code)
    if isinstance(profile_entry, Mapping):
        profile = profile_entry.get(profile_version) or profile_entry.get("1.0")
        return profile if isinstance(profile, ProfileVersion) else None
    if isinstance(profile_entry, ProfileVersion):
        return profile_entry

    # Supported injected shape: {VERSION: {PROFILE: ProfileVersion, ...}}
    version_entry = catalog.get(profile_version)
    if not isinstance(version_entry, Mapping):
        version_entry = catalog.get("1.0")
    if isinstance(version_entry, Mapping):
        profile = version_entry.get(profile_code)
        return profile if isinstance(profile, ProfileVersion) else None
    return None


def _catalog_profile(profile_code: str, profile_version: str, catalog):
    if catalog is None:
        catalog = PROFILE_CATALOG
    return _profile_for(profile_code, profile_version, catalog)


def effective_vinculo_permissions(vinculo, catalog=None):
    profile = _catalog_profile(vinculo.profile, getattr(vinculo, "profile_version", "1.0"), catalog)
    return _effective_profile_permissions(profile, getattr(vinculo, "permissions", None))


def _effective_profile_permissions(profile, permissions):
    if profile is None or not isinstance(permissions, list):
        return frozenset()
    if any(not isinstance(value, str) for value in permissions):
        return frozenset()
    return frozenset(permission for permission in profile.max_permissions if permission.value in permissions)


def vinculo_is_active(vinculo, now):
    if vinculo is None or getattr(vinculo, "status", None) != "ACTIVE":
        return False
    valid_from = getattr(vinculo, "valid_from", None)
    valid_until = getattr(vinculo, "valid_until", None)
    return (valid_from is None or valid_from <= now) and (valid_until is None or valid_until > now)


def _decision(allowed, status, code, reason, effective=frozenset(), revision=None, review=False):
    return AccessDecision(allowed, status, code, reason, frozenset(effective), revision, review)


def _offline_time_interval(offline_capture: OfflineCaptureContext):
    uncertainty = max(offline_capture.clock_uncertainty or timedelta(0), timedelta(0))
    estimates = [
        timestamp
        for timestamp in (offline_capture.estimated_server_time, offline_capture.captured_at)
        if timestamp is not None
    ]
    if not estimates:
        return None
    return min(estimates) - uncertainty, max(estimates) + uncertainty


def evaluate_access(
    actor,
    scope: Scope,
    permission: PermissionCode,
    *,
    session: ActingSession | None = None,
    event_effective_at=None,
    section=None,
    requester_id=None,
    target_vinculo_id=None,
    delegated_ranch_ids=None,
    required_profile: ProfileCode | None = None,
    offline_capture: OfflineCaptureContext | None = None,
    accreditation_reader: AccreditationReader | None = None,
    catalog=None,
    now=None,
    institutional_association_id=None,
):
    now = _now(now)
    offline_interval = (
        _offline_time_interval(offline_capture)
        if isinstance(offline_capture, OfflineCaptureContext)
        else None
    )
    actor_ids = {actor.id}
    if getattr(actor, "public_id", None) is not None:
        actor_ids.add(actor.public_id)
    if session is not None and (
        session.state is not ActingSessionState.ACTIVE
        or session.identity.account_id not in actor_ids
    ):
        return _decision(False, 401, "AUTHENTICATION_REQUIRED", "session_unavailable")
    if not getattr(actor, "is_active", False) or getattr(actor, "status", "ACTIVE") != "ACTIVE":
        return _decision(False, 401, "AUTHENTICATION_REQUIRED", "inactive_account")

    from apps.core.models import Vinculo, Afiliacion

    archive_requested = permission in (
        PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE,
        PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE.value,
    )

    def afiliaciones_para(ranch_id, association_id=None, event_at=None):
        afiliaciones = Afiliacion.objects.filter(ranch_id=ranch_id)
        if association_id is not None:
            afiliaciones = afiliaciones.filter(association_id=association_id)
        activa = afiliaciones.filter(
            status__in=("ACTIVE", "WITHDRAWAL_PENDING"), active_from__lte=now,
        ).filter(
            Q(withdrawal_due_at__isnull=True) | Q(withdrawal_due_at__gt=now),
        ).first()
        historica = afiliaciones.filter(
            status="ENDED",
            ended_at__isnull=False,
        )
        if event_at is None:
            historica = historica.none()
        else:
            historica = historica.filter(
                ended_at__gte=event_at,
            ).filter(
                Q(active_from__isnull=True) | Q(active_from__lte=event_at),
            )
        return activa, historica.order_by("-ended_at", "pk").first()

    if scope.kind is ScopeKind.RANCH:
        direct_vinculos = Vinculo.objects.filter(user=actor, scope_type="RANCH", ranch_id=scope.id)
        if institutional_association_id is not None:
            direct_vinculos = direct_vinculos.none()
        vinculo = None
        for candidate in direct_vinculos:
            if offline_interval is not None:
                interval_start, interval_end = offline_interval
                starts_after_valid_from = (
                    candidate.valid_from is None or interval_end >= candidate.valid_from
                )
                overlaps_validity_window = (
                    candidate.valid_until is None
                    or interval_start <= candidate.valid_until
                    or candidate.status == "REVOKED"
                )
                if starts_after_valid_from and overlaps_validity_window:
                    vinculo = candidate
                    break
            elif vinculo_is_active(candidate, now):
                vinculo = candidate
                break

        afiliacion = None
        if vinculo is None:
            institutional_links = Vinculo.objects.filter(
                user=actor, scope_type="ASSOCIATION", status="ACTIVE", association__status="ACTIVE",
            )
            if institutional_association_id is not None:
                institutional_links = institutional_links.filter(association_id=institutional_association_id)
            institutional = [
                candidate for candidate in institutional_links.order_by("pk")
                if offline_capture is not None or vinculo_is_active(candidate, now)
            ]
            if archive_requested and event_effective_at is not None:
                for candidate in institutional:
                    _, historical_affiliation = afiliaciones_para(
                        scope.id,
                        candidate.association_id,
                        event_effective_at,
                    )
                    if historical_affiliation is not None:
                        vinculo = candidate
                        afiliacion = historical_affiliation
                        break

            if vinculo is None and not archive_requested:
                for candidate in institutional:
                    active_affiliation, _ = afiliaciones_para(scope.id, candidate.association_id)
                    if active_affiliation is not None:
                        vinculo = candidate
                        afiliacion = active_affiliation
                        break

            if vinculo is None and not archive_requested:
                has_ended_affiliation = any(
                    Afiliacion.objects.filter(
                        ranch_id=scope.id,
                        association_id=candidate.association_id,
                        status="ENDED",
                    ).exists()
                    for candidate in institutional
                )
                if has_ended_affiliation:
                    return _decision(False, 403, "PERMISSION_DENIED", "affiliation_ended")
    elif scope.kind is ScopeKind.ASSOCIATION:
        association_statuses = ("ACTIVE", "SUSPENDED") if permission is PermissionCode.AFFILIATION_RESOLVE else ("ACTIVE",)
        vinculos = Vinculo.objects.filter(user=actor, scope_type="ASSOCIATION", association_id=scope.id,
                                          association__status__in=association_statuses)
        vinculo = next((v for v in vinculos if vinculo_is_active(v, now)), None)
        afiliacion = None
    else:
        vinculo = None
        afiliacion = None

    if vinculo is None:
        return _decision(False, 404, "NOT_FOUND", "active_vinculo_not_found", revision=None)

    profile = _catalog_profile(vinculo.profile, getattr(vinculo, "profile_version", "1.0"), catalog)
    if profile is None:
        return _decision(False, 403, "PERMISSION_DENIED", "unknown_profile", revision=vinculo.access_revision)

    if required_profile is not None and vinculo.profile != required_profile.value:
        return _decision(False, 403, "PERMISSION_DENIED", "profile_not_allowed", revision=vinculo.access_revision)

    effective = _effective_profile_permissions(profile, getattr(vinculo, "permissions", None))
    if not isinstance(permission, PermissionCode):
        try:
            permission = PermissionCode(permission)
        except ValueError:
            return _decision(False, 403, "PERMISSION_DENIED", "unknown_permission", effective, vinculo.access_revision)

    if permission not in effective:
        return _decision(False, 403, "PERMISSION_DENIED", "permission_not_granted", effective, vinculo.access_revision)

    if profile.requires_professional_accreditation:
        verified = accreditation_reader is not None and accreditation_reader.is_verified(actor, scope)
        if not verified:
            return _decision(False, 403, "PERMISSION_DENIED", "professional_accreditation_required", effective, vinculo.access_revision)

    ranch_id = scope.id if scope.kind is ScopeKind.RANCH else None
    afiliacion_activa = None
    afiliacion_historica = None
    if scope.kind is ScopeKind.RANCH:
        event_at = event_effective_at if archive_requested else None
        if vinculo.profile == ProfileCode.ASSOCIATION_VET.value:
            direct = next((
                candidate for candidate in Vinculo.objects.filter(
                    user=actor,
                    scope_type="RANCH",
                    ranch_id=ranch_id,
                    profile=ProfileCode.ASSOCIATION_VET.value,
                    status="ACTIVE",
                ) if vinculo_is_active(candidate, now)
            ), None)
            if direct is None:
                return _decision(False, 404, "NOT_FOUND", "ranch_not_reachable", effective, vinculo.access_revision)

            veterinary_links = Vinculo.objects.filter(
                user=actor,
                scope_type="ASSOCIATION",
                profile=ProfileCode.ASSOCIATION_VET.value,
                status="ACTIVE",
                association__status="ACTIVE",
            )
            if institutional_association_id is not None:
                veterinary_links = veterinary_links.filter(association_id=institutional_association_id)
            institutional_candidates = [
                candidate for candidate in veterinary_links.order_by("pk")
                if vinculo_is_active(candidate, now)
                and candidate.delegated_ranches.filter(pk=ranch_id).exists()
            ]
            for candidate in institutional_candidates:
                active_affiliation, historical_affiliation = afiliaciones_para(
                    ranch_id,
                    candidate.association_id,
                    event_at,
                )
                if afiliacion_activa is None and active_affiliation is not None:
                    afiliacion_activa = active_affiliation
                if afiliacion_historica is None and historical_affiliation is not None:
                    afiliacion_historica = historical_affiliation
            if archive_requested:
                afiliacion = afiliacion_historica
            else:
                afiliacion = afiliacion_activa
            if afiliacion is None:
                ended_exists = any(
                    Afiliacion.objects.filter(
                        ranch_id=ranch_id,
                        association_id=candidate.association_id,
                        status="ENDED",
                    ).exists()
                    for candidate in institutional_candidates
                )
                if ended_exists and not archive_requested:
                    return _decision(False, 403, "PERMISSION_DENIED", "affiliation_ended", effective, vinculo.access_revision)
                return _decision(False, 404, "NOT_FOUND", "affiliation_not_active", effective, vinculo.access_revision)
        else:
            association_id = vinculo.association_id if vinculo.scope_type == "ASSOCIATION" else None
            afiliacion_activa, afiliacion_historica = afiliaciones_para(
                ranch_id,
                association_id,
                event_at,
            )
            afiliacion = afiliacion_historica if archive_requested else afiliacion_activa

        if archive_requested and afiliacion is None:
            return _decision(False, 404, "NOT_FOUND", "affiliation_ended", effective, vinculo.access_revision)

        if vinculo.profile == ProfileCode.EVALUATOR_TECH.value:
            delegated = set(vinculo.delegated_ranches.values_list('id', flat=True))
            if delegated_ranch_ids is not None:
                delegated &= set(delegated_ranch_ids)
            if ranch_id not in delegated:
                return _decision(False, 404, "NOT_FOUND", "ranch_not_delegated", effective, vinculo.access_revision)

        base_sections = {"IDENTIFICATION", "INVENTORY", "BIRTHS", "FILIATION", "PROCEDURES"}
        allowed_sections = base_sections
        if afiliacion is not None and afiliacion.status != "WITHDRAWAL_PENDING":
            allowed_sections |= set(afiliacion.shared_sections or [])

        if archive_requested:
            period_contains_event = (
                afiliacion is not None
                and afiliacion.status == "ENDED"
                and event_effective_at is not None
                and afiliacion.ended_at is not None
                and event_effective_at <= afiliacion.ended_at
                and (afiliacion.active_from is None or afiliacion.active_from <= event_effective_at)
            )
            if not period_contains_event or section not in allowed_sections:
                return _decision(False, 404, "NOT_FOUND", "affiliation_ended", effective, vinculo.access_revision)
            return _decision(True, 200, None, "frozen_archive_allowed", effective, vinculo.access_revision)

        if vinculo.scope_type == "ASSOCIATION" or vinculo.profile == ProfileCode.ASSOCIATION_VET.value:
            if afiliacion is None:
                return _decision(False, 404, "NOT_FOUND", "affiliation_not_active", effective, vinculo.access_revision)
            if afiliacion.status in ("ACTIVE", "WITHDRAWAL_PENDING"):
                required_sections = {section, _OPTIONAL_SHARED_PERMISSIONS.get(permission)} - {None}
                if not required_sections <= allowed_sections:
                    return _decision(False, 404, "NOT_FOUND", "section_not_shared", effective, vinculo.access_revision)

        if afiliacion is not None and afiliacion.status == "ENDED" and (
            vinculo.scope_type == "ASSOCIATION"
            or vinculo.profile == ProfileCode.ASSOCIATION_VET.value
        ):
            frozen_allowed = (
                permission == PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE
                and event_effective_at is not None
                and afiliacion.ended_at is not None
                and event_effective_at <= afiliacion.ended_at
                and section in allowed_sections
            )
            if frozen_allowed:
                return _decision(True, 200, None, "frozen_archive_allowed", effective, vinculo.access_revision)
            if permission == PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE:
                return _decision(False, 404, "NOT_FOUND", "affiliation_ended", effective, vinculo.access_revision)
            return _decision(False, 403, "PERMISSION_DENIED", "affiliation_ended", effective, vinculo.access_revision)

    if afiliacion_activa is not None:
        if event_effective_at is not None and afiliacion_activa.active_from is not None:
            if event_effective_at >= afiliacion_activa.active_from:
                if permission in (PermissionCode.ANIMAL_EDIT_DIRECT, PermissionCode.MORTALITY_ANNUL_DIRECT):
                    return _decision(False, 409, "STATE_CONFLICT", "correction_required", effective, vinculo.access_revision)

    if requester_id is not None and requester_id == actor.id:
        if permission in (PermissionCode.CORRECTION_RESOLVE, PermissionCode.AFFILIATION_RESOLVE):
            return _decision(False, 403, "PERMISSION_DENIED", "self_resolution", effective, vinculo.access_revision)

    if isinstance(offline_capture, OfflineCaptureContext):
        valid_from = getattr(vinculo, "valid_from", None)
        valid_until = getattr(vinculo, "valid_until", None)
        uncertainty = max(offline_capture.clock_uncertainty or timedelta(0), timedelta(0))

        if offline_interval is None:
            lower = upper = None
        else:
            lower, upper = offline_interval

        review = uncertainty > timedelta(minutes=5) or offline_interval is None
        if valid_from is not None and upper is not None:
            if upper < valid_from:
                return _decision(False, 403, "PERMISSION_DENIED", "offline_before_valid_from", effective, vinculo.access_revision)
            if lower <= valid_from <= upper:
                review = True

        if valid_until is not None and lower is not None:
            # Classify the entire server-referenced uncertainty interval before
            # deciding whether an offline capture is before or after revocation.
            if lower <= valid_until <= upper:
                review = True
                return _decision(True, 200, None, "offline_requires_review", effective, vinculo.access_revision, review)
            if lower > valid_until:
                return _decision(False, 403, "PERMISSION_DENIED", "offline_revocation_elapsed", effective, vinculo.access_revision)
            reason = "offline_requires_review" if review else "offline_delivery_allowed"
            return _decision(True, 200, None, reason, effective, vinculo.access_revision, review)

        reason = "offline_requires_review" if review else "offline_delivery_allowed"
        return _decision(True, 200, None, reason, effective, vinculo.access_revision, review)

    return _decision(True, 200, None, "allowed", effective, vinculo.access_revision)


def _raise_denied(status, code):
    if status == 403:
        raise PermissionError(code)
    raise LookupError(code)


def _management_permission_for(target_vinculo):
    if target_vinculo.profile == ProfileCode.WORKER.value:
        return PermissionCode.VINCULO_MANAGE_WORKERS
    if target_vinculo.profile in (ProfileCode.PRIVATE_VET.value, ProfileCode.ASSOCIATION_VET.value):
        if target_vinculo.scope_type == "RANCH":
            return PermissionCode.VINCULO_MANAGE_VETS
    if target_vinculo.profile == ProfileCode.OWNER.value:
        return PermissionCode.VINCULO_REVOKE_CO_OWNER
    if target_vinculo.scope_type == "ASSOCIATION" and target_vinculo.profile in (
        ProfileCode.ASSOCIATION_ADMIN.value,
        ProfileCode.EVALUATOR_TECH.value,
        ProfileCode.ASSOCIATION_VET.value,
    ):
        return PermissionCode.VINCULO_MANAGE_INSTITUTIONAL_MEMBERS
    return None


def grant_vinculo_permissions(
    actor,
    target_vinculo,
    requested_permissions: Iterable[PermissionCode | str],
    *,
    profile_version: str | None = None,
    catalog=None,
    reason: str = "Actualización de permisos del vínculo",
    audit_writer: AuditWriter | None = None,
):
    return _grant_vinculo_permissions_atomic(
        actor,
        target_vinculo,
        requested_permissions,
        profile_version=profile_version,
        catalog=catalog,
        reason=reason,
        audit_writer=audit_writer,
    )


@transaction.atomic
def _grant_vinculo_permissions_atomic(
    actor,
    target_vinculo,
    requested_permissions: Iterable[PermissionCode | str],
    *,
    profile_version: str | None = None,
    catalog=None,
    reason: str = "Actualización de permisos del vínculo",
    audit_writer: AuditWriter | None = None,
):
    from apps.core.models import Vinculo

    target_pk = target_vinculo.pk
    # The caller may already hold the ranch and its links. Lock the delegator
    # only in the target scope to keep the same order across concurrent writes.
    locked_vinculos = list(
        Vinculo.objects.filter(
            Q(pk=target_pk)
            | Q(
                user=actor, user__is_active=True, user__status="ACTIVE",
                scope_type=target_vinculo.scope_type, ranch_id=target_vinculo.ranch_id,
                association_id=target_vinculo.association_id,
            )
        ).select_for_update(of=("self",)).order_by("id")
    )
    locked_target = next((link for link in locked_vinculos if link.pk == target_pk), None)
    if locked_target is None:
        raise Vinculo.DoesNotExist
    actor_vinculos = [link for link in locked_vinculos if link.user_id == actor.id]
    now = timezone.now()
    User = get_user_model()
    if not User.objects.filter(pk=actor.pk, is_active=True, status="ACTIVE").exists():
        _raise_denied(403, "PERMISSION_DENIED")

    def matches_target_scope(candidate):
        return (
            candidate.scope_type == locked_target.scope_type
            and candidate.ranch_id == locked_target.ranch_id
            and candidate.association_id == locked_target.association_id
            and candidate.status == "ACTIVE"
            and actor.is_active
            and getattr(actor, "status", "ACTIVE") == "ACTIVE"
            and vinculo_is_active(candidate, now)
        )

    scoped_delegators = [candidate for candidate in actor_vinculos if matches_target_scope(candidate)]
    delegator = next((candidate for candidate in scoped_delegators if candidate.principal), None)
    if delegator is None:
        delegator = next(iter(scoped_delegators), None)
    if actor.id == locked_target.user_id:
        _raise_denied(403, "PERMISSION_DENIED")
    target_vinculo = locked_target

    # Resolve the destination profile only from the locked row.
    catalog = PROFILE_CATALOG if catalog is None else catalog
    destination_version = profile_version or getattr(target_vinculo, "profile_version", "1.0")
    profile = _catalog_profile(target_vinculo.profile, destination_version, catalog)
    if profile is None:
        _raise_denied(403, "PERMISSION_DENIED")

    requested = frozenset(
        p if isinstance(p, PermissionCode) else PermissionCode(p)
        for p in requested_permissions
    )
    if not requested <= profile.max_permissions:
        _raise_denied(403, "PERMISSION_DENIED")

    ranch_id = getattr(target_vinculo, "ranch_id", None)
    association_id = getattr(target_vinculo, "association_id", None)
    scope = Scope(ScopeKind.RANCH, ranch_id) if target_vinculo.scope_type == "RANCH" else Scope(ScopeKind.ASSOCIATION, association_id)
    if delegator is None or not vinculo_is_active(delegator, now):
        _raise_denied(403, "PERMISSION_DENIED")

    delegator_profile = _catalog_profile(delegator.profile, getattr(delegator, "profile_version", "1.0"), catalog)
    if delegator_profile is None:
        _raise_denied(403, "PERMISSION_DENIED")

    effective_delegator_permissions = effective_vinculo_permissions(delegator, catalog)

    target_profile = target_vinculo.profile
    if target_profile == ProfileCode.WORKER.value:
        management_permission = PermissionCode.VINCULO_MANAGE_WORKERS
    elif target_profile in (ProfileCode.PRIVATE_VET.value, ProfileCode.ASSOCIATION_VET.value) and target_vinculo.scope_type == "RANCH":
        management_permission = PermissionCode.VINCULO_MANAGE_VETS
    elif target_profile == ProfileCode.OWNER.value:
        management_permission = PermissionCode.VINCULO_INVITE_CO_OWNER
    elif target_profile in (
        ProfileCode.ASSOCIATION_ADMIN.value,
        ProfileCode.EVALUATOR_TECH.value,
        ProfileCode.ASSOCIATION_VET.value,
    ) and target_vinculo.scope_type == "ASSOCIATION":
        management_permission = PermissionCode.VINCULO_MANAGE_INSTITUTIONAL_MEMBERS
    else:
        management_permission = None

    if management_permission is None or management_permission not in effective_delegator_permissions:
        _raise_denied(403, "PERMISSION_DENIED")

    if not requested <= effective_delegator_permissions:
        _raise_denied(403, "PERMISSION_DENIED")

    before_version = getattr(target_vinculo, "version", 1)
    antes = {
        "permissions": list(target_vinculo.permissions or []),
        "profile_version": target_vinculo.profile_version,
    }
    target_vinculo.permissions = sorted(permission.value for permission in requested)
    if profile_version is not None:
        target_vinculo.profile_version = profile_version
    target_vinculo.access_revision = getattr(target_vinculo, "access_revision", 1) + 1
    target_vinculo.version = before_version + 1
    target_vinculo.updated_by = actor
    target_vinculo.save(update_fields=[
        "permissions", "profile_version", "access_revision", "version", "updated_by", "updated_at",
    ])

    despues = {
        "permissions": list(target_vinculo.permissions or []),
        "profile_version": target_vinculo.profile_version,
    }
    writer = audit_writer if audit_writer is not None else DefaultAuditWriter()
    writer.write(
        scope_type=target_vinculo.scope_type,
        ranch_id=ranch_id,
        association_id=association_id,
        target_vinculo=target_vinculo,
        action="CHANGE_PERMISSIONS",
        actor=actor,
        reason=reason,
        antes=antes,
        despues=despues,
        before_version=before_version,
        after_version=target_vinculo.version,
    )
    return target_vinculo


def get_permission_from_vinculo(vinculo, permission: PermissionCode, catalog=None):
    return permission in effective_vinculo_permissions(vinculo, catalog)



def revoke_vinculo(
    actor,
    target_vinculo,
    *,
    reason: str = "Revocación de vínculo por titular",
    audit_writer: AuditWriter | None = None,
):
    return _revoke_vinculo_atomic(actor, target_vinculo, reason=reason, audit_writer=audit_writer)


@transaction.atomic
def _revoke_vinculo_atomic(
    actor,
    target_vinculo,
    *,
    reason: str = "Revocación de vínculo por titular",
    audit_writer: AuditWriter | None = None,
):
    from apps.core.models import Vinculo

    target_pk = target_vinculo.pk
    locked_vinculos = list(
        Vinculo.objects.filter(Q(pk=target_pk) | Q(user=actor))
        .select_for_update(of=("self",))
        .order_by("id")
    )
    locked_target = next((link for link in locked_vinculos if link.pk == target_pk), None)
    if locked_target is None:
        raise Vinculo.DoesNotExist
    actor_vinculos = [link for link in locked_vinculos if link.user_id == actor.id]
    now = timezone.now()
    User = get_user_model()
    if not User.objects.filter(pk=actor.pk, is_active=True, status="ACTIVE").exists():
        _raise_denied(403, "PERMISSION_DENIED")
    if actor.id == locked_target.user_id:
        _raise_denied(403, "PERMISSION_DENIED")
    target_vinculo = locked_target
    management_permission = _management_permission_for(target_vinculo)
    if management_permission is None:
        _raise_denied(403, "PERMISSION_DENIED")
    if target_vinculo.scope_type == "RANCH":
        scope = Scope(ScopeKind.RANCH, target_vinculo.ranch_id)
    elif target_vinculo.scope_type == "ASSOCIATION":
        scope = Scope(ScopeKind.ASSOCIATION, target_vinculo.association_id)
    else:
        _raise_denied(403, "PERMISSION_DENIED")
    decision = evaluate_access(actor, scope, management_permission, now=now)
    if not decision.allowed:
        _raise_denied(403, "PERMISSION_DENIED")

    if target_vinculo.profile == ProfileCode.OWNER.value:
        from apps.core.models import Ranch, Vinculo
        ranch = Ranch.objects.filter(pk=target_vinculo.ranch_id).first()
        if ranch is None or ranch.official_owner_id != actor.id:
            _raise_denied(403, "PERMISSION_DENIED")
        owner_link = next((
            link for link in actor_vinculos
            if link.scope_type == "RANCH"
            and link.ranch_id == target_vinculo.ranch_id
            and link.profile == ProfileCode.OWNER.value
            and link.principal
            and vinculo_is_active(link, now)
        ), None)
        if owner_link is None:
            _raise_denied(403, "PERMISSION_DENIED")

    before_version = getattr(target_vinculo, "version", 1)
    old_revision = getattr(target_vinculo, "access_revision", 1)
    antes = {
        "status": target_vinculo.status,
        "valid_until": target_vinculo.valid_until,
    }
    target_vinculo.status = "REVOKED"
    if antes["status"] != "REVOKED":
        target_vinculo.valid_until = (
            min(target_vinculo.valid_until, now)
            if target_vinculo.valid_until is not None
            else now
        )
    target_vinculo.revocation_reason = reason
    target_vinculo.access_revision = old_revision + 1
    target_vinculo.version = before_version + 1
    target_vinculo.save(update_fields=["status", "valid_until", "revocation_reason", "access_revision", "version", "updated_at"])

    despues = {
        "status": target_vinculo.status,
        "valid_until": target_vinculo.valid_until,
    }
    writer = audit_writer if audit_writer is not None else DefaultAuditWriter()
    writer.write(
        scope_type=target_vinculo.scope_type,
        ranch_id=target_vinculo.ranch_id,
        association_id=target_vinculo.association_id,
        target_vinculo=target_vinculo,
        action="REVOKE",
        actor=actor,
        reason=reason,
        antes=antes,
        despues=despues,
        before_version=before_version,
        after_version=target_vinculo.version,
    )
    return target_vinculo


from .sensitive_action_policy import ActingIdentity, OperationGrant, SensitiveOperation, SensitiveAction


def build_operation_grant(identity: ActingIdentity, operation: SensitiveOperation, *, session: ActingSession | None = None,
                          accreditation_reader: AccreditationReader | None = None, now=None) -> OperationGrant | None:
    if session is not None and (session.state is not ActingSessionState.ACTIVE or
                                session.identity.account_id != identity.account_id):
        return None

    from uuid import UUID
    from django.contrib.auth import get_user_model
    User = get_user_model()
    if not isinstance(identity.account_id, UUID):
        return None
    actor = User.objects.filter(public_id=identity.account_id).first()
    if actor is None or not actor.is_active or getattr(actor, "status", "ACTIVE") != "ACTIVE":
        return None

    if operation.action in (SensitiveAction.CHANGE_CONTACT, SensitiveAction.CHANGE_CREDENTIAL):
        if operation.scope == Scope(ScopeKind.ACCOUNT, identity.account_id):
            return OperationGrant(identity, operation)
        return None

    if operation.action == SensitiveAction.CHANGE_OWNER:
        permissions = (PermissionCode.VINCULO_INVITE_CO_OWNER, PermissionCode.VINCULO_REVOKE_CO_OWNER)
    elif operation.action == SensitiveAction.AUTHORIZE_TRANSFER:
        permissions = (PermissionCode.MOVEMENT_CONFIRM,)
    elif operation.action == SensitiveAction.AUTHORIZE_SENSITIVE_FINANCIAL:
        permissions = (PermissionCode.FINANCE_AUTHORIZE,)
    else:
        return None

    for permission in permissions:
        decision = evaluate_access(actor, operation.scope, permission, session=session,
                                   accreditation_reader=accreditation_reader, now=now)
        if decision.allowed:
            return OperationGrant(identity, operation)
    return None


def filter_authorized_ranch_ids(user, permission: PermissionCode, *, delegated_ranch_ids=None,
                                accreditation_reader=None, now=None) -> set:
    from apps.core.models import Afiliacion, Ranch, Vinculo
    result = set()
    if not getattr(user, "is_active", False) or getattr(user, "status", "ACTIVE") != "ACTIVE":
        return result

    now = _now(now)
    ranch_ids = set(
        Ranch.objects.filter(vinculos__user=user).values_list("pk", flat=True).distinct()
    )
    association_links = Vinculo.objects.filter(
        user=user,
        scope_type="ASSOCIATION",
        status="ACTIVE",
        user__is_active=True,
        user__status="ACTIVE",
        valid_from__lte=now,
    ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now))
    association_ids = association_links.values_list("association_id", flat=True)
    affiliation_statuses = ["ACTIVE", "WITHDRAWAL_PENDING"]
    if permission == PermissionCode.AFFILIATION_READ_FROZEN_ARCHIVE:
        affiliation_statuses.append("ENDED")
    ranch_ids.update(
        Afiliacion.objects.filter(
            association_id__in=association_ids,
            status__in=affiliation_statuses,
        ).values_list("ranch_id", flat=True)
    )
    for ranch_id in ranch_ids:
        decision = evaluate_access(
            user, Scope(ScopeKind.RANCH, ranch_id), permission,
            delegated_ranch_ids=delegated_ranch_ids,
            accreditation_reader=accreditation_reader,
            now=now,
        )
        if decision.allowed:
            result.add(ranch_id)

    if delegated_ranch_ids:
        for ranch_id in delegated_ranch_ids:
            if ranch_id not in result:
                decision = evaluate_access(user, Scope(ScopeKind.RANCH, ranch_id), permission,
                                           delegated_ranch_ids=delegated_ranch_ids,
                                           accreditation_reader=accreditation_reader, now=now)
                if decision.allowed:
                    result.add(ranch_id)
    return result


try:
    from rest_framework.permissions import BasePermission
    from rest_framework.exceptions import NotFound, PermissionDenied
    from apps.core.exceptions import StateConflict
except Exception:
    BasePermission = object
    NotFound = PermissionDenied = StateConflict = Exception


class ScopedActionPermission(BasePermission):
    def has_permission(self, request, view):
        required = getattr(view, "required_permission", None)
        if required is None:
            return True
        if callable(required):
            required = required(request, view)
        if not isinstance(required, PermissionCode):
            try:
                required = PermissionCode(required)
            except (ValueError, TypeError):
                raise PermissionDenied("Invalid permission")

        get_scope = getattr(view, "get_scope", None)
        if callable(get_scope):
            scope = get_scope(request)
        elif "ranch_id" in getattr(view, "kwargs", {}):
            scope = Scope(ScopeKind.RANCH, view.kwargs["ranch_id"])
        elif "association_id" in getattr(view, "kwargs", {}):
            scope = Scope(ScopeKind.ASSOCIATION, view.kwargs["association_id"])
        else:
            scope = Scope(ScopeKind.ACCOUNT, request.user.id)

        reader_getter = getattr(view, "get_accreditation_reader", None)
        accreditation_reader = reader_getter(request) if callable(reader_getter) else None
        if accreditation_reader is None:
            accreditation_reader = getattr(view, "accreditation_reader", None)
        if accreditation_reader is None:
            accreditation_reader = getattr(request, "accreditation_reader", None)

        decision = evaluate_access(
            request.user,
            scope,
            required,
            session=getattr(request, "acting_session", None),
            accreditation_reader=accreditation_reader,
        )
        if decision.allowed:
            return True
        if decision.http_status == 404:
            raise NotFound(decision.reason)
        if decision.http_status == 409:
            raise StateConflict(decision.reason)
        raise PermissionDenied(decision.reason)
