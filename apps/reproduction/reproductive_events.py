"""Empadre factual, diagnóstico veterinario y reporte de pérdida gestacional."""

from django.db.models import Exists, OuterRef, Q
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from apps.accounts.access_policy import PermissionCode as P
from apps.accounts.serializers import NameField
from apps.animals.domain_models import AnimalFact
from apps.animals.models import Animal, EstanciaAnimal
from apps.core.domain import (
    Command, DomainAPIView, StrictDate, TimeWithZoneField, UUID4Field, actor_stay, effective_time,
    json_data, metadata, ranch_today, require_access, require_responsible, write_operation,
)
from apps.core.exceptions import StateConflict
from apps.core.responses import request_id_for
from apps.ranches.services import base_data
from apps.storage.services import evidence_by_animal

from .correction_models import AnimalIdentityAlias
from .models import EventoReproductivo, Gestacion, Parto


SECTION = 'REPRODUCTION'
EVENT_FIELDS = {
    'BREEDING': ('madre_ids', 'semental_ids', 'fecha_inicio', 'fecha_fin', 'certeza', 'evidence_ids'),
    'DIAGNOSIS': ('animal_id', 'gestacion_id', 'breeding_event_id', 'fecha_diagnostico', 'resultado',
                  'observaciones', 'evidence_ids'),
    'PREGNANCY_LOSS': ('animal_id', 'gestacion_id', 'motivo', 'status'),
}


class BreedingEventInput(Command):
    madre_ids = serializers.ListField(child=UUID4Field(), min_length=1, max_length=5000)
    semental_ids = serializers.ListField(child=UUID4Field(), min_length=1, max_length=5000)
    fecha_inicio = StrictDate()
    fecha_fin = StrictDate(required=False, allow_null=True)
    responsable_id = UUID4Field()
    certeza = serializers.ChoiceField(choices=('DECLARED', 'DOCUMENTED'))
    evidence_ids = serializers.ListField(child=UUID4Field(), required=False, max_length=20)

    def validate(self, values):
        members = values['madre_ids'] + values['semental_ids']
        if len(set(members)) != len(members):
            raise serializers.ValidationError('No repitas participantes ni asignes dos roles al mismo animal.')
        if values.get('fecha_fin') and values['fecha_fin'] < values['fecha_inicio']:
            raise serializers.ValidationError({'fecha_fin': 'El final del empadre no puede anteceder al inicio.'})
        return values


class PregnancyDiagnosisInput(Command):
    breeding_event_id = UUID4Field(required=False, allow_null=True)
    fecha_diagnostico = StrictDate()
    responsable_id = UUID4Field()
    resultado = serializers.ChoiceField(choices=('CONFIRMED', 'NOT_CONFIRMED', 'INCONCLUSIVE'))
    observaciones = NameField(required=False, allow_null=True, max_length=1000)
    evidence_ids = serializers.ListField(child=UUID4Field(), required=False, max_length=20)


class PregnancyLossInput(Command):
    gestacion_id = UUID4Field()
    fecha_efectiva = StrictDate()
    hora_efectiva = TimeWithZoneField(required=False, allow_null=True)
    responsable_id = UUID4Field()
    motivo = NameField(required=False, allow_null=True, min_length=10, max_length=1000)
    valoracion_profesional_id = UUID4Field(required=False, allow_null=True)


def event_data(event):
    return {
        **base_data(event), 'tipo': event.type, 'fecha_efectiva': event.effective_date,
        'hora_efectiva': event.data.get('hora_efectiva'), 'responsable_id': event.responsible.public_id,
        'actor_id': event.created_by.public_id if event.created_by_id else None,
        **{key: event.data[key] for key in EVENT_FIELDS[event.type] if key in event.data},
    }


def _record_event(actor, ranch, responsible, kind, day, values):
    return EventoReproductivo.objects.create(
        **metadata(actor), ranch=ranch, responsible=responsible, type=kind, effective_date=day,
        effective_time=effective_time(day, values.get('hora_efectiva')), data=json_data(values),
    )


