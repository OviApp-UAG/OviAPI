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
from django.db.models import Exists, OuterRef, Prefetch
from django.utils import timezone
from . import birth_requests, consolidation, duplicates
from .correction_models import AnimalConsolidationRequest, BirthCorrectionRequest

DEATH_KINDS = ['DEATH_CORRECTION', 'DEATH_ANNULMENT']
KINDS = ['ANIMAL_CONSOLIDATION', 'BIRTH_CORRECTION'] + DEATH_KINDS


def _death_request(ranch_id, correction_id):
    from apps.health.death_models import DeathCorrectionRequest
    return DeathCorrectionRequest.objects.filter(pk=correction_id, fact__stay__ranch_id=ranch_id).exists()
from .models import CriaParto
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
        affiliation = duplicates.authorize(actor, ranch_id, section='FILIATION')
        rows = AnimalConsolidationRequest.objects.filter(ranch_id=ranch_id)
        return rows.filter(created_at__gte=affiliation.active_from) if affiliation is not None else rows
    except APIException as exc:
        if exc.status_code not in (403, 404):
            raise
        require_access(actor, ranch_id, PermissionCode.CORRECTION_REQUEST, section='FILIATION')
        return AnimalConsolidationRequest.objects.filter(ranch_id=ranch_id, created_by=actor)


class ConsolidationCollectionView(DomainAPIView):
    filters = {'status': options(['PENDING', 'APPROVED', 'REJECTED', 'CANCELLED']),
        'kind': options(KINDS),
        'animal_id': serializers.UUIDField().run_validation}

    def get(self, request, ranch_id):
        from django.db.models import Q
        selected = request.query_params.get('kind')
        status = request.query_params.get('status')
        animal_id = request.query_params.get('animal_id')
        result, allowed, denied = [], False, None
        from apps.health import deaths
        for kind, query, project in [('ANIMAL_CONSOLIDATION', visible_requests, consolidation.data),
                                     ('BIRTH_CORRECTION', birth_requests.visible, birth_requests.data),
                                     ('DEATH', deaths.visible_requests, deaths.request_data)]:
            if selected and selected != kind and not (kind == 'DEATH' and selected in DEATH_KINDS):
                continue
            try:
                rows = query(request.user, ranch_id)
            except APIException as exc:
                if exc.status_code not in (403, 404):
                    raise
                denied = exc
                continue
            allowed = True
            if status:
                rows = rows.filter(status=status)
            if kind == 'DEATH' and selected:
                rows = rows.filter(kind=selected)
            if animal_id:
                condition = (Q(canonical_id=animal_id) | Q(duplicate_id=animal_id) if kind == 'ANIMAL_CONSOLIDATION'
                             else Q(fact__animal_id=animal_id) if kind == 'DEATH'
                             else Q(birth__mother_id=animal_id) | Q(birth__crias__animal_id=animal_id))
                rows = rows.filter(condition).distinct()
            result.extend(project(row) for row in rows.select_related('created_by', 'resolved_by'))
        if not allowed and denied:
            raise denied
        return self.list_page(result)

    def post(self, request, ranch_id):
        if isinstance(request.data, dict) and request.data.get('kind') in DEATH_KINDS:
            from apps.health import deaths
            values = self.input(deaths.DeathRequestInput)
            return durable_response(request.user, values,
                deaths.create_request(request.user, ranch_id, values, request_id_for(request)), status=201)
        if isinstance(request.data, dict) and request.data.get('kind') == 'BIRTH_CORRECTION':
            values = self.input(birth_requests.RequestInput)
            return durable_response(request.user, values,
                birth_requests.create(request.user, ranch_id, values, request_id_for(request)), status=201)
        values = self.input(consolidation.ConsolidationInput)
        return durable_response(request.user, values,
            consolidation.create(request.user, ranch_id, values, request_id_for(request)), status=201)


