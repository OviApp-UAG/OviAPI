from datetime import datetime, timedelta
import uuid
from uuid import UUID

from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.authentication import OviJWTAuthentication
from apps.accounts.access_policy import PermissionCode, Scope, ScopeKind, evaluate_access
from .models import AutorizacionOffline, Operacion
from .services import fingerprint_payload
from apps.accounts.access_policy import OfflineCaptureContext
from apps.accounts.sensitive_action_policy import ActingSessionState
from apps.auditing.services import ambito_rancho, registrar_auditoria
from apps.core.pagination import StrictPageNumberPagination
from apps.core.exceptions import GlobalSuspensionRequiresSupport

KIND_PERMISSION = {
    "WEIGHT_CREATE": PermissionCode.MEASUREMENT_CAPTURE,
    "ISOLATION_CREATE": PermissionCode.ISOLATION_CAPTURE,
    "REINTEGRATION_CREATE": PermissionCode.ISOLATION_CAPTURE,
    "TREATMENT_CREATE": PermissionCode.HEALTH_CAPTURE,
    "BIRTH_CREATE": PermissionCode.BIRTH_CAPTURE,
    "ANIMAL_CREATE": PermissionCode.ANIMAL_CAPTURE,
    "TREATMENT_BATCH_CREATE": PermissionCode.HEALTH_CAPTURE,
    "WEANING_CREATE": PermissionCode.REPRODUCTION_CAPTURE_EVENT,
    "CORRAL_ASSIGNMENT": PermissionCode.ANIMAL_EDIT_DIRECT,
    "DEATH_CREATE": PermissionCode.MORTALITY_CAPTURE,
    "MISSING_REPORT_CREATE": PermissionCode.MORTALITY_CAPTURE,
    "FINANCIAL_ENTRY_CREATE": PermissionCode.FINANCE_CAPTURE,
}

MAX_AUTHORIZED_RANCHES = 50
MAX_MONOTONIC_ELAPSED_MS = 7 * 24 * 60 * 60 * 1000


class StrictSerializer(serializers.Serializer):
    def to_internal_value(self, data):
        if not isinstance(data, dict):
            raise serializers.ValidationError({"non_field_errors": ["Se requiere un objeto JSON."]})
        unknown = set(data) - set(self.fields)
        if unknown:
            raise serializers.ValidationError({key: "Campo desconocido." for key in sorted(unknown)})
        return super().to_internal_value(data)


class AuthorizationInput(StrictSerializer):
    device_id = serializers.UUIDField()
    ranch_ids = serializers.ListField(child=serializers.UUIDField(), allow_empty=False, max_length=MAX_AUTHORIZED_RANCHES)
    sections = serializers.ListField(child=serializers.CharField(max_length=40), allow_empty=False)


class CaptureContextInput(StrictSerializer):
    declared_at = serializers.DateTimeField(required=False, allow_null=True)
    server_reference_at = serializers.DateTimeField(required=False, allow_null=True)
    monotonic_elapsed_ms = serializers.IntegerField(required=False, allow_null=True, min_value=0, max_value=MAX_MONOTONIC_ELAPSED_MS)
    boot_context_id = serializers.UUIDField(required=False, allow_null=True)
    time_confidence = serializers.ChoiceField(choices=("CONTRASTABLE", "UNCERTAIN"), required=False, allow_null=True)
    evidence_ids = serializers.ListField(child=serializers.UUIDField(), required=False)
    confirmed_evidence_ids = serializers.ListField(child=serializers.UUIDField(), required=False)


class OperationsInput(StrictSerializer):
    operation_id = serializers.UUIDField()
    authorization_id = serializers.UUIDField()
    device_id = serializers.UUIDField()
    ranch_id = serializers.UUIDField()
    kind = serializers.ChoiceField(choices=tuple(KIND_PERMISSION))
    resource_id = serializers.UUIDField(required=False, allow_null=True)
    base_version = serializers.IntegerField(required=False, allow_null=True, min_value=0)
    fecha_efectiva = serializers.DateField()
    capture_context = CaptureContextInput()
    payload = serializers.DictField()
    pending_evidence = serializers.BooleanField(required=False, default=False)
    evidence_ids = serializers.ListField(child=serializers.UUIDField(), required=False)
    confirmed_evidence_ids = serializers.ListField(child=serializers.UUIDField(), required=False)


