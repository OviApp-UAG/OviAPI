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

KIND_PERMISSION = {
    "WEIGHT_CREATE": PermissionCode.MEASUREMENT_CAPTURE,
    "ISOLATION_CREATE": PermissionCode.ISOLATION_CAPTURE,
    "REINTEGRATION_CREATE": PermissionCode.ISOLATION_CAPTURE,
    "TREATMENT_CREATE": PermissionCode.HEALTH_CAPTURE,
    "BIRTH_CREATE": PermissionCode.BIRTH_CAPTURE,
    "ANIMAL_CREATE": PermissionCode.ANIMAL_CAPTURE,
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
        data = incoming.validated_data
        now = timezone.now()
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
        with transaction.atomic():
            existing = Operacion.objects.select_for_update().filter(author=request.user, operation_id=data["operation_id"]).first()
            if existing:
                if existing.normalized_fingerprint != fingerprint:
                    raise Conflict()
                return Response({"success": True, "data": existing.response_data, "meta": {"receipt": existing.response_data}})
            ranch_id = data["ranch_id"]
            if str(ranch_id) not in auth.effective_permissions:
                raise PermissionDenied()
            kind = data["kind"]
            permission = KIND_PERMISSION[kind]
            snapshot_permissions = auth.effective_permissions.get(str(ranch_id), [])
            if permission.value not in snapshot_permissions:
                raise PermissionDenied("El permiso no estaba incluido en la autorización offline.")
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
            cutoff = min(value for value in (auth.expires_at, auth.revoked_at) if value is not None)
            if lower_bound > cutoff:
                raise PermissionDenied("La captura ocurrió después del corte de autorización.")
            temporal_review = lower_bound <= cutoff <= upper_bound or now > auth.expires_at or auth.revoked_at is not None
            temporal_review = temporal_review or (discrepancy > timedelta(minutes=5)
                               or not boot_id or context.get("time_confidence") != "CONTRASTABLE"
                               or temporal_review)
            try:
                from apps.core.models import Ranch
                ranch = Ranch.objects.get(pk=ranch_id)
            except Ranch.DoesNotExist:
                raise PermissionDenied()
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
            # No domain dispatcher is registered yet: never claim that a business
            # fact was applied when only its durable envelope was stored.
            status_code = "UNDER_REVIEW"
            temporal_review = True
            review_data = {"kind": kind, "ranch_id": str(ranch_id),
                "resource_id": str(data["resource_id"]) if data.get("resource_id") else None,
                "fecha_efectiva": data["fecha_efectiva"].isoformat(), "payload": data["payload"]}
            review_reasons = []
            if discrepancy > timedelta(minutes=5):
                review_reasons.append("clock_discrepancy")
            if not boot_id or context.get("time_confidence") != "CONTRASTABLE":
                review_reasons.append("time_continuity_uncertain")
            if access.requires_review:
                review_reasons.append("access_cutoff_uncertain")
            if access.access_revision != auth.access_revision:
                review_reasons.append("access_revision_changed")
            if now > auth.expires_at or auth.revoked_at is not None:
                review_reasons.append("authorization_cutoff")
            receipt = {"operation_id": str(data["operation_id"]), "status": status_code,
                "received_at": timezone.now().isoformat(), "resource_id": None, "resource_version": None,
                "requires_review": temporal_review, "review_data": review_data}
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
                        time_confidence=context.get("time_confidence"), response_data=receipt)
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
        return Response({"success": True, "data": op.response_data, "meta": {"receipt": op.response_data}},
                        status=202 if temporal_review else 201)


class OperationReceiptView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def get(self, request, operation_id):
        op = Operacion.objects.filter(author=request.user, operation_id=operation_id,
            offline_authorization__isnull=False).first()
        if op is None:
            raise Http404
        return Response({"success": True, "data": op.response_data, "meta": {"receipt": op.response_data}})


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
