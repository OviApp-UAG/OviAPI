from rest_framework.response import Response
from apps.accounts.serializers import StrictSerializer
from apps.core.domain import DomainAPIView, session_device
from . import reservations
from .serializers import BirthInput
from .births import submit, DurableBirthError, receipt_for
from apps.core.responses import request_id_for


class BirthsView(DomainAPIView):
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