class OperationsBatchInput(StrictSerializer):
    batch_id = serializers.UUIDField(required=False)
    operations = serializers.ListField(child=serializers.DictField(), allow_empty=False, max_length=100)


def _datetime(value, field):
    if not isinstance(value, str):
        raise serializers.ValidationError({field: "Debe ser una fecha ISO-8601 con zona."})
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise serializers.ValidationError({field: "Fecha inválida."})
    if timezone.is_naive(parsed):
        raise serializers.ValidationError({field: "La fecha debe incluir zona horaria."})
    return parsed


class Conflict(APIException):
    status_code = 409
    default_code = "IDEMPOTENCY_CONFLICT"
    default_detail = "Esta operación ya fue recibida con otro contenido."


def _restricted_access_context(user, auth, ranch_id):
    """Return whether current ranch access is withdrawn and its server cutoff."""
    from apps.core.models import Vinculo

    links = list(Vinculo.objects.filter(user=user, ranch_id=ranch_id, scope_type="RANCH").order_by("-updated_at"))
    link = links[0] if links else None
    changed_revision = link is not None and link.access_revision != auth.access_revision
    current_time = timezone.now()
    link_inactive = link is None or link.status != "ACTIVE" or link.valid_from > current_time or (
        link.valid_until is not None and link.valid_until <= current_time
    )
    restricted = auth.revoked_at is not None or link_inactive or changed_revision
    cutoffs = [auth.expires_at]
    if auth.revoked_at is not None:
        cutoffs.append(auth.revoked_at)
    if link is not None and (link_inactive or changed_revision):
        cutoffs.append(link.valid_until or link.updated_at)
    return restricted, min(cutoffs), link


def _minimal_restricted_receipt(receipt):
    receipt = receipt or {}
    return {
        "operation_id": receipt.get("operation_id"),
        "status": receipt.get("status", "RECEIVED"),
        "received_at": receipt.get("received_at"),
        "purge_local_copy": True,
        "restricted_channel": True,
    }


def _restricted_response(receipt, *, http_status=202):
    minimal = _minimal_restricted_receipt(receipt)
    return Response({"success": True, "data": minimal, "meta": {"receipt": minimal}}, status=http_status)


class AuthorizationView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        incoming = AuthorizationInput(data=request.data)
        incoming.is_valid(raise_exception=True)
        values = incoming.validated_data
        session = request.auth
        if (request.acting_session is None or request.acting_session.state is not ActingSessionState.ACTIVE
                or session.user_id != request.user.pk or session.status != "ACTIVE"
                or session.absolute_expires_at <= timezone.now()):
            raise PermissionDenied()
        # The request may select ranches, but all grants are recomputed by policy.
        if values["device_id"] != session.device_id:
            raise PermissionDenied()
        ranch_ids = list(dict.fromkeys(values["ranch_ids"]))
        permissions = {}
        revisions = {}
        for ranch_id in ranch_ids:
            granted = [p.value for p in PermissionCode if evaluate_access(
                request.user, Scope(ScopeKind.RANCH, ranch_id), p,
                session=request.acting_session,
            ).allowed]
            if granted:
                permissions[str(ranch_id)] = granted
                from apps.core.models import Vinculo
                revisions[str(ranch_id)] = Vinculo.objects.filter(user=request.user, ranch_id=ranch_id,
                    scope_type="RANCH", status="ACTIVE").order_by("-access_revision").values_list("access_revision", flat=True).first() or 1
        if not permissions:
            raise PermissionDenied()
        now = timezone.now()
        expires = min(now + timedelta(days=7), session.absolute_expires_at)
        auth = AutorizacionOffline.objects.create(
            user=request.user, session=session, device_id=session.device_id,
            scopes=list(permissions), effective_permissions=permissions,
            access_revision=max(revisions.values(), default=1),
            server_reference_at=now, issued_at=now, expires_at=expires,
        )
        return Response({"success": True, "data": {"id": str(auth.pk), "scopes": auth.scopes,
            "effective_permissions": auth.effective_permissions, "server_reference_at": now,
            "issued_at": now, "expires_at": expires}}, status=status.HTTP_201_CREATED)


