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


from datetime import date


from django.db import transaction


from uuid import UUID


from rest_framework.exceptions import NotFound, ValidationError


from apps.accounts.access_policy import PermissionCode


from apps.core.domain import ranch_today, require_access


from apps.ranches.models import Ranch


from .catalog import BY_CODE, INDICATORS


from .services import calculate, source_version, version_and_store


def _date(value, field):
    try:
        if len(value) != 10 or date.fromisoformat(value).isoformat() != value:
            raise ValueError
        return date.fromisoformat(value)
    except (TypeError, ValueError):
        raise ValidationError({field: 'Use una fecha ISO YYYY-MM-DD válida.'})


def _uuid(value, field):
    try:
        parsed = UUID(value)
    except (TypeError, ValueError, AttributeError):
        raise ValidationError({field: 'Use un UUID válido.'})
    if parsed.version != 4:
        raise ValidationError({field: 'Use un UUID v4.'})
    return parsed


class IndicatorsView(RanchAPIView):
    @transaction.atomic
    def get(self, request, ranch_id):
        allowed_keys = {'fecha_desde', 'fecha_hasta', 'fecha_corte', 'cohorte_id', 'codigos', 'formula_id', 'formula_version', 'animal_ids'}
        if set(request.query_params.keys()) - allowed_keys:
            raise ValidationError({'query': 'Parámetro desconocido.'})
        if any(len(request.query_params.getlist(key)) != 1 or not request.query_params.get(key) for key in request.query_params):
            raise ValidationError({'query': 'Parámetro repetido o vacío.'})

        # Membership and scope are checked before loading ranch data.
        require_access(request.user, ranch_id, PermissionCode.ANIMAL_READ, section='INVENTORY')
        ranch = Ranch.objects.select_for_update().filter(pk=ranch_id).first()
        if ranch is None:
            raise NotFound()

        start = _date(request.query_params['fecha_desde'], 'fecha_desde') if 'fecha_desde' in request.query_params else None
        end = _date(request.query_params['fecha_hasta'], 'fecha_hasta') if 'fecha_hasta' in request.query_params else None
        cut = _date(request.query_params['fecha_corte'], 'fecha_corte') if 'fecha_corte' in request.query_params else ranch_today(ranch)
        if start and end and start > end:
            raise ValidationError({'fecha_desde': 'No puede ser posterior a fecha_hasta.'})
        if cut > ranch_today(ranch):
            raise ValidationError({'fecha_corte': 'El corte no puede estar en el futuro.'})
        cohort = _uuid(request.query_params['cohorte_id'], 'cohorte_id') if 'cohorte_id' in request.query_params else None

        if 'codigos' in request.query_params:
            raw_codes = request.query_params['codigos'].split(',')
            if any(not code or code != code.strip() for code in raw_codes) or len(raw_codes) != len(set(raw_codes)):
                raise ValidationError({'codigos': 'Indique códigos separados por coma, sin vacíos ni duplicados.'})
            unknown = [code for code in raw_codes if code not in BY_CODE]
            if unknown:
                raise ValidationError({'codigos': {'unknown': unknown}})
            codes = raw_codes
            financial_explicit = any(BY_CODE[code].financial for code in codes)
            if financial_explicit:
                require_access(request.user, ranch_id, PermissionCode.FINANCE_READ, section='FINANCE')
        else:
            has_finance = False
            try:
                require_access(request.user, ranch_id, PermissionCode.FINANCE_READ, section='FINANCE')
                has_finance = True
            except Exception as exc:
                if getattr(exc, 'status_code', None) not in (403, 404):
                    raise
            codes = [item.code for item in INDICATORS if has_finance or not item.financial]

        budget = None
        budget_keys = {'formula_id', 'formula_version', 'animal_ids'}
        supplied = budget_keys.intersection(request.query_params)
        if supplied:
            if supplied != budget_keys:
                raise ValidationError({'query': 'El presupuesto requiere fórmula, versión y animales.'})
            version = request.query_params['formula_version']
            if not version.isascii() or not version.isdecimal() or int(version) < 1 or len(version) > 9:
                raise ValidationError({'formula_version': 'Se requiere una versión entera positiva.'})
            ids = [_uuid(value, 'animal_ids') for value in request.query_params['animal_ids'].split(',')]
            if not ids or len(set(ids)) != len(ids) or len(ids) > 5000:
                raise ValidationError({'animal_ids': 'Selecciona de 1 a 5000 identidades sin repetir.'})
            budget = {'formula_id': _uuid(request.query_params['formula_id'], 'formula_id'),
                      'formula_version': int(version), 'animal_ids': ids}
        # Recheck authorization after taking the same ranch lock used by writers.
        require_access(request.user, ranch_id, PermissionCode.ANIMAL_READ, section='INVENTORY')
        if any(BY_CODE[code].financial for code in codes):
            require_access(request.user, ranch_id, PermissionCode.FINANCE_READ, section='FINANCE')
        results = calculate(ranch, start, end, cut, codes, cohort, budget)
        source = source_version(ranch, cut, start, end)
        key = __import__('hashlib').sha256('|'.join([
            ','.join(codes), str(start or ''), str(end or ''), str(cut), str(cohort or ''), str(budget or ''),
        ]).encode()).hexdigest()
        results = version_and_store(ranch, key, source, results)
        return Response(results)
