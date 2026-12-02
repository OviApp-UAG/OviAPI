from datetime import timedelta

from django.db import IntegrityError, transaction
from django.http import Http404
from django.utils import timezone
from rest_framework import status
from rest_framework.exceptions import APIException, PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.authentication import OviJWTAuthentication
from apps.accounts.credentials import DatabaseAccreditationReader
from apps.accounts.access_policy import PermissionCode, Scope, ScopeKind, evaluate_access
from .models import AutorizacionOffline, Operacion
from apps.core.exceptions import IdempotencyConflict, api_exception_handler, error_payload
from .idempotency import delivery_status, matches_sync_operation, public_receipt, sync_identity
from .queue_links import dependency_rejected, queue_links
from apps.accounts.sensitive_action_policy import ActingSessionState
from apps.auditing.services import ambito_rancho, registrar_auditoria

from .inputs import AuthorizationInput, OperationsInput, KIND_INPUT, KIND_PERMISSION
from .validation import (capture_interval, check_historical_cutoffs, crosses_birth_cutoff,
    affiliation_permission_changed, crosses_permission_cutoff, declared_clock_skew_exceeds_tolerance,
    snapshot_context, validate_references, may_apply)
from .dispatch import apply_capture
from .batches import OperationsBatchView, PendingSummaryView


def terminal_status(op):
    return delivery_status(op)


def receipt_response(op, status_code=200, request=None, restricted=False):
    # Whitelist every public route, including historical rows and idempotent replays.
    if restricted:
        from .restricted import minimal_restricted_receipt
        receipt = minimal_restricted_receipt(op)
    else:
        receipt = public_receipt(op, request.user, getattr(request, 'acting_session', None))
    if status_code >= 400:
        code = (op.safe_error or {}).get('code', 'VERSION_CONFLICT' if status_code == 409 else 'VALIDATION_ERROR')
        payload = error_payload(request, code, (receipt.get('error') or {}).get('details'))
        payload['meta']['receipt'] = receipt
        response = Response(payload, status=status_code)
        response._ovi_normalized_error = True
        return response
    return Response({'success': True, 'data': receipt, 'meta': {'receipt': receipt}}, status=status_code)


class AuthorizationView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    @transaction.atomic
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
        snapshots = {}
        from apps.core.models import Vinculo
        # Keep issued permissions and their historical context in one snapshot.
        list(Vinculo.objects.select_for_update().filter(user=request.user).order_by('pk'))
        now = timezone.now()
        for ranch_id in ranch_ids:
            granted = []
            for permission in PermissionCode:
                sections = {entry[2] for entry in KIND_INPUT.values() if entry[1] == permission}
                if permission == PermissionCode.BIRTH_ATTACH_EVIDENCE:
                    sections = {'BIRTHS'}
                selected = sections.intersection(values['sections']) if sections else {None}
                if any(evaluate_access(request.user, Scope(ScopeKind.RANCH, ranch_id), permission,
                        section=section, session=request.acting_session,
                        accreditation_reader=DatabaseAccreditationReader()).allowed for section in selected):
                    granted.append(permission.value)
            if granted:
                permissions[str(ranch_id)] = granted
                snapshots[str(ranch_id)] = snapshot_context(request.user, ranch_id, values["sections"], now)
                revisions[str(ranch_id)] = Vinculo.objects.filter(user=request.user, ranch_id=ranch_id,
                    scope_type="RANCH", status="ACTIVE").order_by("-access_revision").values_list("access_revision", flat=True).first() or 1
        if not permissions:
            raise PermissionDenied()
        expires = min(now + timedelta(days=7), session.absolute_expires_at)
        auth = AutorizacionOffline.objects.create(
            user=request.user, session=session, device_id=session.device_id,
            scopes=list(permissions), effective_permissions=permissions, context_snapshot=snapshots,
            access_revision=max(revisions.values(), default=1),
            server_reference_at=now, issued_at=now, expires_at=expires,
        )
        return Response({"success": True, "data": {"id": str(auth.pk), "scopes": auth.scopes,
            "account_id": str(request.user.public_id), "device_id": str(session.device_id),
            "effective_permissions": auth.effective_permissions, "server_reference_at": now,
            "issued_at": now, "expires_at": expires}, "meta": {}}, status=status.HTTP_201_CREATED)


