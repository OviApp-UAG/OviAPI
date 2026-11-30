from datetime import timedelta
from uuid import UUID

from django.db import transaction
from django.http import Http404
from django.utils import timezone
from rest_framework import serializers, status
from rest_framework.exceptions import APIException, PermissionDenied
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.authentication import OviJWTAuthentication
from apps.accounts.access_policy import PermissionCode, Scope, ScopeKind, evaluate_access
from .models import AutorizacionOffline, Operacion
from .services import fingerprint_payload


class Conflict(APIException):
    status_code = 409
    default_code = "IDEMPOTENCY_CONFLICT"
    default_detail = "Esta operación ya fue recibida con otro contenido."


class AuthorizationView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        session = request.auth
        if request.acting_session is None or request.acting_session.state.value != "ACTIVE":
            raise PermissionDenied()
        # The request may select ranches, but all grants are recomputed by policy.
        ranch_ids = request.data.get("ranch_ids", [])
        if not isinstance(ranch_ids, list) or not ranch_ids:
            raise serializers.ValidationError({"ranch_ids": "Indique al menos un ámbito."})
        permissions = {}
        for raw_id in ranch_ids:
            try:
                ranch_id = UUID(str(raw_id))
            except (TypeError, ValueError):
                raise serializers.ValidationError({"ranch_ids": "Ámbito inválido."})
            granted = [p.value for p in PermissionCode if evaluate_access(
                request.user, Scope(ScopeKind.RANCH, ranch_id), p,
                session=request.acting_session,
            ).allowed]
            if granted:
                permissions[str(ranch_id)] = granted
        if not permissions:
            raise PermissionDenied()
        now = timezone.now()
        expires = min(now + timedelta(days=7), session.absolute_expires_at)
        auth = AutorizacionOffline.objects.create(
            user=request.user, session=session, device_id=session.device_id,
            scopes=list(permissions), effective_permissions=permissions,
            server_reference_at=now, issued_at=now, expires_at=expires,
        )
        return Response({"success": True, "data": {"id": str(auth.pk), "scopes": auth.scopes,
            "effective_permissions": auth.effective_permissions, "server_reference_at": now,
            "issued_at": now, "expires_at": expires}}, status=status.HTTP_201_CREATED)


class OperationsView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        data = request.data
        required = ("operation_id", "authorization_id", "base_version", "fecha_efectiva", "capture_context", "payload")
        if any(key not in data for key in required):
            raise serializers.ValidationError("Sobre de operación incompleto.")
        try:
            auth = AutorizacionOffline.objects.get(pk=data["authorization_id"], user=request.user,
                session=request.auth, revoked_at__isnull=True, expires_at__gt=timezone.now())
        except (AutorizacionOffline.DoesNotExist, ValueError):
            raise PermissionDenied("Autorización offline no vigente.")
        context = data["capture_context"]
        if not isinstance(context, dict):
            raise serializers.ValidationError({"capture_context": "Debe ser un objeto."})
        canonical = {key: value for key, value in data.items() if key not in ("request_id", "access_token", "refresh_token")}
        fingerprint = fingerprint_payload(canonical)
        with transaction.atomic():
            existing = Operacion.objects.select_for_update().filter(author=request.user, operation_id=data["operation_id"]).first()
            if existing:
                if existing.normalized_fingerprint != fingerprint:
                    raise Conflict()
                return Response({"success": True, "data": existing.response_data, "meta": {"receipt": existing.response_data}})
            try:
                ranch_id = UUID(str(data.get("ranch_id") or auth.scopes[0]))
            except (TypeError, ValueError, IndexError):
                raise serializers.ValidationError({"ranch_id": "Rancho requerido."})
            if str(ranch_id) not in auth.effective_permissions:
                raise PermissionDenied()
            declared = context.get("declared_at")
            status_code = "UNDER_REVIEW"
            receipt = {"operation_id": str(data["operation_id"]), "status": status_code,
                "received_at": timezone.now().isoformat(), "resource_id": None, "resource_version": None,
                "requires_review": True}
            op = Operacion.objects.create(operation_id=data["operation_id"], author=request.user,
                device_id=request.auth.device_id, ranch_id=ranch_id, kind=str(data.get("kind", "UNKNOWN"))[:40],
                normalized_fingerprint=fingerprint, status=status_code, received_at=timezone.now(),
                base_version=data["base_version"], offline_authorization=auth,
                declared_client_at=declared, server_reference_at=context.get("server_reference_at"),
                monotonic_elapsed_ms=context.get("monotonic_elapsed_ms"), boot_context_id=context.get("boot_context_id"),
                time_confidence=context.get("time_confidence"), response_data=receipt)
        return Response({"success": True, "data": op.response_data, "meta": {"receipt": op.response_data}}, status=202)


class OperationReceiptView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def get(self, request, operation_id):
        op = Operacion.objects.filter(author=request.user, operation_id=operation_id).first()
        if op is None:
            raise Http404
        return Response({"success": True, "data": op.response_data, "meta": {"receipt": op.response_data}})
