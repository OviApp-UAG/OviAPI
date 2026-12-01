from rest_framework.response import Response
from apps.accounts.serializers import StrictSerializer
from apps.core.domain import DomainAPIView, session_device
from apps.core.pagination import StrictPageNumberPagination
from apps.ranches.views import options
from . import duplicates, reservations
from .serializers import BirthInput, DuplicateResolveInput
from .births import submit
from apps.core.responses import request_id_for


class BirthsView(DomainAPIView):
    def post(self, request, ranch_id):
        values = self.input(BirthInput)
        body, status = submit(request.user, ranch_id, values, session_device(request), request_id_for(request))
        return Response(body, status=status)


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
        duplicates.authorize(request.user, ranch_id)
        rows = duplicates.suspected_reviews(ranch_id)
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
        return paginator.get_paginated_response(duplicates.reviews_data(page))


class DuplicateReviewResolveView(DomainAPIView):
    def post(self, request, ranch_id, review_id):
        values = self.input(DuplicateResolveInput)
        return Response(duplicates.resolve(
            request.user, ranch_id, review_id, values, session_device(request), request_id_for(request)))