class OperationsView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        incoming = OperationsInput(data=request.data)
        incoming.is_valid(raise_exception=True)
        return self.process_operation(request, incoming.validated_data)

    def process_operation(self, request, data):
        from .restricted import authorization_is_restricted, lock_delivery_identity, require_active_account
        require_active_account(request)
        try:
            auth = AutorizacionOffline.objects.select_related("session").get(
                pk=data["authorization_id"], user=request.user, device_id=data["device_id"])
        except (AutorizacionOffline.DoesNotExist, ValueError):
            raise PermissionDenied("Autorización offline no vigente.")
        if (request.auth.user_id != request.user.pk or request.auth.device_id != data['device_id']
                or auth.session.user_id != request.user.pk or auth.session.device_id != data['device_id']):
            raise PermissionDenied('La autorización pertenece a otra cuenta o dispositivo.')
        ranch_id = data['ranch_id']
        if str(ranch_id) not in auth.effective_permissions:
            raise PermissionDenied()
        context = data["capture_context"]
        operation_kind, fingerprint = sync_identity(data)
        with transaction.atomic():
            from apps.accounts.services import _advisory_lock
            from apps.ranches.services import lock_ranch
            _advisory_lock('business-operation', f'{request.user.pk}:{data["operation_id"]}')
            ranch = lock_ranch(ranch_id)
            auth, _ = lock_delivery_identity(request, auth.pk, request.user.pk)
            now = timezone.now()
            existing = Operacion.objects.select_for_update().filter(author=request.user, operation_id=data["operation_id"]).first()
            if existing:
                if not matches_sync_operation(existing, data):
                    raise IdempotencyConflict()
                return receipt_response(existing, terminal_status(existing), request,
                                        restricted=authorization_is_restricted(auth, data['ranch_id']))
            if data['kind'] in ('TREATMENT_CREATE', 'TREATMENT_BATCH_CREATE'):
                clinical_fields = {'retiro_carne_dias', 'retiro_leche_dias'} & data['payload'].keys()
                if clinical_fields:
                    raise ValidationError({field: 'La validación profesional de retiros requiere la ruta en línea.'
                                           for field in sorted(clinical_fields)})
            kind = data["kind"]
            permission = KIND_PERMISSION[kind]
            snapshot_permissions = auth.effective_permissions.get(str(ranch_id), [])
            snapshot = auth.context_snapshot.get(str(ranch_id), {})
            if (permission.value not in snapshot_permissions or
                    (snapshot and KIND_INPUT[kind][2] not in snapshot.get('sections', []))):
                raise PermissionDenied("El permiso no estaba incluido en la autorización offline.")
            if (kind == 'BIRTH_CREATE' and data.get('declared_evidence')
                    and (PermissionCode.BIRTH_ATTACH_EVIDENCE.value not in snapshot_permissions
                         or 'BIRTHS' not in snapshot.get('sections', []))):
                raise PermissionDenied('La autorización no incluía el permiso de adjuntar evidencia al parto.')
            declared = context.get('declared_at')
            reference = auth.server_reference_at
            interval = capture_interval(auth, context)
            clock_skewed = declared_clock_skew_exceeds_tolerance(auth, context)
            capture_midpoint = interval[0] + (interval[1] - interval[0]) / 2 if interval else None
            cutoff_error = None
            try:
                check_historical_cutoffs(auth, ranch_id, interval)
            except PermissionDenied:
                cutoff_error = {'code': 'PERMISSION_DENIED', 'http_status': 403}
            access = evaluate_access(request.user, Scope(ScopeKind.RANCH, ranch_id), permission,
                section=KIND_INPUT[kind][2], session=request.acting_session, now=now,
                accreditation_reader=DatabaseAccreditationReader())
            restricted = authorization_is_restricted(auth, ranch_id)
            links = queue_links(data)
            safe_error, http_status = cutoff_error, 403 if cutoff_error else 202
            if cutoff_error is None and access.allowed and not restricted:
                if links and dependency_rejected(request.user, ranch_id, links):
                    safe_error = {'code': 'VALIDATION_ERROR', 'http_status': 400, 'details': [
                        {'field': 'depends_on_operation_ids', 'code': 'INVALID_VALUE',
                         'message': 'Se rechazó una captura necesaria para esta operación.'}]}
                    http_status = 400
                else:
                    validate_references(data, auth)
            review_data = {'kind': kind, 'ranch_id': str(ranch_id),
                'resource_id': str(data['resource_id']) if data['resource_id'] else None,
                'fecha_efectiva': data['fecha_efectiva'].isoformat(), 'payload': data['payload']}
            if safe_error is None:
                from apps.core.domain import json_data
                review_data['capture_context'] = json_data(context)
            op = None
            conflict_detail = None
            review_reasons = []
            if (safe_error is None and not restricted and may_apply(auth, ranch_id, interval, access, now, context)
                    and not crosses_birth_cutoff(kind, ranch, interval)):
                try:
                    # A known business rejection rolls back facts before its durable receipt.
                    with transaction.atomic():
                        from .conflicts import prepare_capture
                        execution = prepare_capture(request.user, data)
                        captured = interval[0] + (interval[1] - interval[0]) / 2
                        result, http_status = apply_capture(request, execution, captured_at=captured)
                        op = Operacion.objects.get(author=request.user, operation_id=data['operation_id'])
                        # A disjoint-field merge rebases execution only; retain
                        # the exact submitted identity for every later replay.
                        op.base_version = data['base_version']
                        op.normalized_fingerprint = fingerprint
                        if http_status == 202:
                            op.status = 'UNDER_REVIEW'
                        else:
                            op.accepted_at = timezone.now()
                        if not op.response_data:
                            op.response_data = result
                        op.save(update_fields=['status', 'response_data', 'base_version', 'normalized_fingerprint', 'accepted_at'])
                except APIException as exc:
                    conflict_detail = getattr(exc, 'conflict', None)
                    if exc.status_code not in (400, 403, 404, 409):
                        raise
                    if exc.status_code == 403:
                        review_reasons.append('access_changed_during_delivery')
                        http_status = 202
                    else:
                        http_status = 409 if exc.status_code == 409 else 400
                        durable = getattr(exc, 'operation', None)
                        if durable is not None and durable.safe_error:
                            # A birth wrapper may already have classified the
                            # rejection before this savepoint rolls it back.
                            # Retain its public code instead of the subclass's
                            # generic default_code (for example folio conflict).
                            safe_error = dict(durable.safe_error)
                        else:
                            exception = ValidationError() if exc.status_code == 404 else exc
                            error_response = api_exception_handler(exception, {'request': request})
                            safe_error = error_response.data['error']
                        safe_error = {**safe_error, 'http_status': http_status}
            else:
                review_reasons.append('historical_or_uncertain_capture')
            if interval is None:
                review_reasons.append('time_continuity_uncertain')
            if not access.allowed or access.access_revision != auth.access_revision:
                review_reasons.append('access_revision_changed')
            try:
                with transaction.atomic():
                    if op is None:
                        op = Operacion.objects.create(operation_id=data['operation_id'], author=request.user,
                            device_id=request.auth.device_id, ranch_id=ranch_id, kind=operation_kind,
                            normalized_fingerprint=fingerprint,
                            status=('CONFLICT' if http_status == 409 else 'REJECTED') if safe_error else 'UNDER_REVIEW',
                            received_at=timezone.now(), base_version=data['base_version'],
                            resource_id=data['resource_id'], offline_authorization=auth, safe_error=safe_error,
                            response_data={'review_data': review_data if cutoff_error is None else None,
                                           'conflict': conflict_detail})
                    op.device_id, op.offline_authorization = request.auth.device_id, auth
                    op.queue_links = links
                    op.declared_evidence = data.get('declared_evidence', [])
                    from .idempotency import business_evidence_pending
                    op.pending_evidence = business_evidence_pending(op)
                    if op.pending_evidence and op.status == 'CONFIRMED':
                        op.status = 'EVIDENCE_PENDING'
                    op.declared_client_at, op.server_reference_at = declared, reference
                    capture_is_accredited = (interval is not None and not clock_skewed
                        and not crosses_birth_cutoff(kind, ranch, interval)
                        and not crosses_permission_cutoff(auth, ranch_id, interval))
                    op.capture_contrastada_at = capture_midpoint if capture_is_accredited else None
                    op.capture_window_start_at = interval[0] if interval else None
                    op.capture_window_end_at = interval[1] if interval else None
                    op.temporal_review_reason = (
                        'CLOCK_SKEW' if clock_skewed else
                        'TIME_UNVERIFIABLE' if interval is None else
                        'MONTH_CUTOFF_CROSSED' if crosses_birth_cutoff(kind, ranch, interval) else
                        'PERMISSION_CUTOFF_CROSSED' if crosses_permission_cutoff(auth, ranch_id, interval) else
                        'AFFILIATION_CHANGED' if affiliation_permission_changed(auth, ranch_id, now) else
                        'PERMISSION_CHANGED' if (not access.allowed or access.access_revision != auth.access_revision) else ''
                    )
                    op.monotonic_elapsed_ms = context.get('monotonic_elapsed_ms')
                    op.boot_context_id, op.time_confidence = context.get('boot_context_id'), context.get('time_confidence')
                    op.save(update_fields=['device_id', 'offline_authorization', 'declared_client_at',
                        'server_reference_at', 'monotonic_elapsed_ms', 'boot_context_id', 'time_confidence',
                        'capture_contrastada_at', 'capture_window_start_at', 'capture_window_end_at',
                        'temporal_review_reason', 'pending_evidence', 'queue_links', 'declared_evidence', 'status', 'updated_at'])
                    if restricted:
                        review_reasons.extend(('restricted_channel', 'purge_local_copy_after_durable_receipt'))
                    registrar_auditoria(ambito=ambito_rancho(ranch), recurso=op, accion='CREATE',
                        actor=request.user, operacion=op, despues={'operation_id': str(op.operation_id),
                            'authorization_id': str(auth.pk), 'kind': kind, 'ranch_id': str(ranch_id),
                            'resource_id': review_data['resource_id'], 'fecha_efectiva': review_data['fecha_efectiva'],
                            'status': op.status, 'review_reasons': review_reasons}, version_despues=1)
            except IntegrityError:
                if op is not None:
                    raise
                existing = Operacion.objects.filter(author=request.user, operation_id=data['operation_id']).first()
                if existing is None:
                    raise
                if not matches_sync_operation(existing, data):
                    raise IdempotencyConflict()
                return receipt_response(existing, terminal_status(existing), request, restricted=restricted)
        return receipt_response(op, http_status, request)


