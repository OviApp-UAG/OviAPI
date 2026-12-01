"""Scoped correction requests and the admission of institutional birth captures."""
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied
from rest_framework.response import Response
from apps.accounts.serializers import NameField
from apps.accounts.access_policy import PermissionCode
from apps.core.domain import Command, DomainAPIView, PositiveInteger, require_access, session_device
from apps.core.responses import request_id_for
from apps.ranches.services import operation_replay, confirm_operation, lock_ranch, audit_snapshot
from apps.ranches.views import options
from django.db import transaction
from . import consolidation, duplicates
from .correction_models import AnimalConsolidationRequest
from .reservation_models import BirthReview
from .serializers import InstitutionalResolveInput


def durable_response(actor, values, result, status=200):
    from apps.synchronization.models import Operacion
    from apps.accounts.serializers import instant
    operation = Operacion.objects.get(author=actor, operation_id=values['operation_id'])
    receipt = {'operation_id': str(operation.operation_id), 'status': operation.status,
        'received_at': instant(operation.received_at), 'resource_id': str(operation.resource_id),
        'resource_version': operation.resource_version}
    return Response({'success': True, 'data': result, 'meta': {'receipt': receipt}}, status=status)


def visible_requests(actor, ranch_id):
    try:
        duplicates.authorize(actor, ranch_id, section='FILIATION')
        return AnimalConsolidationRequest.objects.filter(ranch_id=ranch_id)
    except APIException as exc:
        if exc.status_code not in (403, 404):
            raise
        require_access(actor, ranch_id, PermissionCode.CORRECTION_REQUEST, section='FILIATION')
        return AnimalConsolidationRequest.objects.filter(ranch_id=ranch_id, created_by=actor)


class ConsolidationCollectionView(DomainAPIView):
    filters = {'status': options(['PENDING', 'APPROVED', 'REJECTED', 'CANCELLED']),
        'kind': options(['ANIMAL_CONSOLIDATION'])}

    def get(self, request, ranch_id):
        rows = visible_requests(request.user, ranch_id)
        if request.query_params.get('status'):
            rows = rows.filter(status=request.query_params['status'])
        return self.list_page([consolidation.data(row) for row in rows.select_related('created_by', 'resolved_by')])

    def post(self, request, ranch_id):
        values = self.input(consolidation.ConsolidationInput)
        return durable_response(request.user, values,
            consolidation.create(request.user, ranch_id, values, request_id_for(request)), status=201)


class ConsolidationDetailView(DomainAPIView):
    def get(self, request, ranch_id, correction_id):
        row = visible_requests(request.user, ranch_id).filter(pk=correction_id).first()
        if row is None:
            raise NotFound()
        return Response(consolidation.data(row))


class ConsolidationResolveView(DomainAPIView):
    def post(self, request, ranch_id, correction_id):
        values = self.input(consolidation.ConsolidationResolveInput)
        return durable_response(request.user, values, consolidation.resolve(request.user, ranch_id, correction_id,
            values, request_id_for(request)))


class CancelInput(Command):
    base_version = PositiveInteger(min_value=1)
    motivo = NameField(min_length=10, max_length=1000)


class ConsolidationCancelView(DomainAPIView):
    @transaction.atomic
    def post(self, request, ranch_id, correction_id):
        from apps.core.exceptions import StateConflict, VersionConflict
        values = self.input(CancelInput)
        fingerprint, replay = operation_replay(request.user, 'ANIMAL_CONSOLIDATION_CANCEL', values, str(correction_id))
        ranch = lock_ranch(ranch_id)
        require_access(request.user, ranch_id, PermissionCode.CORRECTION_REQUEST, section='FILIATION')
        row = AnimalConsolidationRequest.objects.select_for_update().filter(
            pk=correction_id, ranch=ranch, created_by=request.user).first()
        if row is None:
            raise NotFound()
        if replay is not None:
            return durable_response(request.user, values, replay)
        if row.status != 'PENDING':
            raise StateConflict()
        if row.version != values['base_version']:
            raise VersionConflict()
        before = consolidation.data(row)
        row.status, row.version, row.updated_by = 'CANCELLED', row.version + 1, request.user
        row.save()
        result = consolidation.data(row)
        operation = confirm_operation(request.user, ranch, 'ANIMAL_CONSOLIDATION_CANCEL', values, fingerprint, row, result)
        audit_snapshot(row, 'CANCEL', request.user, ranch, operation, request_id_for(request), result,
            before=before, motivo=values['motivo'])
        return durable_response(request.user, values, result)


class InstitutionalReviewsView(DomainAPIView):
    def get(self, request, ranch_id):
        duplicates.authorize(request.user, ranch_id)
        rows = BirthReview.objects.filter(ranch_id=ranch_id, status='UNDER_REVIEW',
            reason__in=['INSTITUTIONAL_REVIEW', 'AFFILIATION_ENDED_OWNER_REVIEW'])
        return self.list_page([{'id': str(row.pk), 'version': row.version, 'status': row.status,
            'created_at': row.created_at, 'motivo_revision': row.reason, 'captura': row.payload} for row in rows])


class InstitutionalReviewResolveView(DomainAPIView):
    def post(self, request, ranch_id, review_id):
        values = self.input(InstitutionalResolveInput)
        return durable_response(request.user, values, duplicates.resolve_institutional(request.user, ranch_id, review_id,
            values, session_device(request), request_id_for(request)))
