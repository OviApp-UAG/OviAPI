from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response
from apps.accounts.access_policy import PermissionCode as P
from apps.accounts.serializers import NameField, StrictBooleanField, StrictCharField
from apps.core.domain import (Command, DomainAPIView, StrictDate, StrictNumber, UUID4Field,
    actor_stay, metadata, ranch_today, require_responsible, write_operation)
from apps.core.versioning import BaseVersionField
from apps.core.exceptions import VersionConflict, StateConflict
from apps.core.responses import request_id_for
from .models import Corral, Medicion
from .capture_models import CorralAssignment, WeightCapture, WeightMilestone


class WeightInput(Command):
    fecha_efectiva = StrictDate()
    responsable_id = UUID4Field()
    peso_kg = StrictNumber(max_digits=6, decimal_places=2, min_value=0.01, max_value=9999.99)
    hito = StrictCharField(max_length=40, required=False)
    valor_extraordinario_confirmado = StrictBooleanField(required=False)
    motivo = NameField(min_length=10, max_length=1000, required=False)


class WeightCorrectionInput(Command):
    base_version = BaseVersionField()
    fecha_efectiva = StrictDate(required=False)
    peso_kg = StrictNumber(max_digits=6, decimal_places=2, min_value=0.01, max_value=9999.99, required=False)
    motivo = NameField(min_length=10, max_length=1000)

    def validate(self, values):
        if not {'peso_kg', 'fecha_efectiva'} & values.keys():
            raise serializers.ValidationError('Indica el peso o la fecha que se quiere corregir.')
        return values


class CorralInput(Command):
    base_version = BaseVersionField()
    fecha_efectiva = StrictDate()
    responsable_id = UUID4Field()
    corral_id = UUID4Field(allow_null=True)
    motivo = NameField(min_length=10, max_length=1000, required=False)


def create_weight(actor, ranch, animal_id, values, *, authority=None, resolve_responsible=require_responsible):
    stay = actor_stay(authority or actor, ranch.pk, animal_id, P.MEASUREMENT_CAPTURE, on=values['fecha_efectiva'], lock=True)
    if values['fecha_efectiva'] > ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'La fecha no puede ser futura.'})
    if stay.facts.filter(kind__in=['DEATH', 'EXIT'], annulled=False, effective_date__lte=values['fecha_efectiva']).exists():
        raise StateConflict()
    milestone = None
    if values.get('hito'):
        milestone = WeightMilestone.objects.filter(pk=values['hito'], active=True).first()
        if milestone is None:
            raise ValidationError({'hito': 'Código de catálogo desconocido.'})
    responsible = resolve_responsible(ranch.pk, values['responsable_id'])
    row = Medicion.objects.create(**metadata(actor), animal=stay.animal, stay=stay, type='WEIGHT',
        value=values['peso_kg'], unit='kg', effective_date=values['fecha_efectiva'], responsible=responsible)
    WeightCapture.objects.create(**metadata(actor), measurement=row, milestone=milestone,
        extraordinary_confirmed=values.get('valor_extraordinario_confirmado', False), reason=values.get('motivo', ''))
    return row, {'id': str(row.pk), 'version': row.version, **{k: v for k, v in values.items() if k != 'operation_id'}}


def assign_corral(actor, ranch, animal_id, values, *, authority=None, resolve_responsible=require_responsible):
    stay = actor_stay(authority or actor, ranch.pk, animal_id, P.ANIMAL_CAPTURE, on=values['fecha_efectiva'], lock=True)
    if stay.animal.version != values['base_version']:
        raise VersionConflict()
    if (stay.status != 'OPEN' or stay.facts.filter(kind__in=['DEATH', 'EXIT'], annulled=False,
            effective_date__lte=values['fecha_efectiva']).exists()
            or CorralAssignment.objects.filter(stay=stay, effective_date__gt=values['fecha_efectiva']).exists()):
        raise StateConflict()
    if values['fecha_efectiva'] > ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'La fecha no puede ser futura.'})
    corral = None
    if values['corral_id']:
        corral = Corral.objects.filter(pk=values['corral_id'], ranch=ranch, active=True).first()
        if corral is None:
            raise NotFound()
    responsible = resolve_responsible(ranch.pk, values['responsable_id'])
    event = CorralAssignment.objects.create(**metadata(actor), animal=stay.animal, stay=stay,
        previous_corral=stay.corral, corral=corral, effective_date=values['fecha_efectiva'],
        responsible=responsible, reason=values.get('motivo', ''))
    stay.corral = corral
    stay.save(update_fields=['corral', 'updated_at'])
    stay.animal.version += 1
    stay.animal.save(update_fields=['version', 'updated_at'])
    result = {'id': str(stay.animal_id), 'version': stay.animal.version,
        'corral_id': str(corral.pk) if corral else None, 'event_id': str(event.pk)}
    return stay.animal, result, {'resource': event, 'after': {
        'animal_id': str(stay.animal_id), 'previous_corral_id': str(event.previous_corral_id) if event.previous_corral_id else None,
        'corral_id': result['corral_id'], 'effective_date': values['fecha_efectiva']}}


class WeightsView(DomainAPIView):
    def post(self, request, ranch_id, animal_id):
        values = self.input(WeightInput)
        return Response(write_operation(request.user, ranch_id, P.MEASUREMENT_CAPTURE, values,
            'WEIGHT_CREATE', str(animal_id), request_id_for(request),
            lambda ranch: create_weight(request.user, ranch, animal_id, values)), status=201)


class CorralAssignmentView(DomainAPIView):
    def post(self, request, ranch_id, animal_id):
        values = self.input(CorralInput)
        return Response(write_operation(request.user, ranch_id, P.ANIMAL_CAPTURE, values,
            'CORRAL_ASSIGNMENT', str(animal_id), request_id_for(request),
            lambda ranch: assign_corral(request.user, ranch, animal_id, values)), status=200)