class OperationReceiptView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def get(self, request, operation_id):
        from .restricted import require_active_account
        require_active_account(request)
        op = Operacion.objects.filter(author=request.user, operation_id=operation_id).first()
        if op is None:
            raise Http404
        return receipt_response(op, 200, request)


class HistoricalReviewListView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        from apps.core.domain import UUID4Field
        from apps.core.pagination import StrictPageNumberPagination
        from .idempotency import ONLINE_KINDS
        from .reviews import require_reviewer, review_summary
        field = UUID4Field()
        self.query_param_validators = {'ranch_id': field.run_validation}
        ranch_id = field.run_validation(request.query_params.get('ranch_id'))
        allowed = []
        for kind in KIND_INPUT:
            try:
                require_reviewer(request.user, ranch_id, kind)
            except (PermissionDenied, Http404):
                continue
            except APIException as exc:
                if exc.status_code == 404:
                    continue
                raise
            allowed.append(ONLINE_KINDS[kind])
        if not allowed:
            raise Http404
        candidates = Operacion.objects.filter(ranch_id=ranch_id, offline_authorization__isnull=False,
            status='UNDER_REVIEW', kind__in=allowed, response_data__review_data__kind__isnull=False,
            reviewed_capture_at__isnull=True).select_related('author').order_by('received_at', 'pk')
        paginator = StrictPageNumberPagination()
        page = paginator.paginate_queryset(candidates, request, view=self)
        return paginator.get_paginated_response([review_summary(row) for row in page])