class OperationsView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        incoming = OperationsInput(data=request.data)
        incoming.is_valid(raise_exception=True)
        return self.process_operation(request, incoming.validated_data)

    def process_operation(self, request, data):
        now = timezone.now()
        if getattr(request, "global_account_suspension", False) or (
            request.user.status == "SUSPENDED" or not request.user.is_active
        ):
            raise GlobalSuspensionRequiresSupport()
        try:
            auth = AutorizacionOffline.objects.select_related("session").get(
                pk=data["authorization_id"], user=request.user, session=request.auth,
                device_id=data["device_id"],
                session__status="ACTIVE", session__absolute_expires_at__gt=now)
        except (AutorizacionOffline.DoesNotExist, ValueError):
            raise PermissionDenied("Autorización offline no vigente.")
        context = data["capture_context"]
        canonical = {key: value for key, value in data.items() if key not in ("request_id", "access_token", "refresh_token")}
        fingerprint = fingerprint_payload(canonical)
        ranch_id = data["ranch_id"]
        if str(ranch_id) not in auth.effective_permissions:
            raise PermissionDenied()
        kind = data["kind"]
        permission = KIND_PERMISSION[kind]
        snapshot_permissions = auth.effective_permissions.get(str(ranch_id), [])
        if permission.value not in snapshot_permissions:
            raise PermissionDenied("El permiso no estaba incluido en la autorización offline.")
        restricted, restricted_cutoff, current_link = _restricted_access_context(request.user, auth, ranch_id)
        with transaction.atomic():
            existing = Operacion.objects.select_for_update().filter(author=request.user, operation_id=data["operation_id"]).first()
            if existing:
                if existing.normalized_fingerprint != fingerprint:
                    raise Conflict()
                if restricted:
                    return _restricted_response(existing.response_data, http_status=200)
                return Response({"success": True, "data": existing.response_data, "meta": {"receipt": existing.response_data}})
            declared = context.get("declared_at")
            reference = auth.server_reference_at
            monotonic = context.get("monotonic_elapsed_ms")
            boot_id = context.get("boot_context_id")
            if monotonic is None or declared is None or context.get("server_reference_at") is None:
                temporal_review = True
                monotonic = monotonic or 0
                declared = declared or reference
            client_reference = context.get("server_reference_at")
            if client_reference is None or abs(client_reference - reference) > timedelta(minutes=5):
                temporal_review = True
            try:
                estimated = reference + timedelta(milliseconds=monotonic)
                discrepancy = abs(declared - estimated)
                lower_bound, upper_bound = estimated - discrepancy, estimated + discrepancy
            except OverflowError:
                raise serializers.ValidationError({
                    "declared_at": ["Fecha de captura fuera de rango válido."]
                }) from None
            cutoff = restricted_cutoff if restricted else auth.expires_at
            if lower_bound > cutoff:
                raise PermissionDenied("PERMISSION_DENIED", code="PERMISSION_DENIED")
            temporal_review = lower_bound <= cutoff <= upper_bound or now > auth.expires_at
            temporal_review = temporal_review or (discrepancy > timedelta(minutes=5)
                               or not boot_id or context.get("time_confidence") != "CONTRASTABLE"
                               or temporal_review)
            try:
                from apps.core.models import Ranch
                ranch = Ranch.objects.get(pk=ranch_id)
            except Ranch.DoesNotExist:
                raise PermissionDenied()
            if not restricted:
                captured_context = OfflineCaptureContext(
                    captured_at=declared, estimated_server_time=estimated,
                    clock_uncertainty=discrepancy, access_revision=auth.access_revision)
                access = evaluate_access(request.user, Scope(ScopeKind.RANCH, ranch_id), permission,
                    session=request.acting_session, offline_capture=captured_context, now=now)
                if not access.allowed:
                    raise PermissionDenied("La captura no estaba autorizada en el instante declarado.")
                temporal_review = temporal_review or access.requires_review
                if access.access_revision != auth.access_revision:
                    temporal_review = True
            else:
                access = None
                # Access was removed after the offline grant. Do not re-open the
                # ranch policy; the historical grant and server-referenced time
                # are the only authority for this narrow delivery.
                temporal_review = temporal_review or not boot_id or context.get("time_confidence") != "CONTRASTABLE"
            # No domain dispatcher is registered yet: never claim that a business
            # fact was applied when only its durable envelope was stored.
            validation_error = _validate_atomic_payload(kind, data["payload"])
            status_code = "REJECTED" if validation_error else "UNDER_REVIEW"
            temporal_review = True
            review_data = {"kind": kind, "ranch_id": str(ranch_id),
                "resource_id": str(data["resource_id"]) if data.get("resource_id") else None,
                "fecha_efectiva": data["fecha_efectiva"].isoformat(), "payload": data["payload"]}
            evidence = _pending_evidence(data)
            if kind == "TREATMENT_BATCH_CREATE" and not validation_error:
                included = data["payload"]["animal_ids"]
                excluded = data["payload"].get("excluded_animal_ids", [])
                review_data["members"] = ([{"animal_id": str(item), "result": "INCLUDED", "applied": False} for item in included]
                    + [{"animal_id": str(item), "result": "EXCLUDED", "applied": False} for item in excluded])
            if kind == "BIRTH_CREATE" and not validation_error:
                review_data["unit"] = {"type": "BIRTH_WITH_OFFSPRING", "member_count": len(data["payload"].get("crias", data["payload"].get("client_refs", [])))}
            if evidence and not validation_error:
                status_code = "EVIDENCE_PENDING"
                review_data["missing_evidence"] = evidence
            if restricted and not validation_error:
                # Restricted delivery acknowledges quarantine only; evidence
                # metadata and ranch-specific payload stay inaccessible.
                status_code = "UNDER_REVIEW"
            review_reasons = []
            if discrepancy > timedelta(minutes=5):
                review_reasons.append("clock_discrepancy")
            if not boot_id or context.get("time_confidence") != "CONTRASTABLE":
                review_reasons.append("time_continuity_uncertain")
            if access is not None and access.requires_review:
                review_reasons.append("access_cutoff_uncertain")
            if access is not None and access.access_revision != auth.access_revision:
                review_reasons.append("access_revision_changed")
            if now > auth.expires_at or auth.revoked_at is not None:
                review_reasons.append("authorization_cutoff")
            if restricted:
                review_reasons.extend(("restricted_channel", "purge_local_copy_after_durable_receipt"))
            if evidence:
                review_reasons.append("evidence_pending")
            if validation_error:
                review_reasons.append("invalid_atomic_unit")
            receipt = {"operation_id": str(data["operation_id"]), "status": status_code,
                "received_at": timezone.now().isoformat(), "resource_id": None, "resource_version": None,
                "requires_review": temporal_review, "review_data": review_data}
            if validation_error:
                receipt["error"] = {"code": "VALIDATION_ERROR", "message": validation_error}
            receipt["status"] = status_code
            try:
                with transaction.atomic():
                    op = Operacion.objects.create(operation_id=data["operation_id"], author=request.user,
                        device_id=request.auth.device_id, ranch_id=ranch_id, kind=kind,
                        normalized_fingerprint=fingerprint, status=status_code, received_at=timezone.now(),
                        base_version=data.get("base_version"), resource_id=data.get("resource_id"),
                        offline_authorization=auth,
                        declared_client_at=declared, server_reference_at=reference,
                        monotonic_elapsed_ms=context.get("monotonic_elapsed_ms"), boot_context_id=context.get("boot_context_id"),
                        time_confidence=context.get("time_confidence"), response_data=receipt,
                        pending_evidence=evidence)
                    registrar_auditoria(ambito=ambito_rancho(ranch), recurso=op, accion="CREATE",
                        actor=request.user, operacion=op, despues={
                            "operation_id": str(op.operation_id),
                            "authorization_id": str(auth.pk),
                            "kind": kind,
                            "ranch_id": str(ranch_id),
                            "resource_id": review_data["resource_id"],
                            "fecha_efectiva": review_data["fecha_efectiva"],
                            "status": status_code,
                            "review_reasons": review_reasons,
                        }, version_despues=1)
            except IntegrityError:
                existing = Operacion.objects.filter(author=request.user, operation_id=data["operation_id"]).first()
                if existing is None:
                    raise
                if existing.normalized_fingerprint != fingerprint:
                    raise Conflict()
                return Response({"success": True, "data": existing.response_data,
                    "meta": {"receipt": existing.response_data}})
        http_status = 400 if op.status == "REJECTED" else 202 if op.status in ("UNDER_REVIEW", "EVIDENCE_PENDING") else 201
        if restricted:
            return _restricted_response(op.response_data, http_status=http_status)
        return Response({"success": True, "data": op.response_data, "meta": {"receipt": op.response_data}},
                        status=http_status)