class ConsolidationDetailView(DomainAPIView):
    def get(self, request, ranch_id, correction_id):
        if _death_request(ranch_id, correction_id):
            from apps.health import deaths
            row = deaths.visible_requests(request.user, ranch_id).filter(pk=correction_id).first()
            if row is None:
                raise NotFound()
            return Response(deaths.request_data(row))
        if BirthCorrectionRequest.objects.filter(pk=correction_id, birth__ranch_id=ranch_id).exists():
            row = birth_requests.visible(request.user, ranch_id).filter(pk=correction_id).first()
            if row is None:
                raise NotFound()
            return Response(birth_requests.data(row))
        row = visible_requests(request.user, ranch_id).filter(pk=correction_id).first()
        if row is None:
            raise NotFound()
        return Response(consolidation.data(row))


class ConsolidationResolveView(DomainAPIView):
    def post(self, request, ranch_id, correction_id, association_id=None):
        values = self.input(consolidation.ConsolidationResolveInput)
        if _death_request(ranch_id, correction_id):
            from apps.health import deaths
            return durable_response(request.user, values, deaths.decide_request(request.user, ranch_id, correction_id,
                values, request_id_for(request), expected_association_id=association_id))
        if BirthCorrectionRequest.objects.filter(pk=correction_id, birth__ranch_id=ranch_id).exists():
            return durable_response(request.user, values,
                birth_requests.decide(request.user, ranch_id, correction_id, values, request_id_for(request),
                    expected_association_id=association_id))
        return durable_response(request.user, values, consolidation.resolve(request.user, ranch_id, correction_id,
            values, request_id_for(request), expected_association_id=association_id))


class CancelInput(Command):
    base_version = PositiveInteger(min_value=1)
    motivo = NameField(min_length=10, max_length=1000)


class ConsolidationCancelView(DomainAPIView):
    @transaction.atomic
    def post(self, request, ranch_id, correction_id):
        from apps.core.exceptions import StateConflict, VersionConflict
        values = self.input(CancelInput)
        if _death_request(ranch_id, correction_id):
            from apps.health import deaths
            return durable_response(request.user, values,
                deaths.decide_request(request.user, ranch_id, correction_id, values, request_id_for(request), cancel=True))
        if BirthCorrectionRequest.objects.filter(pk=correction_id, birth__ranch_id=ranch_id).exists():
            return durable_response(request.user, values,
                birth_requests.decide(request.user, ranch_id, correction_id, values, request_id_for(request), cancel=True))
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
        row.resolved_by = request.user
        row.resolved_at = timezone.now()
        row.decision_reason = values['motivo']
        row.save()
        result = consolidation.data(row)
        operation = confirm_operation(request.user, ranch, 'ANIMAL_CONSOLIDATION_CANCEL', values, fingerprint, row, result)
        audit_snapshot(row, 'CANCEL', request.user, ranch, operation, request_id_for(request), result,
            before=before, motivo=values['motivo'])
        return durable_response(request.user, values, result)


