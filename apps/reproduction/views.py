from django.db.models import Case, Exists, F, OuterRef, Value, When
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied
from rest_framework.response import Response
from apps.accounts.serializers import StrictSerializer
from apps.accounts.access_policy import PermissionCode
from apps.core.domain import DomainAPIView, actor_stay, require_access, session_device, write_operation
from apps.core.pagination import StrictPageNumberPagination
from apps.ranches.views import options
from . import duplicates, reservations
from .serializers import BirthInput, DuplicateResolveInput
from .births import submit, DurableBirthError, receipt_for
from .birth_reads import BirthListView
from apps.core.responses import request_id_for
from .models import Gestacion, Parto
from .pregnancies import pregnancy_data
from .reproductive_events import PregnancyDiagnosisInput, create_diagnosis


class PregnanciesView(DomainAPIView):
    filters = {'status': options(dict(Gestacion.STATUS_CHOICES))}

    def get(self, request, ranch_id, animal_id):
        actor_stay(request.user, ranch_id, animal_id, PermissionCode.REPRODUCTION_READ, section='REPRODUCTION')
        try:
            require_access(request.user, ranch_id, PermissionCode.ANIMAL_READ, section='FILIATION')
            show_fathers = True
        except (NotFound, PermissionDenied):
            show_fathers = False
        births = Parto.objects.filter(pregnancy=OuterRef('pk'), status='CONFIRMED')
        rows = Gestacion.objects.filter(ranch_id=ranch_id, mother_id=animal_id).select_related('breeding_event').annotate(
            effective_status=Case(When(Exists(births), then=Value('ENDED_BY_BIRTH')), default=F('status')))
        if status := request.query_params.get('status'):
            rows = rows.filter(effective_status=status)
        paginator = StrictPageNumberPagination()
        ordering = 'created_at' if request.query_params.get('ordering') == 'created_at' else '-created_at'
        page = paginator.paginate_queryset(rows.order_by(ordering, 'pk'), request, view=self)
        return paginator.get_paginated_response(pregnancy_data(page, ranch_id, show_fathers=show_fathers))

    def post(self, request, ranch_id, animal_id):
        values = self.input(PregnancyDiagnosisInput)
        return Response(write_operation(request.user, ranch_id, PermissionCode.REPRODUCTION_VALIDATE_APTITUDE, values,
            'PREGNANCY_DIAGNOSIS_CREATE', str(animal_id), request_id_for(request),
            lambda ranch: create_diagnosis(request.user, ranch, animal_id, values), section='REPRODUCTION'), status=201)


class BirthsView(BirthListView):
    def post(self, request, ranch_id):
        values = self.input(BirthInput)
        try:
            body, status, receipt = submit(request.user, ranch_id, values, session_device(request), request_id_for(request))
        except DurableBirthError as exc:
            operation = exc.operation
            error = {key: value for key, value in operation.safe_error.items() if key != 'http_status'}
            response = Response({'success': False, 'error': error,
                'meta': {'request_id': request_id_for(request), 'receipt': receipt_for(operation)}}, status=exc.status_code)
            response._ovi_normalized_error = True
            return response
        # ADR-005: el resultado durable viaja con su acuse; el renderizador agrega `request_id`.
        return Response({'success': True, 'data': body, 'meta': {'receipt': receipt}}, status=status)


class ReservationView(DomainAPIView):
    def post(self, request, ranch_id, animal_id):
        self.input(StrictSerializer)
        return Response(reservations.reserve(request.user, ranch_id, animal_id, session_device(request)), status=201)


class ReservationHeartbeatView(DomainAPIView):
    def post(self, request, ranch_id, animal_id, reservation_id):
        self.input(StrictSerializer)
        return Response(reservations.heartbeat(request.user, ranch_id, animal_id, reservation_id, session_device(request)))


class ReservationReleaseView(DomainAPIView):
    def delete(self, request, ranch_id, animal_id, reservation_id):
        self.input(StrictSerializer)
        reservations.release(request.user, ranch_id, animal_id, reservation_id, session_device(request))
        return Response(status=204)


class DuplicateReviewsView(DomainAPIView):
    """Capturas de parto que coinciden con un envío anterior; ninguna tiene crías en el inventario."""
    filters = {'status': options(duplicates.DECISION_OF)}

    def get(self, request, ranch_id):
        affiliation = duplicates.authorize(request.user, ranch_id)
        rows = duplicates.suspected_reviews().filter(ranch_id=ranch_id)
        if affiliation is not None:
            rows = rows.filter(created_at__gte=affiliation.active_from)
        return self.reviews_page(request, rows)

    def reviews_page(self, request, rows, *, association_id=None):
        status = request.query_params.get('status')
        if status:
            rows = rows.filter(decision=duplicates.DECISION_OF[status])
        # El paginador valida `ordering` contra `self.ordering` (400 si no está); aquí solo se
        # traduce el nombre público, nunca se pasa el texto del cliente a la consulta.
        ordering = request.query_params.get('ordering', '-created_at')
        field = self.ordering.get(ordering.lstrip('-'), 'created_at')
        paginator = StrictPageNumberPagination()
        page = paginator.paginate_queryset(
            rows.order_by(('-' if ordering.startswith('-') else '') + field, 'pk'), request, view=self)
        data = duplicates.reviews_data(page, display_names=association_id is not None)
        if association_id is not None:
            for item, review in zip(data, page, strict=True):
                item.update(association_id=str(association_id), ranch_name=review.ranch.name,
                    madre_folio=review.mother_folio)
        return paginator.get_paginated_response(data)


class AssociationDuplicateReviewsView(DuplicateReviewsView):
    filters = {**DuplicateReviewsView.filters, 'ranch_id': serializers.UUIDField().run_validation}

    def get(self, request, association_id):
        affiliations = duplicates.institutional_affiliations(request.user, association_id)
        explicit_ranch = request.query_params.get('ranch_id')
        if explicit_ranch:
            ranch_id = self.filters['ranch_id'](explicit_ranch)
            affiliations = affiliations.filter(ranch_id=ranch_id)
            if not affiliations.exists():
                raise NotFound()
        rows = duplicates.suspected_reviews().select_related('ranch').annotate(
            mother_folio=duplicates.display_folio('mother_id'),
        ).filter(Exists(
            affiliations.filter(ranch_id=OuterRef('ranch_id'), active_from__lte=OuterRef('created_at')),
        ))
        return self.reviews_page(request, rows, association_id=association_id)


class DuplicateReviewResolveView(DomainAPIView):
    def post(self, request, ranch_id, review_id, association_id=None):
        values = self.input(DuplicateResolveInput)
        return Response(duplicates.resolve(
            request.user, ranch_id, review_id, values, session_device(request), request_id_for(request),
            expected_association_id=association_id))