def _pending_evidence(data):
    declared = list(data.get("evidence_ids") or data["payload"].get("evidence_ids") or [])
    confirmed = set(data.get("confirmed_evidence_ids") or data["payload"].get("confirmed_evidence_ids") or [])
    capture = data.get("capture_context") or {}
    declared += list(capture.get("evidence_ids") or [])
    confirmed.update(capture.get("confirmed_evidence_ids") or [])
    pending = sorted({str(item) for item in declared if str(item) not in {str(value) for value in confirmed}})
    if data.get("pending_evidence") and not pending:
        pending = ["UNSPECIFIED"]
    return pending


def _validate_atomic_payload(kind, payload):
    if kind == "TREATMENT_BATCH_CREATE":
        included, excluded = payload.get("animal_ids"), payload.get("excluded_animal_ids", [])
        if not isinstance(included, list) or not included or not isinstance(excluded, list):
            return "El lote requiere animal_ids explícitos y no vacíos; excluded_animal_ids debe ser una lista."
        try:
            included_ids = [UUID(str(value)) for value in included]
            excluded_ids = [UUID(str(value)) for value in excluded]
        except (ValueError, TypeError, AttributeError):
            return "Cada miembro incluido o excluido debe tener un UUID válido."
        if len(set(included_ids)) != len(included_ids) or len(set(excluded_ids)) != len(excluded_ids):
            return "Las listas de miembros no pueden contener duplicados."
        if set(included_ids) & set(excluded_ids):
            return "Un animal no puede estar incluido y excluido en el mismo lote."
    if kind == "BIRTH_CREATE":
        offspring = payload.get("crias", payload.get("client_refs"))
        if not isinstance(offspring, list) or not offspring:
            return "El parto requiere una lista no vacía de crías/client_refs."
        refs = []
        for member in offspring:
            ref = member.get("client_ref") if isinstance(member, dict) else member
            if not isinstance(ref, str) or not ref.strip():
                return "La unidad del parto contiene una cría sin client_ref válido."
            refs.append(ref)
        if len(set(refs)) != len(refs):
            return "Cada cría del parto debe tener un client_ref único."
    return None