class AssociationCorrectionsView(DomainAPIView):
    filters = {'status': options(['PENDING', 'APPROVED', 'REJECTED', 'CANCELLED']),
        'kind': options(KINDS), 'ranch_id': serializers.UUIDField().run_validation}

    def get(self, request, association_id):
        affiliations = duplicates.institutional_affiliations(request.user, association_id)
        explicit_ranch = request.query_params.get('ranch_id')
        if explicit_ranch:
            affiliations = affiliations.filter(ranch_id=explicit_ranch)
            if not affiliations.exists():
                raise NotFound()
        result = []
        selected = request.query_params.get('kind')
        status = request.query_params.get('status')
        for affiliation in affiliations.select_related('ranch'):
            try:
                authorized = duplicates.authorize(request.user, affiliation.ranch_id, expected_association_id=association_id)
                if authorized.pk != affiliation.pk:
                    raise NotFound()
            except APIException as exc:
                if explicit_ranch or exc.status_code not in (403, 404):
                    raise
                continue
            if not selected or selected in DEATH_KINDS:
                from apps.health import deaths
                rows = deaths.institutional_rows(affiliation)
                rows = rows.filter(kind=selected) if selected else rows
                result.extend({**deaths.request_data(row), 'ranch_name': affiliation.ranch.name}
                              for row in (rows.filter(status=status) if status else rows))
            if selected in (None, 'BIRTH_CORRECTION'):
                offspring = CriaParto.objects.annotate(display_folio=duplicates.display_folio(
                    'animal_id', 'birth__ranch_id', at_opening=False))
                rows = BirthCorrectionRequest.objects.filter(affiliation=affiliation).select_related(
                    'birth', 'affiliation', 'created_by', 'resolved_by').annotate(
                    mother_folio=duplicates.display_folio('birth__mother_id', 'birth__ranch_id')).prefetch_related(
                    Prefetch('birth__crias', queryset=offspring, to_attr='display_offspring'))
                result.extend({
                    **birth_requests.data(row), 'ranch_name': affiliation.ranch.name,
                    'madre_folio': row.mother_folio, 'birth_date': row.birth.effective_date,
                    'child_folios': {str(child.animal_id): child.display_folio for child in row.birth.display_offspring
                        if child.display_folio},
                } for row in (rows.filter(status=status) if status else rows))
            if selected in (None, 'ANIMAL_CONSOLIDATION'):
                rows = AnimalConsolidationRequest.objects.filter(ranch_id=affiliation.ranch_id,
                    created_at__gte=affiliation.active_from).select_related('created_by', 'resolved_by').annotate(
                    canonical_folio=duplicates.display_folio('canonical_id'),
                    duplicate_folio=duplicates.display_folio('duplicate_id'))
                result.extend({
                    **consolidation.data(row), 'ranch_name': affiliation.ranch.name,
                    'canonical_folio': row.canonical_folio, 'duplicate_folio': row.duplicate_folio,
                    'requested_by_name': row.created_by.nombre if row.created_by_id else None,
                    'resolved_by_name': row.resolved_by.nombre if row.resolved_by_id else None,
                } for row in (rows.filter(status=status) if status else rows))
        return self.list_page(result)


def birth_review_data(row, association_id):
    return {'id': str(row.pk), 'version': row.version, 'status': row.status,
        'ranch_id': str(row.ranch_id), 'madre_id': str(row.mother_id),
        'association_id': str(association_id), 'ranch_name': row.ranch.name,
        'created_at': row.created_at, 'motivo_revision': row.reason, 'madre_folio': row.mother_folio,
        'captura': duplicates.capture_data(row, display_names=True)}


class InstitutionalReviewsView(DomainAPIView):
    def get(self, request, ranch_id):
        affiliation = duplicates.authorize(request.user, ranch_id)
        rows = BirthReview.objects.filter(ranch_id=ranch_id, status='UNDER_REVIEW',
            reason__in=['INSTITUTIONAL_REVIEW', 'AFFILIATION_ENDED_OWNER_REVIEW'])
        if affiliation is not None:
            rows = rows.filter(created_at__gte=affiliation.active_from, reason='INSTITUTIONAL_REVIEW')
        rows = rows.select_related('created_by')
        return self.list_page([{'id': str(row.pk), 'version': row.version, 'status': row.status,
            'created_at': row.created_at, 'motivo_revision': row.reason,
            'captura': duplicates.capture_data(row)} for row in rows])


class AssociationBirthReviewsView(DomainAPIView):
    def get(self, request, association_id):
        affiliations = duplicates.institutional_affiliations(request.user, association_id)
        rows = BirthReview.objects.filter(status='UNDER_REVIEW', reason='INSTITUTIONAL_REVIEW').filter(Exists(
            affiliations.filter(ranch_id=OuterRef('ranch_id'), active_from__lte=OuterRef('created_at')),
        )).select_related('created_by', 'ranch').annotate(mother_folio=duplicates.display_folio('mother_id'))
        return self.page(rows, lambda row: birth_review_data(row, association_id))


class InstitutionalReviewResolveView(DomainAPIView):
    def post(self, request, ranch_id, review_id, association_id=None):
        values = self.input(InstitutionalResolveInput)
        return durable_response(request.user, values, duplicates.resolve_institutional(request.user, ranch_id, review_id,
            values, session_device(request), request_id_for(request), expected_association_id=association_id))
