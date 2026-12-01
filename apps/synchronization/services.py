import hashlib
import json
import uuid
from datetime import date, datetime
from decimal import Decimal

from django.db import models


PROTECTED_EVENT_TYPES = frozenset({
    "DEATH", "SALE", "TRANSFER", "FILIATION", "PERIOD_CLOSE", "REVOCATION",
})


def _payload(operation):
    """Return the proposed field map from the durable operation envelope."""
    response = operation.response_data or {}
    review = response.get("review_data") or {}
    return review.get("payload") or response.get("merged_values") or {}


def _is_protected(operation):
    kind = (operation.kind or "").upper()
    return any(kind == event or kind.startswith(event + "_") for event in PROTECTED_EVENT_TYPES)


def _requires_review(operation):
    response = operation.response_data or {}
    return operation.status == "UNDER_REVIEW" or bool(response.get("requires_review"))


def resolve_operation_concurrency(
    operation, *, current_version, current_values, intervening_operations=(), business_validator=None,
    apply=None,
):
    """Resolve a versioned operation envelope without assuming a domain model/dispatcher.

    ``current_values`` and the intervening operations are supplied by the eventual domain
    dispatcher while it holds the resource lock. ``apply`` executes the validated
    domain mutation and returns its resource. Without that callback the proposal
    remains in review: editing an envelope cannot confirm a business mutation.
    """
    from django.db import transaction

    if operation.resource_id is None or operation.base_version is None:
        # Standalone create events append to history; they never replace a prior event.
        if operation.kind.upper().endswith("_CREATE") and not _is_protected(operation):
            with transaction.atomic():
                resource = apply(_payload(operation)) if apply is not None and not _requires_review(operation) else None
                operation.resource_version = resource.version if resource is not None else None
                operation.resource_id = resource.pk if resource is not None else operation.resource_id
                operation.status = "CONFIRMED" if resource is not None else "UNDER_REVIEW"
                operation.save(update_fields=("resource_id", "resource_version", "status", "updated_at"))
        return operation

    proposed = _payload(operation)
    if not isinstance(proposed, dict):
        raise ValueError("El payload de una operación versionada debe ser un objeto.")
    base_version = operation.base_version
    if base_version > current_version:
        return _mark_conflict(operation, current_version, base_version, [], {}, proposed, "FUTURE_BASE_VERSION")

    history = [item for item in intervening_operations
               if item.resource_id == operation.resource_id
               and item.resource_version is not None
               and base_version < item.resource_version <= current_version]
    modified_after_base = set()
    for item in history:
        modified_after_base.update(_payload(item).keys())
    conflicting = sorted(set(proposed) & modified_after_base)
    protected = _is_protected(operation) or any(_is_protected(item) for item in history)

    if base_version < current_version and (conflicting or protected):
        reason = "PROTECTED_EVENT" if protected else "OVERLAPPING_FIELDS"
        return _mark_conflict(operation, current_version, base_version,
                              sorted(set(conflicting) if not protected else set(proposed)),
                              current_values, proposed, reason)

    merged = {**current_values, **proposed}
    if business_validator is not None:
        validation = business_validator(merged)
        if validation is False:
            return _mark_conflict(operation, current_version, base_version, [], current_values,
                                  proposed, "BUSINESS_RULE")
    with transaction.atomic():
        resource = apply(merged) if apply is not None and not _requires_review(operation) else None
        operation.resource_version = resource.version if resource is not None else None
        operation.resource_id = resource.pk if resource is not None else operation.resource_id
        operation.status = "CONFIRMED" if resource is not None else "UNDER_REVIEW"
        response = dict(operation.response_data or {})
        review = dict(response.get("review_data") or {})
        review["payload"] = merged
        response.update({"status": operation.status, "resource_id": str(operation.resource_id),
                         "resource_version": operation.resource_version, "review_data": review})
        operation.response_data = response
        operation.save(update_fields=("resource_id", "resource_version", "status", "response_data", "updated_at"))
    return operation


def _mark_conflict(operation, current_version, base_version, fields, current_values, proposed_values, reason):
    detail = {
        "current_version": current_version,
        "base_version": base_version,
        "conflicting_fields": fields,
        "current_values": {field: current_values[field] for field in fields if field in current_values},
        "proposed_values": {field: proposed_values[field] for field in fields if field in proposed_values},
        "reason": reason,
    }
    response = dict(operation.response_data or {})
    response.update({"status": "CONFLICT", "conflict": detail})
    operation.status = "CONFLICT"
    operation.safe_error = {"code": "VERSION_CONFLICT", "conflict": detail}
    operation.response_data = response
    operation.save(update_fields=("status", "safe_error", "response_data", "updated_at"))
    return operation


def _json_default(value):
    if isinstance(value, models.Model):
        return str(value.pk)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value.normalize())
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def fingerprint_payload(payload):
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
