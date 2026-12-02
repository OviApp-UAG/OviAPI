"""Frontera transaccional de autorización, versiones y acuses financieros."""
from functools import wraps
from inspect import signature

from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError
from apps.accounts.access_policy import PermissionCode
from apps.core.domain import require_access
from apps.core.responses import request_id_for
from apps.ranches.services import confirm_operation, lock_ranch, metadata, operation_replay


def durable_financial_command(kind, resource_kind="entry", permission=PermissionCode.FINANCE_CAPTURE,
                              versioned=False, sensitive=False, correction=False, view_required=False):
    def decorate(function):
        parameters = signature(function)
        @wraps(function)
        def execute(*args, **kwargs):
            bound = parameters.bind(*args, **kwargs)
            actor, ranch_id, values = (bound.arguments[name] for name in ("actor", "ranch_id", "values"))
            if not values.get("operation_id"):
                raise ValidationError({"operation_id": "Este campo es obligatorio."})
            with transaction.atomic():
                require_access(actor, ranch_id, permission, section="FINANCE")
                if view_required:
                    require_access(actor, ranch_id, PermissionCode.FINANCE_VIEW, section="FINANCE")
                target = str(ranch_id) if kind == "FINANCIAL_ENTRY_CREATE" else (
                    str(ranch_id), str(bound.arguments.get("entry_id")), str(bound.arguments.get("period_id")),
                )
                fingerprint, previous = operation_replay(actor, kind, values, target, ranch_id=ranch_id)
                ranch = lock_ranch(ranch_id)
                require_access(actor, ranch_id, permission, section="FINANCE")
                if view_required:
                    require_access(actor, ranch_id, PermissionCode.FINANCE_VIEW, section="FINANCE")
                if sensitive:
                    require_owner_session(actor, ranch_id, bound.arguments.get("request"))
                if correction:
                    require_correction(actor, ranch_id)
                if previous is not None:
                    return payment_projection(actor, ranch_id, kind, previous), False
                try:
                    with transaction.atomic():
                        if versioned:
                            from .models import FinancialEntry, FinancialPeriod
                            from apps.core.exceptions import VersionConflict
                            model = FinancialPeriod if resource_kind == "period" else FinancialEntry
                            identity = bound.arguments.get("period_id") or bound.arguments.get("entry_id")
                            current = model.objects.select_for_update().filter(pk=identity, ranch=ranch).first()
                            if current is None:
                                raise NotFound()
                            if current.version != values["base_version"]:
                                raise VersionConflict()
                        result = function(*args, **kwargs)
                except APIException as exc:
                    # Only admit expected business failures after authorizing the scope.
                    if exc.status_code not in (400, 409):
                        raise
                    from apps.core.exceptions import api_exception_handler
                    from apps.synchronization.models import Operacion
                    public = api_exception_handler(exc, {})
                    body = {"_financial_error": public.data["error"], "_status": public.status_code}
                    Operacion.objects.create(
                        **metadata(actor), author=actor, ranch=ranch, kind=kind,
                        operation_id=values["operation_id"], normalized_fingerprint=fingerprint,
                        received_at=timezone.now(), status="CONFLICT" if exc.status_code == 409 else "REJECTED",
                        base_version=values.get("base_version"), safe_error={**body["_financial_error"], "http_status": public.status_code},
                        response_data=body,
                    )
                    return body, False
                body = result[0] if isinstance(result, tuple) else result
                from .models import FinancialEntry, FinancialPeriod, FinancialPayment
                if kind == "FINANCIAL_PAYMENT_CREATE":
                    resource = FinancialPayment.objects.get(pk=body["payment"]["id"], entry__ranch=ranch)
                elif resource_kind == "period":
                    resource = FinancialPeriod.objects.get(pk=body["id"], ranch=ranch)
                else:
                    resource = FinancialEntry.objects.get(pk=body.get("entry", body)["id"], ranch=ranch)
                confirm_operation(actor, ranch, kind, values, fingerprint, resource, body)
                return payment_projection(actor, ranch_id, kind, body), True
        return execute
    return decorate


def payment_projection(actor, ranch_id, kind, body):
    if kind != "FINANCIAL_PAYMENT_CREATE" or not isinstance(body, dict) or "payment" not in body:
        return body
    try:
        require_access(actor, ranch_id, PermissionCode.FINANCE_VIEW, section="FINANCE")
    except (PermissionDenied, NotFound):
        return {"payment": body["payment"]}
    return body


def require_owner_session(actor, ranch_id, request):
    from django.db.models import Q
    from apps.accounts.access_policy import ProfileCode
    from apps.accounts.session_adapters import acting_session_for_sensitive_policy, reauthentication_freshness
    from apps.accounts.sensitive_action_policy import ActingSessionState, Freshness
    from apps.ranches.models import Vinculo
    now = timezone.now()
    if request is None or not Vinculo.objects.filter(
        user=actor, ranch_id=ranch_id, scope_type="RANCH", profile=ProfileCode.OWNER.value,
        status="ACTIVE", valid_from__lte=now,
    ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now)).exists():
        raise PermissionDenied()
    acting = acting_session_for_sensitive_policy(request)
    if (acting is None or acting.state is not ActingSessionState.ACTIVE
            or reauthentication_freshness(request) is not Freshness.CURRENT):
        raise PermissionDenied()


def require_correction(actor, ranch_id):
    try:
        require_access(actor, ranch_id, PermissionCode.FINANCE_CLOSE, section="FINANCE")
    except PermissionDenied:
        require_access(actor, ranch_id, PermissionCode.FINANCE_AUTHORIZE, section="FINANCE")


def financial_response(body, request, status=200):
    from apps.synchronization.idempotency import PendingReplay, delivery_status
    if isinstance(body, PendingReplay):
        from apps.synchronization.views import receipt_response
        return receipt_response(body.operation, delivery_status(body.operation), request)
    from rest_framework.response import Response
    from apps.synchronization.models import Operacion
    operation = Operacion.objects.get(author=request.user, operation_id=request.data["operation_id"])
    receipt = {
        "operation_id": str(operation.operation_id), "status": operation.status,
        "received_at": operation.received_at.isoformat().replace("+00:00", "Z"),
        "resource_id": str(operation.resource_id) if operation.resource_id else None,
        "resource_version": operation.resource_version,
    }
    if "_financial_error" in body:
        response = Response({"success": False, "error": body["_financial_error"],
                             "meta": {"receipt": receipt, "request_id": request_id_for(request)}}, status=body["_status"])
        response._ovi_normalized_error = True
        return response
    return Response({"success": True, "data": body, "meta": {"receipt": receipt, "request_id": request_id_for(request)}}, status=status)
