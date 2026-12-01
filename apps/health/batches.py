from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response
from apps.accounts.access_policy import PermissionCode as P
from apps.accounts.serializers import StrictSerializer, NameField
from apps.core.domain import DomainAPIView, UUID4Field, actor_stay, metadata, require_responsible, write_operation
from apps.core.responses import request_id_for
from .serializers import TreatmentInput
from .services import create_treatment


from .batch_models import TreatmentBatch, TreatmentBatchMember


class ExcludedInput(StrictSerializer):
    animal_id = UUID4Field()
    motivo = NameField(min_length=10, max_length=1000)


class TreatmentBatchInput(TreatmentInput):
    animal_ids = serializers.ListField(child=UUID4Field(), min_length=1, max_length=5000)
    excluded_animal_ids = serializers.ListField(child=ExcludedInput(), required=False, max_length=5000)

    def validate(self, values):
        values = super().validate(values)
        included = values['animal_ids']
        excluded = [item['animal_id'] for item in values.get('excluded_animal_ids', [])]
        if len(set(included + excluded)) != len(included + excluded):
            raise serializers.ValidationError('No repitas animales ni incluyas un excluido como aplicado.')
        return values


def create_batch(actor, ranch, values, *, authority=None, resolve_responsible=require_responsible):
    responsible = resolve_responsible(ranch.pk, values['responsable_id'])
    row = TreatmentBatch.objects.create(**metadata(actor), ranch=ranch,
        effective_date=values['fecha_efectiva'], responsible=responsible)
    results = []
    excluded = {item['animal_id']: item['motivo'] for item in values.get('excluded_animal_ids', [])}
    for animal_id in sorted(values['animal_ids'] + list(excluded), key=str):
        stay = actor_stay(authority or actor, ranch.pk, animal_id, P.HEALTH_CAPTURE, on=values['fecha_efectiva'], lock=True, section='HEALTH')
        application = None
        if animal_id not in excluded:
            application, _ = create_treatment(actor, ranch, animal_id, values,
                authority=authority, resolve_responsible=resolve_responsible)
        TreatmentBatchMember.objects.create(**metadata(actor), batch=row, animal=stay.animal, stay=stay,
            application=application, excluded_reason=excluded.get(animal_id, ''))
        results.append({'animal_id': str(animal_id), 'included': application is not None,
            'application_id': str(application.pk) if application else None, 'motivo': excluded.get(animal_id)})
    return row, {'id': str(row.pk), 'version': row.version, 'members': results}


class TreatmentBatchesView(DomainAPIView):
    def post(self, request, ranch_id):
        values = self.input(TreatmentBatchInput)
        return Response(write_operation(request.user, ranch_id, P.HEALTH_CAPTURE, values,
            'TREATMENT_BATCH_CREATE', str(ranch_id), request_id_for(request),
            lambda ranch: create_batch(request.user, ranch, values), section='HEALTH'), status=201)