class HistoricalReviewResolveView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request, review_id):
        from .reviews import ReviewDecision, resolve_review
        incoming = ReviewDecision(data=request.data)
        incoming.is_valid(raise_exception=True)
        return Response({'success': True, 'data': resolve_review(request, review_id, incoming.validated_data),
                         'meta': {}})


class ConflictListView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        from apps.core.domain import UUID4Field
        from apps.core.pagination import StrictPageNumberPagination
        from .conflicts import conflict_data, may_read

        field = UUID4Field()
        self.query_param_validators = {'ranch_id': field.run_validation}
        ranch_filter = request.query_params.get('ranch_id')
        candidates = Operacion.objects.filter(status='CONFLICT').order_by('-received_at', 'pk')
        if ranch_filter is not None:
            candidates = candidates.filter(ranch_id=field.run_validation(ranch_filter))
        allowed = [row.pk for row in candidates if may_read(request, row)]
        paginator = StrictPageNumberPagination()
        page = paginator.paginate_queryset(candidates.filter(pk__in=allowed), request, view=self)
        return paginator.get_paginated_response([conflict_data(row) for row in page])


class ConflictResolveView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request, operation_id):
        from .conflicts import ResolutionInput, resolve_conflict
        incoming = ResolutionInput(data=request.data)
        incoming.is_valid(raise_exception=True)
        return Response({'success': True, 'data': resolve_conflict(request, operation_id, incoming.validated_data),
                         'meta': {}})
