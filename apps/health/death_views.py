"""Rutas de muerte del contrato (DOC-002 §1.6.9): historial, captura, corrección y anulación."""
from rest_framework.response import Response

from apps.core.domain import DomainAPIView
from apps.core.responses import request_id_for

from . import deaths
from .views import FactView


class DeathsView(FactView):
    """GET lista las muertes del animal, anuladas marcadas; POST captura (sin foto)."""

    def get(self, request, ranch_id, animal_id):
        return self.list_page(deaths.deaths_of(request.user, ranch_id, animal_id))


class DeathCorrectionView(DomainAPIView):
    def post(self, request, ranch_id, animal_id, death_id):
        values = self.input(deaths.DeathCorrectionInput)
        return Response(deaths.correct_direct(request.user, ranch_id, animal_id, death_id, values, request_id_for(request)))


class DeathAnnulView(DomainAPIView):
    def post(self, request, ranch_id, animal_id, death_id):
        values = self.input(deaths.DeathAnnulInput)
        return Response(deaths.annul_direct(request.user, ranch_id, animal_id, death_id, values, request_id_for(request)))