class OperationReceiptView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def get(self, request, operation_id):
        if getattr(request, "global_account_suspension", False) or request.user.status == "SUSPENDED" or not request.user.is_active:
            raise GlobalSuspensionRequiresSupport()
        op = Operacion.objects.filter(author=request.user, operation_id=operation_id,
            offline_authorization__isnull=False).select_related("offline_authorization").first()
        if op is None:
            raise Http404
        restricted, _, _ = _restricted_access_context(request.user, op.offline_authorization, op.ranch_id)
        if restricted:
            return _restricted_response(op.response_data, http_status=200)
        return Response({"success": True, "data": op.response_data, "meta": {"receipt": op.response_data}})


class OperationsBatchView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        if getattr(request, "global_account_suspension", False) or (
            request.user.status == "SUSPENDED" or not request.user.is_active
        ):
            raise GlobalSuspensionRequiresSupport()
        incoming = OperationsBatchInput(data=request.data)
        incoming.is_valid(raise_exception=True)
        results = []
        for raw in incoming.validated_data["operations"]:
            operation_id = raw.get("operation_id")
            try:
                item = OperationsInput(data=raw)
                item.is_valid(raise_exception=True)
                with transaction.atomic():
                    response = OperationsView().process_operation(request, item.validated_data)
                result = dict(response.data.get("data") or {})
                result.setdefault("operation_id", str(item.validated_data["operation_id"]))
                result["http_status"] = response.status_code
            except APIException as exc:
                code = "CONFLICT" if exc.status_code == 409 else "REJECTED"
                result = {"operation_id": str(operation_id) if operation_id else None,
                    "status": code, "error": {"code": getattr(exc, "default_code", "ERROR"),
                    "message": str(exc.detail)}}
            results.append(result)
        counts = {key: 0 for key in ("confirmed", "under_review", "evidence_pending", "conflict", "rejected")}
        for result in results:
            status_key = {"CONFIRMED": "confirmed", "UNDER_REVIEW": "under_review",
                "EVIDENCE_PENDING": "evidence_pending", "CONFLICT": "conflict", "REJECTED": "rejected"}.get(result.get("status"))
            if status_key:
                counts[status_key] += 1
        total = len(results)
        complete = counts["confirmed"] == total
        data = {"batch_id": str(incoming.validated_data.get("batch_id") or uuid.uuid4()),
            "status": "COMPLETE" if complete else "PARTIAL", "is_complete": complete,
            "total": total, **counts, "results": results}
        return Response({"success": True, "data": data}, status=200)