def _breeding_members(ranch, start, end, mothers, sires):
    member_ids = set(mothers) | set(sires)
    stays = EstanciaAnimal.objects.filter(
        ranch=ranch, animal_id__in=member_ids, entry_date__lte=start,
    ).exclude(status='ANNULLED').filter(Q(exit_date__isnull=True) | Q(exit_date__gte=end))
    animals = dict(Animal.objects.select_for_update().filter(
        pk__in=stays.values('animal_id'),
    ).exclude(
        Q(registry_status='ANNULLED') | Q(birth_date__gt=start),
    ).order_by('pk').values_list('pk', 'sex'))
    if any(animals.get(identity) != 'FEMALE' for identity in mothers):
        raise ValidationError({'madre_ids': 'Cada madre debe ser una hembra presente durante el empadre.'})
    if any(animals.get(identity) != 'MALE' for identity in sires):
        raise ValidationError({'semental_ids': 'Cada semental debe ser un macho presente durante el empadre.'})
    if AnimalIdentityAlias.objects.filter(duplicate_id__in=member_ids).exists() or AnimalFact.objects.filter(
        animal_id__in=member_ids, kind='DEATH', annulled=False, effective_date__lte=end,
    ).exists():
        raise StateConflict()


def create_breeding(actor, ranch, values):
    start = values['fecha_inicio']
    end = values.get('fecha_fin')
    if (end or start) > ranch_today(ranch):
        raise ValidationError({'fecha_fin' if end else 'fecha_inicio': 'El empadre realizado no puede ser futuro.'})
    mothers = values['madre_ids']
    sires = values['semental_ids']
    _breeding_members(ranch, start, end or start, mothers, sires)
    responsible = require_responsible(ranch.pk, values['responsable_id'])
    evidence_ids = values.get('evidence_ids', [])
    evidence_by_animal(ranch.pk, evidence_ids, ('FILIATION', 'CLINICAL'), mothers + sires)
    event = _record_event(actor, ranch, responsible, 'BREEDING', start, {
        'madre_ids': mothers, 'semental_ids': sires, 'fecha_inicio': start, 'fecha_fin': end,
        'certeza': values['certeza'], 'evidence_ids': evidence_ids,
    })
    Gestacion.objects.bulk_create([
        Gestacion(**metadata(actor), mother_id=identity, ranch=ranch, status='EXPOSED',
                  breeding_event=event, cohort_id=event.pk)
        for identity in mothers
    ])
    return event, event_data(event)


def _mother(actor, ranch, animal_id, day, permission, date_field, *, time=None):
    if day > ranch_today(ranch):
        raise ValidationError({date_field: 'El hecho realizado no puede ser futuro.'})
    stay = actor_stay(actor, ranch.pk, animal_id, permission, on=day, lock=True, section=SECTION)
    if (stay.animal.sex != 'FEMALE' or stay.animal.registry_status == 'ANNULLED' or
            stay.animal.birth_date and stay.animal.birth_date > day):
        raise ValidationError({'animal_id': 'El evento requiere una hembra con estancia vigente a la fecha.'})
    deaths = stay.animal.facts.filter(kind='DEATH', annulled=False, effective_date__lte=day)
    if time is not None:
        deaths = deaths.exclude(effective_date=day, effective_time__gt=time)
    if deaths.exists():
        raise StateConflict()


def create_diagnosis(actor, ranch, animal_id, values):
    day = values['fecha_diagnostico']
    permission = P.REPRODUCTION_VALIDATE_APTITUDE
    require_access(actor, ranch.pk, permission, professional=True, section=SECTION)
    _mother(actor, ranch, animal_id, day, permission, 'fecha_diagnostico')
    responsible = require_responsible(ranch.pk, values['responsable_id'])
    require_access(responsible, ranch.pk, permission, professional=True, section=SECTION)
    evidence_ids = values.get('evidence_ids', [])
    evidence_by_animal(ranch.pk, evidence_ids, ('CLINICAL',), (animal_id,))
    breeding_id = values.get('breeding_event_id')
    episode = None
    if breeding_id is not None:
        episode = Gestacion.objects.select_for_update(of=('self',)).select_related('breeding_event').filter(
            mother_id=animal_id, ranch=ranch, breeding_event_id=breeding_id,
            breeding_event__ranch=ranch, breeding_event__type='BREEDING',
        ).first()
        if episode is None:
            raise NotFound()
        if episode.breeding_event.effective_date > day:
            raise ValidationError({'fecha_diagnostico': 'El diagnóstico no puede anteceder al empadre.'})
        if episode.ended_at or episode.partos.filter(status='CONFIRMED', effective_date__lte=day).exists():
            raise StateConflict()
    confirmed = values['resultado'] == 'CONFIRMED'
    previous_births = Parto.objects.filter(pregnancy_id=OuterRef('pk'), status='CONFIRMED', effective_date__lte=day)
    if confirmed and (episode is None or episode.status != 'CONFIRMED') and Gestacion.objects.filter(
        ~Exists(previous_births), ranch=ranch, mother_id=animal_id, status='CONFIRMED',
    ).exists():
        raise StateConflict()
    if confirmed and episode is None:
        episode = Gestacion(mother_id=animal_id, ranch=ranch, **metadata(actor))

    event = _record_event(actor, ranch, responsible, 'DIAGNOSIS', day, {
        'animal_id': animal_id, 'gestacion_id': episode.pk if episode else None, 'breeding_event_id': breeding_id,
        'fecha_diagnostico': day, 'resultado': values['resultado'], 'observaciones': values.get('observaciones'),
        'evidence_ids': evidence_ids,
    })
    if episode is not None and episode.status != 'CONFIRMED':
        if episode.diagnosis_event_id and episode.diagnosis_event.effective_date > day:
            raise StateConflict()
        new = episode._state.adding
        episode.diagnosis_event = event
        if confirmed:
            episode.status = 'CONFIRMED'
        if not new:
            episode.version += 1
            episode.updated_by = actor
        episode.save()
    return event, event_data(event)


