from rest_framework import serializers as drf
from rest_framework.response import Response

from apps.accounts.serializers import StrictCharField
from apps.core.domain import DomainAPIView
from apps.core.responses import request_id_for

from . import serializers as inputs
from .identification import correct_folio, identifier_rows
from .models import IdentificadorAnimal


class FolioCorrectionView(DomainAPIView):
    def post(self, request, ranch_id, animal_id):
        values = self.input(inputs.FolioCorrectionInput)
        return Response(correct_folio(request.user, ranch_id, animal_id, values, request_id_for(request)))


class AnimalIdentifiersView(DomainAPIView):
    ordering = {'created_at': 'created_at'}
    filters = {
        'tipo': StrictCharField(max_length=40).run_validation,
        'status': drf.ChoiceField(choices=[value for value, _ in IdentificadorAnimal.STATUS_CHOICES]).run_validation,
    }

    def get(self, request, ranch_id, animal_id):
        return self.list_page(identifier_rows(request.user, ranch_id, animal_id, request.query_params))
