"""Endpoints versionados de exportación de datos autorizados (API-053)."""
from django.http import HttpResponse
from rest_framework import serializers
from rest_framework.exceptions import ValidationError
from rest_framework.response import Response

from apps.accounts.serializers import StrictSerializer, UUID4Field
from apps.core.domain import StrictDate
from apps.core.responses import request_id_for
from apps.ranches.views import RanchAPIView

from .exports import create_export, get_export, get_part


class ExportCreateInput(StrictSerializer):
    operation_id = UUID4Field()
    sections = serializers.ListField(child=serializers.ChoiceField(choices=("ANIMALS", "STAYS", "MEASUREMENTS", "REPRODUCTION", "HEALTH", "FINANCES")),
                                     allow_empty=False, max_length=6)
    fecha_corte = StrictDate()
    animal_ids = serializers.ListField(child=UUID4Field(), required=False, allow_empty=False, max_length=5000)
    fecha_desde = StrictDate(required=False)
    fecha_hasta = StrictDate(required=False)

    def validate_sections(self, value):
        if len(value) != len(set(value)):
            raise ValidationError("No repitas secciones.")
        return value

    def validate_animal_ids(self, value):
        if len(value) != len(set(value)):
            raise ValidationError("No repitas animales.")
        return value


class ExportPartInput(StrictSerializer):
    part_number = serializers.IntegerField(min_value=1)


class ExportCollectionView(RanchAPIView):
    def post(self, request, ranch_id):
        parsed = ExportCreateInput(data=request.data)
        parsed.is_valid(raise_exception=True)
        result = create_export(request.user, ranch_id, parsed.validated_data, request_id_for(request))
        return Response(result, status=201)


class ExportDetailView(RanchAPIView):
    def get(self, request, ranch_id, export_id):
        return Response(get_export(request.user, ranch_id, export_id).manifest)


class ExportDownloadView(RanchAPIView):
    def post(self, request, ranch_id, export_id):
        parsed = ExportPartInput(data=request.data)
        parsed.is_valid(raise_exception=True)
        part = get_part(request.user, ranch_id, export_id, parsed.validated_data["part_number"])
        response = HttpResponse(bytes(part.content), content_type=part.content_type)
        response["Content-Disposition"] = f'attachment; filename="{part.filename}"'
        response["Content-Length"] = str(part.byte_size)
        response["Digest"] = f"sha-256={part.sha256}"
        response["Cache-Control"] = "private, no-store, max-age=0"
        response["X-Content-Type-Options"] = "nosniff"
        return response