def report_pregnancy_loss(actor, ranch, animal_id, values):
    day = values['fecha_efectiva']
    _mother(actor, ranch, animal_id, day, P.REPRODUCTION_CAPTURE_EVENT, 'fecha_efectiva',
            time=effective_time(day, values.get('hora_efectiva')))
    episode = Gestacion.objects.select_for_update(of=('self',)).select_related(
        'breeding_event', 'diagnosis_event',
    ).filter(pk=values['gestacion_id'], mother_id=animal_id, ranch=ranch).first()
    if episode is None:
        raise NotFound()
    dates = [event.effective_date for event in (episode.breeding_event, episode.diagnosis_event) if event is not None]
    if dates and day < max(dates):
        raise ValidationError({'fecha_efectiva': 'El reporte no puede anteceder al episodio gestacional.'})
    if episode.ended_at or episode.partos.filter(status='CONFIRMED').exists():
        raise StateConflict()
    if values.get('valoracion_profesional_id'):
        raise ValidationError({'valoracion_profesional_id': 'No se pudo verificar una valoración de pérdida gestacional.'})
    responsible = require_responsible(ranch.pk, values['responsable_id'])
    event = _record_event(actor, ranch, responsible, 'PREGNANCY_LOSS', day, {
        'animal_id': animal_id, 'gestacion_id': episode.pk,
        'hora_efectiva': values.get('hora_efectiva'), 'motivo': values.get('motivo'),
        'status': 'UNDER_REVIEW',
    })
    return event, event_data(event)


class BreedingEventsView(DomainAPIView):
    filters = {'madre_id': UUID4Field().run_validation, 'fecha_desde': StrictDate().run_validation,
               'fecha_hasta': StrictDate().run_validation}

    def get(self, request, ranch_id):
        require_access(request.user, ranch_id, P.REPRODUCTION_READ, section=SECTION)
        rows = EventoReproductivo.objects.filter(ranch_id=ranch_id, type='BREEDING').select_related(
            'responsible', 'created_by',
        )
        mother = request.query_params.get('madre_id')
        start = request.query_params.get('fecha_desde')
        end = request.query_params.get('fecha_hasta')
        if start and end and start > end:
            raise ValidationError({'fecha_hasta': 'El final del intervalo no puede anteceder al inicio.'})
        if mother:
            rows = rows.filter(data__madre_ids__contains=[str(UUID4Field().run_validation(mother))])
        if start:
            rows = rows.filter(effective_date__gte=start)
        if end:
            rows = rows.filter(effective_date__lte=end)
        return self.page(rows, event_data)

    def post(self, request, ranch_id):
        values = self.input(BreedingEventInput)
        return Response(write_operation(request.user, ranch_id, P.REPRODUCTION_CAPTURE_EVENT, values,
            'BREEDING_EVENT_CREATE', None, request_id_for(request),
            lambda ranch: create_breeding(request.user, ranch, values), section=SECTION), status=201)


class PregnancyLossView(DomainAPIView):
    def post(self, request, ranch_id, animal_id):
        values = self.input(PregnancyLossInput)
        return Response(write_operation(request.user, ranch_id, P.REPRODUCTION_CAPTURE_EVENT, values,
            'PREGNANCY_LOSS_REPORT', str(animal_id), request_id_for(request),
            lambda ranch: report_pregnancy_loss(request.user, ranch, animal_id, values), section=SECTION), status=201)