class PendingSummaryView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        from django.db.models import Count
        visible_ranches = set()
        ranches = Operacion.objects.filter(author=request.user,
            status__in=("RECEIVED", "UNDER_REVIEW", "EVIDENCE_PENDING", "CONFLICT"))
        for ranch_id in ranches.values_list("ranch_id", flat=True).distinct():
            decision = evaluate_access(request.user, Scope(ScopeKind.RANCH, ranch_id),
                PermissionCode.RANCH_READ, session=request.acting_session)
            if decision.allowed:
                visible_ranches.add(ranch_id)
        grouped = (ranches.filter(ranch_id__in=visible_ranches).values("ranch_id")
            .annotate(count=Count("id")).order_by("ranch_id"))
        return Response({"success": True, "data": [
            {"ranch_id": str(row["ranch_id"]), "count": row["count"]} for row in grouped]})


class ConflictResolutionInput(StrictSerializer):
    action = serializers.ChoiceField(choices=("KEEP_CURRENT", "ACCEPT_PROPOSED", "MERGE_FIELDS"))
    reason = serializers.CharField(min_length=10, max_length=1000, trim_whitespace=True)
    fields = serializers.DictField(required=False)

    def validate(self, attrs):
        if attrs["action"] == "MERGE_FIELDS" and "fields" not in attrs:
            raise serializers.ValidationError({"fields": "Se requiere el mapa de campos fusionados."})
        if attrs["action"] != "MERGE_FIELDS" and "fields" in attrs:
            raise serializers.ValidationError({"fields": "Solo aplica a MERGE_FIELDS."})
        return attrs


