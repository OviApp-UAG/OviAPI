"""Partial transport batches; business units and acknowledgements stay atomic."""
from uuid import UUID, uuid4

from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import APIException
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.authentication import OviJWTAuthentication
from apps.accounts.access_policy import PermissionCode, Scope, ScopeKind, evaluate_access
from apps.accounts.credentials import DatabaseAccreditationReader
from apps.accounts.serializers import StrictSerializer
from apps.core.domain import UUID4Field
from .inputs import OperationsInput
from .idempotency import receipt_status
from .models import Operacion
from .queue_links import DependencyPending


class OperationsBatchInput(StrictSerializer):
    batch_id = UUID4Field(required=False)
    operations = serializers.ListField(child=serializers.DictField(), min_length=1, max_length=100)


class OperationsBatchView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def post(self, request):
        from .views import OperationsView
        from .restricted import require_active_account
        require_active_account(request)
        incoming = OperationsBatchInput(data=request.data)
        incoming.is_valid(raise_exception=True)
        results = []
        for raw in incoming.validated_data['operations']:
            try:
                candidate = UUID(raw['operation_id'])
                operation_id = str(candidate) if candidate.version == 4 else None
            except (AttributeError, KeyError, TypeError, ValueError):
                operation_id = None
            try:
                item = OperationsInput(data=raw)
                item.is_valid(raise_exception=True)
                # An item is a complete birth/offspring or sanitary membership
                # unit; failure cannot roll back previously committed items.
                with transaction.atomic():
                    response = OperationsView().process_operation(request, item.validated_data)
                receipt = dict((response.data.get('meta') or {}).get('receipt') or response.data.get('data') or {})
                receipt['http_status'] = response.status_code
                results.append(receipt)
            except DependencyPending:
                results.append({'operation_id': operation_id, 'status': 'WAITING',
                                'http_status': 409, 'error': {'code': 'STATE_CONFLICT'}})
            except APIException as exc:
                if exc.status_code >= 500 or exc.status_code == 401:
                    raise
                code = {400: 'VALIDATION_ERROR', 403: 'PERMISSION_DENIED', 404: 'NOT_FOUND',
                        409: 'VERSION_CONFLICT', 429: 'RATE_LIMITED'}.get(exc.status_code, 'INVALID_REQUEST')
                if exc.status_code == 409 and getattr(exc, 'default_code', None) == 'IDEMPOTENCY_CONFLICT':
                    code = 'IDEMPOTENCY_CONFLICT'
                # Do not include payloads, arbitrary exception messages, or
                # field values in transport-level rejected-item receipts.
                results.append({'operation_id': operation_id,
                    'status': 'CONFLICT' if exc.status_code == 409 else 'REJECTED',
                    'http_status': exc.status_code, 'error': {'code': code}})
        counts = {name: 0 for name in ('confirmed', 'under_review', 'evidence_pending', 'conflict', 'rejected', 'waiting')}
        for result in results:
            key = str(result.get('status', '')).lower()
            if key in counts:
                counts[key] += 1
        complete = counts['confirmed'] == len(results)
        return Response({'success': True, 'data': {
            'batch_id': str(incoming.validated_data.get('batch_id') or uuid4()),
            'status': 'COMPLETE' if complete else 'PARTIAL', 'is_complete': complete,
            'total': len(results), **counts, 'results': results}, 'meta': {}})


class PendingSummaryView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)

    def get(self, request):
        from .conflicts import READ_PERMISSION
        from .restricted import delivery_is_restricted
        # Confirmed business units can still lack evidence. Recompute from the
        # authoritative resources so an uploaded photo never creates a new fact
        # and a GET never has to mutate the operation to refresh its status.
        candidates = Operacion.objects.filter(author=request.user, ranch__isnull=False,
            status__in=('RECEIVED', 'UNDER_REVIEW', 'EVIDENCE_PENDING', 'CONFLICT', 'CONFIRMED')).select_related(
                'offline_authorization')
        grouped = {}
        for operation in candidates.iterator():
            effective_status = receipt_status(operation)
            if effective_status == 'CONFIRMED' or delivery_is_restricted(operation):
                continue
            permission, section = READ_PERMISSION.get(operation.kind, (None, None))
            if permission is None or not evaluate_access(request.user,
                    Scope(ScopeKind.RANCH, operation.ranch_id), permission, section=section,
                    session=request.acting_session, accreditation_reader=DatabaseAccreditationReader()).allowed:
                continue
            key = str(operation.ranch_id)
            row = grouped.setdefault(key, {'ranch_id': key, 'count': 0,
                'under_review': 0, 'evidence_pending': 0, 'conflict': 0, 'received': 0})
            row['count'] += 1
            if effective_status.lower() in row:
                row[effective_status.lower()] += 1
        return Response({'success': True, 'data': [grouped[key] for key in sorted(grouped)], 'meta': {}})
