from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from apps.accounts.access_policy import PermissionCode as P
from apps.accounts.serializers import NameField, StrictBooleanField
from apps.core.domain import Command, DomainAPIView, metadata, require_access, write_operation
from apps.core.exceptions import StateConflict, VersionConflict
from apps.core.responses import request_id_for
from apps.core.versioning import BaseVersionField
from apps.ranches.services import require_ranch_access

from .models import Corral


class CreateCorralInput(Command):
    nombre = NameField(min_length=1, max_length=120)


class UpdateCorralInput(Command):
    base_version = BaseVersionField()
    nombre = NameField(min_length=1, max_length=120, required=False)
    activo = StrictBooleanField(required=False)

    def validate(self, values):
        if not {'nombre', 'activo'} & values.keys():
            raise ValidationError('Indica el nombre o el estado del corral.')
        return values


def corral_data(row):
    return {'id': str(row.pk), 'nombre': row.name, 'activo': row.active, 'version': row.version}


def change_corral(actor, ranch, values, corral_id=None):
    require_ranch_access(actor, ranch.pk, P.RANCH_MANAGE, owner=True)
    rows = Corral.objects.filter(ranch=ranch)
    if corral_id is None:
        if rows.filter(name__iexact=values['nombre']).exists():
            raise StateConflict()
        row = Corral.objects.create(**metadata(actor), ranch=ranch, name=values['nombre'])
        return row, corral_data(row)

    row = rows.select_for_update().filter(pk=corral_id).first()
    if row is None:
        raise NotFound()
    if row.version != values['base_version']:
        raise VersionConflict()
    name = values.get('nombre', row.name)
    active = values.get('activo', row.active)
    if rows.exclude(pk=row.pk).filter(name__iexact=name).exists():
        raise StateConflict()
    if row.active and not active and row.estancias.filter(status='OPEN').exists():
        raise StateConflict('Reubica los animales antes de desactivar el corral.')
    before = corral_data(row)
    row.name, row.active = name, active
    row.version += 1
    row.updated_by = actor
    row.save(update_fields=['name', 'active', 'version', 'updated_by', 'updated_at'])
    return row, corral_data(row), {'action': 'UPDATE', 'before': before}


class CorralsView(DomainAPIView):
    filters = {'status': serializers.ChoiceField(choices=['ACTIVE', 'INACTIVE']).run_validation}

    def get(self, request, ranch_id):
        require_access(request.user, ranch_id, P.ANIMAL_READ, section='INVENTORY')
        rows = Corral.objects.filter(ranch_id=ranch_id).order_by('name', 'pk')
        if 'status' in request.query_params:
            rows = rows.filter(active=request.query_params['status'] == 'ACTIVE')
        return self.page(rows, corral_data)

    def post(self, request, ranch_id):
        values = self.input(CreateCorralInput)
        return Response(write_operation(request.user, ranch_id, P.RANCH_MANAGE, values,
            'CORRAL_CREATE', str(ranch_id), request_id_for(request),
            lambda ranch: change_corral(request.user, ranch, values)), status=201)


class CorralDetailsView(DomainAPIView):
    def patch(self, request, ranch_id, corral_id):
        values = self.input(UpdateCorralInput)
        return Response(write_operation(request.user, ranch_id, P.RANCH_MANAGE, values,
            'CORRAL_UPDATE', str(corral_id), request_id_for(request),
            lambda ranch: change_corral(request.user, ranch, values, corral_id)))
