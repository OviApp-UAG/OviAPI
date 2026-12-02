from django.db.models import Prefetch
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import instant
from apps.animals.models import EstanciaAnimal
from apps.animals.projections import ProjectionContext, animal_data, detail_visibility, permitted_detail
from apps.auditing.history import project_event
from apps.auditing.models import Auditoria
from apps.core.domain import DomainAPIView, StrictDate, require_access, ranch_today
from apps.core.pagination import StrictPageNumberPagination

from .birth_corrections import birth_summary
from .models import CriaParto, Parto


def birth_rows(actor, ranch_id):
    require_access(actor, ranch_id, PermissionCode.BIRTH_READ, section='BIRTHS')
    children = CriaParto.objects.exclude(animal__registry_status='ANNULLED').order_by('pk')
    return Parto.objects.filter(ranch_id=ranch_id).select_related('ranch', 'responsible', 'created_by').prefetch_related(
        Prefetch('crias', queryset=children, to_attr='effective_children'),
    )


def birth_visibility(actor, ranch_id):
    visibility = detail_visibility(actor, ranch_id)
    try:
        require_access(actor, ranch_id, PermissionCode.ANIMAL_READ, section='IDENTIFICATION')
    except (NotFound, PermissionDenied):
        return visibility
    return visibility | {'IDENTIFICATION'}


def birth_data(births, actor, ranch_id, visibility):
    results = [{**birth_summary(birth, ()), 'registration_kind': birth.registration_kind,
                'captured_at': instant(birth.captured_at)} for birth in births]
    if 'REPRODUCTION' not in visibility:
        for result in results:
            result.pop('gestacion_id')
    if not births:
        return results
    if 'IDENTIFICATION' not in visibility:
        for result in results:
            result.pop('client_refs')
        return results

    child_ids = {child.animal_id for birth in births for child in birth.effective_children}
    stays = list(EstanciaAnimal.objects.filter(ranch_id=ranch_id, animal_id__in=child_ids, entry_reason='NACIMIENTO')
                 .exclude(status='ANNULLED').select_related('animal', 'ranch'))
    cut = ranch_today(births[0].ranch)
    context = ProjectionContext(stays, cut)
    projections = {stay.animal_id: permitted_detail(actor, ranch_id, animal_data(stay, cut, context), visibility)
                   for stay in stays}
    for birth, result in zip(births, results, strict=True):
        result['crias'] = [projections[child.animal_id] for child in birth.effective_children
                           if child.animal_id in projections]
    return results


class BirthListView(DomainAPIView):
    filters = {
        'madre_id': serializers.UUIDField().run_validation,
        'fecha_desde': StrictDate().run_validation,
        'fecha_hasta': StrictDate().run_validation,
        'status': serializers.ChoiceField(choices=Parto.STATUS_CHOICES).run_validation,
    }
    ordering = {'created_at': 'created_at', 'fecha_efectiva': 'effective_date'}

    def get(self, request, ranch_id):
        rows = birth_rows(request.user, ranch_id)
        params = {name: parse(request.query_params[name]) for name, parse in self.filters.items()
                  if name in request.query_params}
        if 'fecha_desde' in params and 'fecha_hasta' in params and params['fecha_desde'] > params['fecha_hasta']:
            raise ValidationError({'fecha_hasta': 'La fecha final no puede preceder a la inicial.'})
        fields = {'madre_id': 'mother_id', 'fecha_desde': 'effective_date__gte',
                  'fecha_hasta': 'effective_date__lte', 'status': 'status'}
        rows = rows.filter(**{fields[name]: value for name, value in params.items()})
        ordering = request.query_params.get('ordering', '-created_at')
        direction = '-' if ordering.startswith('-') else ''
        field = self.ordering.get(ordering.lstrip('-'), 'created_at')
        paginator = StrictPageNumberPagination()
        page = paginator.paginate_queryset(rows.order_by(direction + field, 'pk'), request, view=self)
        visibility = birth_visibility(request.user, ranch_id)
        return paginator.get_paginated_response(birth_data(page, request.user, ranch_id, visibility))


class BirthDetailView(DomainAPIView):
    def get(self, request, ranch_id, birth_id):
        if request.query_params:
            raise ValidationError({'query': 'La consulta de un parto no admite filtros.'})
        birth = birth_rows(request.user, ranch_id).filter(pk=birth_id).first()
        if birth is None:
            raise NotFound()
        visibility = birth_visibility(request.user, ranch_id)
        result, = birth_data([birth], request.user, ranch_id, visibility)
        events = Auditoria.objects.filter(scope=f'ranch:{ranch_id}', resource_type__iexact='PARTO',
                                          resource_id=birth_id).select_related('actor').order_by('recorded_at', 'pk')
        sections = {'BIRTHS'} | (visibility & {'REPRODUCTION', 'IDENTIFICATION'})
        result['history'] = [project_event(event, sections) for event in events]
        return Response(result)
