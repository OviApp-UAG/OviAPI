from django.http import HttpResponse
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from apps.accounts.serializers import StrictBooleanField
from apps.core.domain import Command, DomainAPIView, UUID4Field

from . import downloads
from .inputs import SECTIONS


class PrepareDownloadInput(Command):
    authorization_id = UUID4Field()
    device_id = UUID4Field()
    ranch_id = UUID4Field()
    sections = serializers.ListField(child=serializers.ChoiceField(choices=SECTIONS), min_length=1,
                                     max_length=len(SECTIONS))
    animal_ids = serializers.ListField(child=UUID4Field(), required=False, max_length=10_000)
    lote_ids = serializers.ListField(child=UUID4Field(), required=False, max_length=10_000)
    include_photos = StrictBooleanField()

    def validate(self, values):
        for field in ('sections', 'animal_ids', 'lote_ids'):
            items = values.get(field, ())
            if len(set(items)) != len(items):
                raise ValidationError({field: 'No repitas elementos de la selección.'})
        return values


class DownloadView(DomainAPIView):
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if request.query_params:
            raise ValidationError({'query': 'Esta ruta no admite filtros.'})

    def finalize_response(self, request, response, *args, **kwargs):
        response = super().finalize_response(request, response, *args, **kwargs)
        response['Cache-Control'] = 'private, no-store, max-age=0'
        return response


class DownloadCollectionView(DownloadView):
    def post(self, request):
        return Response(downloads.manifest(downloads.prepare(request, self.input(PrepareDownloadInput))), status=201)


class DownloadDetailView(DownloadView):
    def get(self, request, download_id):
        return Response(downloads.manifest(downloads.retrieve(request, download_id)))


class DownloadPartView(DownloadView):
    def get(self, request, download_id, part_number):
        row = downloads.retrieve(request, download_id)
        if not 1 <= part_number <= len(row.manifest['parts']):
            raise NotFound()
        part = row.parts.filter(number=part_number).first()
        if part is None:
            raise NotFound()
        response = HttpResponse(bytes(part.content), content_type='application/json; charset=utf-8')
        response['Content-Disposition'] = f'attachment; filename="ovi-offline-{download_id}-{part_number}.json"'
        return response


class DownloadConfirmView(DownloadView):
    def post(self, request, download_id):
        values = self.input(Command)
        return Response(downloads.manifest(downloads.confirm(request, download_id, values['operation_id'])))
