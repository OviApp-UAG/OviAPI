from uuid import uuid4
from rest_framework import serializers
from rest_framework.exceptions import ValidationError, NotFound
from rest_framework.response import Response
from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import StrictSerializer, NameField
from apps.core.domain import Command, DomainAPIView, UUID4Field, PositiveInteger, StrictNumber, StrictDate, actor_stay, metadata, require_responsible, ranch_today, write_operation
from apps.core.domain import TimeWithZoneField, effective_time
from apps.core.exceptions import StateConflict, VersionConflict
from apps.core.responses import request_id_for
from .domain_models import AnimalFact
from .models import Corral, Medicion


class WeaningChild(StrictSerializer):
    animal_id = UUID4Field()
    version = PositiveInteger(min_value=1)
    peso_kg = StrictNumber(max_digits=6, decimal_places=2, min_value=0.01, required=False, allow_null=True)
    sin_peso_motivo = NameField(min_length=10, max_length=1000, required=False)
    corral_id = UUID4Field(required=False, allow_null=True)

    def validate(self, values):
        if values.get('peso_kg') is None and not values.get('sin_peso_motivo'):
            raise serializers.ValidationError('Sin peso, indica el motivo de la falta de medición.')
        return values


class WeaningInput(Command):
    fecha_efectiva = StrictDate()
    hora_efectiva = TimeWithZoneField(required=False, allow_null=True)
    responsable_id = UUID4Field()
    crias = serializers.ListField(child=WeaningChild(), min_length=1, max_length=100)


def create_weaning(actor, ranch, values, *, authority=None, resolve_responsible=require_responsible):
    ids = [child['animal_id'] for child in values['crias']]
    if len(ids) != len(set(ids)):
        raise ValidationError({'crias': 'No repitas animales.'})
    if values['fecha_efectiva'] > ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'La fecha no puede ser futura.'})
    responsible = resolve_responsible(ranch.pk, values['responsable_id'])
    facts, group = [], uuid4()
    for child in sorted(values['crias'], key=lambda item: str(item['animal_id'])):
        stay = actor_stay(authority or actor, ranch.pk, child['animal_id'], PermissionCode.ANIMAL_CAPTURE, on=values['fecha_efectiva'], lock=True)
        if stay.animal.version != child['version']:
            raise VersionConflict()
        if stay.facts.filter(kind__in=['WEANING', 'DEATH', 'EXIT'], annulled=False, effective_date__lte=values['fecha_efectiva']).exists():
            raise StateConflict()
        corral = None
        if child.get('corral_id'):
            corral = Corral.objects.filter(pk=child['corral_id'], ranch=ranch, active=True).first()
            if corral is None:
                raise NotFound()
        fact = AnimalFact.objects.create(**metadata(actor), animal=stay.animal, stay=stay, kind='WEANING',
            effective_date=values['fecha_efectiva'], responsible=responsible, group_id=group,
            effective_time=effective_time(values['fecha_efectiva'], values.get('hora_efectiva')),
            reason=child.get('sin_peso_motivo', ''))
        if child.get('peso_kg') is not None:
            Medicion.objects.create(**metadata(actor), animal=stay.animal, stay=stay, type='WEIGHT', unit='kg',
                value=child['peso_kg'], effective_date=values['fecha_efectiva'], responsible=responsible)
        if 'corral_id' in child:
            stay.corral = corral
            stay.save(update_fields=['corral', 'updated_at'])
        stay.animal.version += 1
        stay.animal.save(update_fields=['version', 'updated_at'])
        facts.append(fact)
    return facts[0], {'id': str(facts[0].pk), 'version': 1, 'fecha_efectiva': values['fecha_efectiva'], 'crias': values['crias']}


class WeaningsView(DomainAPIView):
    def post(self, request, ranch_id):
        from .weaning_config import confirm_weaning

        values = self.input(WeaningInput)
        return Response(write_operation(request.user, ranch_id, PermissionCode.ANIMAL_CAPTURE, values,
            'WEANING_CREATE', str(ranch_id), request_id_for(request), lambda ranch: confirm_weaning(request.user, ranch, values)), status=201)