def _conflict_visible(request, operation):
    if operation.status != "CONFLICT":
        return False
    decision = evaluate_access(request.user, Scope(ScopeKind.RANCH, operation.ranch_id),
        PermissionCode.RANCH_READ, session=request.acting_session)
    return decision.allowed


class ConflictListView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        # Filter per current policy rather than trusting historical offline grants.
        visible_ids = []
        candidates = Operacion.objects.filter(status="CONFLICT").order_by("-received_at", "pk")
        for ranch_id in candidates.order_by().values_list("ranch_id", flat=True).distinct():
            decision = evaluate_access(request.user, Scope(ScopeKind.RANCH, ranch_id),
                PermissionCode.RANCH_READ, session=request.acting_session)
            if decision.allowed:
                visible_ids.append(ranch_id)
        queryset = candidates.filter(ranch_id__in=visible_ids)
        paginator = StrictPageNumberPagination()
        page = paginator.paginate_queryset(queryset, request, view=self)
        data = [{
            "operation_id": str(op.operation_id), "kind": op.kind, "ranch_id": str(op.ranch_id),
            "resource_id": str(op.resource_id) if op.resource_id else None,
            "received_at": op.received_at, "safe_error": op.safe_error,
            "conflict": (op.response_data or {}).get("conflict"),
        } for op in page]
        return paginator.get_paginated_response(data)


class ConflictResolveView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request, operation_id):
        incoming = ConflictResolutionInput(data=request.data)
        incoming.is_valid(raise_exception=True)
        values = incoming.validated_data
        # A conflict outside the caller's readable ranch is indistinguishable from absence.
        op = Operacion.objects.filter(operation_id=operation_id, status="CONFLICT").first()
        if op is None or not _conflict_visible(request, op):
            raise NotFound()
        decision = evaluate_access(request.user, Scope(ScopeKind.RANCH, op.ranch_id),
            PermissionCode.CORRECTION_RESOLVE, session=request.acting_session)
        if not decision.allowed:
            raise PermissionDenied()

        with transaction.atomic():
            op = Operacion.objects.select_for_update().filter(pk=op.pk, status="CONFLICT").first()
            if op is None:
                raise NotFound()
            conflict = dict((op.response_data or {}).get("conflict") or {})
            action = values["action"]
            if action == "KEEP_CURRENT":
                op.status = "REJECTED"
            else:
                proposed = _payload_for_resolution(op)
                if action == "ACCEPT_PROPOSED":
                    merged = proposed
                else:
                    merged = values["fields"]
                    if not set(merged).issubset(set(proposed) | set(conflict.get("current_values", {}))):
                        raise serializers.ValidationError({"fields": "Incluye únicamente campos propuestos o vigentes del conflicto."})
                op.status = "CONFIRMED"
                op.resource_version = int(conflict.get("current_version") or op.base_version or 0) + 1
            before_status = "CONFLICT"
            response = dict(op.response_data or {})
            response["status"] = op.status
            response["resolution"] = {"action": action, "reason": values["reason"], "status": op.status}
            if action != "KEEP_CURRENT":
                response["merged_values"] = merged
                response["resource_version"] = op.resource_version
            op.response_data = response
            op.safe_error = None
            op.save(update_fields=("status", "resource_version", "response_data", "safe_error", "updated_at"))
            registrar_auditoria(ambito=ambito_rancho(op.ranch), recurso=op, accion="RESOLVE",
                actor=request.user, operacion=op, motivo=values["reason"],
                antes={"status": before_status}, despues={"status": op.status, "action": action},
                version_antes=1, version_despues=2, resolution_id=uuid.uuid4())
        return Response({"success": True, "data": {"operation_id": str(op.operation_id),
            "status": op.status, "resource_version": op.resource_version,
            "resolution": op.response_data["resolution"]}})


def _payload_for_resolution(operation):
    return ((operation.response_data or {}).get("review_data") or {}).get("payload") or {}
