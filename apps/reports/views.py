"""Endpoints versionados de exportación de datos autorizados (API-053)."""
from datetime import timedelta

from django.core import signing
from django.http import HttpResponse
from django.urls import reverse
from django.utils import timezone
from django.utils.http import parse_header_parameters
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from apps.accounts.serializers import StrictSerializer, UUID4Field, instant
from apps.core.domain import StrictDate
from apps.core.responses import request_id_for
from apps.ranches.views import RanchAPIView

from .exports import create_export, get_export, get_part


EXPORT_DOWNLOAD_SECONDS = 300
EXPORT_DOWNLOAD_SALT = "oviapi.exports.download.v1"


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
    def get(self, request, ranch_id, export_id, association_id=None):
        manifest = get_export(request.user, ranch_id, export_id, institutional_association_id=association_id).manifest
        if association_id is not None:
            download = reverse('v1:institutional-export-download', kwargs={
                'association_id': association_id, 'ranch_id': ranch_id, 'export_id': export_id,
            })
            manifest = {**manifest, 'alcance': {**manifest['alcance'], 'association_id': str(association_id)}}
            for field in ('parts', 'manifest_parts'):
                if field in manifest:
                    manifest[field] = [{**part, 'download': download} for part in manifest[field]]
        return Response(manifest)


class ExportDownloadView(RanchAPIView):
    def post(self, request, ranch_id, export_id, association_id=None):
        number = self.input(ExportPartInput)["part_number"]
        accepted = request.META.get("HTTP_ACCEPT", "")
        wants_link = accepts_download_link(accepted)
        part = get_part(request.user, ranch_id, export_id, number, include_content=not wants_link,
                        institutional_association_id=association_id)
        if not wants_link:
            return export_file_response(part)

        expires = timezone.now() + timedelta(seconds=EXPORT_DOWNLOAD_SECONDS)
        scope = download_scope(request.user, ranch_id, export_id, association_id)
        token = signing.dumps(
            {**scope, "part": part.part_number, "expires": expires.timestamp()},
            salt=EXPORT_DOWNLOAD_SALT,
        )
        kwargs = {"ranch_id": ranch_id, "export_id": export_id, "token": token}
        route = "v1:export-part"
        if association_id is not None:
            kwargs["association_id"] = association_id
            route = "v1:institutional-export-part"
        response = Response({
            "url": reverse(route, kwargs=kwargs),
            "expires_at": instant(expires),
            "part_number": part.part_number,
        })
        response["Cache-Control"] = "private, no-store, max-age=0"
        response["Referrer-Policy"] = "no-referrer"
        return response


class ExportPartView(RanchAPIView):
    def get(self, request, ranch_id, export_id, token, association_id=None):
        try:
            grant = signing.loads(token, salt=EXPORT_DOWNLOAD_SALT, max_age=EXPORT_DOWNLOAD_SECONDS)
        except signing.BadSignature:
            raise NotFound() from None
        scope = download_scope(request.user, ranch_id, export_id, association_id)
        if (any(grant.get(key) != value for key, value in scope.items())
                or timezone.now().timestamp() >= grant["expires"]):
            raise NotFound()
        return export_file_response(get_part(request.user, ranch_id, export_id, grant["part"],
                                             institutional_association_id=association_id))


def accepts_download_link(accept):
    for value in accept.split(','):
        media, params = parse_header_parameters(value)
        if media.lower() == 'application/json':
            try:
                if 0 < float(params.get('q', '1')) <= 1:
                    return True
            except ValueError:
                continue
    return False


def download_scope(actor, ranch_id, export_id, association_id=None):
    return {"account": str(actor.public_id), "ranch": str(ranch_id), "export": str(export_id),
            "association": str(association_id) if association_id is not None else None}


def export_file_response(part):
    response = HttpResponse(bytes(part.content), content_type=part.content_type)
    response["Content-Disposition"] = f'attachment; filename="{part.filename}"'
    response["Content-Length"] = str(part.byte_size)
    response["Digest"] = f"sha-256={part.sha256}"
    response["Cache-Control"] = "private, no-store, max-age=0"
    response["X-Content-Type-Options"] = "nosniff"
    response["Referrer-Policy"] = "no-referrer"
    return response


from datetime import date


from django.db import transaction


from uuid import UUID


from rest_framework.exceptions import PermissionDenied


from apps.accounts.access_policy import PermissionCode


from apps.core.domain import ranch_today, require_access


from apps.ranches.models import Ranch


from .catalog import BY_CODE, INDICATORS


from .services import calculate, source_version, version_and_store

INDICATOR_ACCESS = {
    'PRENEZ_POR_CAMPANA': ((PermissionCode.REPRODUCTION_READ, 'REPRODUCTION'),),
    'PARTO_GESTACION_CONFIRMADA': ((PermissionCode.REPRODUCTION_READ, 'REPRODUCTION'),
                                   (PermissionCode.BIRTH_READ, 'BIRTHS')),
    'PROLIFICIDAD': ((PermissionCode.BIRTH_READ, 'BIRTHS'),),
    'MORTINATALIDAD': ((PermissionCode.BIRTH_READ, 'BIRTHS'),),
    'MORTALIDAD_PREDESTETE': ((PermissionCode.BIRTH_READ, 'BIRTHS'),),
    'TASA_DESTETE_COHORTE': ((PermissionCode.BIRTH_READ, 'BIRTHS'),),
    'GANANCIA_DIARIA_PESO': ((PermissionCode.MEASUREMENT_READ, 'INVENTORY'),),
    'SALDO_CAJA_PERIODO': ((PermissionCode.FINANCE_VIEW, 'FINANCE'),),
    'COSTO_ALIMENTARIO_PREVISTO': ((PermissionCode.FINANCE_VIEW, 'FINANCE'),
                                  (PermissionCode.NUTRITION_READ, 'NUTRITION')),
}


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
    def get(self, request, ranch_id, association_id=None):
        allowed_keys = {'fecha_desde', 'fecha_hasta', 'fecha_corte', 'cohorte_id', 'codigos', 'formula_id', 'formula_version', 'animal_ids'}
        if set(request.query_params.keys()) - allowed_keys:
            raise ValidationError({'query': 'Parámetro desconocido.'})
        if any(len(request.query_params.getlist(key)) != 1 or not request.query_params.get(key) for key in request.query_params):
            raise ValidationError({'query': 'Parámetro repetido o vacío.'})

        # Membership and scope are checked before loading ranch data.
        require_access(request.user, ranch_id, PermissionCode.ANIMAL_READ, section='INVENTORY',
                       institutional_association_id=association_id)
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

        explicit = 'codigos' in request.query_params
        if explicit:
            raw_codes = request.query_params['codigos'].split(',')
            if any(not code or code != code.strip() for code in raw_codes) or len(raw_codes) != len(set(raw_codes)):
                raise ValidationError({'codigos': 'Indique códigos separados por coma, sin vacíos ni duplicados.'})
            unknown = [code for code in raw_codes if code not in BY_CODE]
            if unknown:
                raise ValidationError({'codigos': {'unknown': unknown}})
        else:
            raw_codes = [item.code for item in INDICATORS]
        # Permissions are evaluated after the ranch lock used by writers.
        require_access(request.user, ranch_id, PermissionCode.ANIMAL_READ, section='INVENTORY',
                       institutional_association_id=association_id)
        codes = []
        for code in raw_codes:
            try:
                for permission, section in INDICATOR_ACCESS.get(code, ()):
                    require_access(request.user, ranch_id, permission, section=section,
                                   institutional_association_id=association_id)
            except (PermissionDenied, NotFound):
                if explicit:
                    raise
            else:
                codes.append(code)

        budget = None
        budget_keys = {'formula_id', 'formula_version', 'animal_ids'}
        supplied = budget_keys.intersection(request.query_params)
        if supplied:
            if supplied != budget_keys:
                raise ValidationError({'query': 'El presupuesto requiere fórmula, versión y animales.'})
            if 'COSTO_ALIMENTARIO_PREVISTO' not in codes:
                raise ValidationError({'query': 'Los parámetros de presupuesto requieren el indicador alimentario autorizado.'})
            version = request.query_params['formula_version']
            if len(version) > 9 or not version.isascii() or not version.isdecimal() or int(version) < 1:
                raise ValidationError({'formula_version': 'Se requiere una versión entera positiva.'})
            ids = [_uuid(value, 'animal_ids') for value in request.query_params['animal_ids'].split(',')]
            if not ids or len(set(ids)) != len(ids) or len(ids) > 5000:
                raise ValidationError({'animal_ids': 'Selecciona de 1 a 5000 identidades sin repetir.'})
            budget = {'formula_id': _uuid(request.query_params['formula_id'], 'formula_id'),
                      'formula_version': int(version), 'animal_ids': ids}
        results = calculate(ranch, start, end, cut, codes, cohort, budget)
        source = source_version(ranch, cut, start, end, codes, budget)
        key = __import__('hashlib').sha256('|'.join([
            ','.join(codes), str(start or ''), str(end or ''), str(cut), str(cohort or ''), str(budget or ''),
        ]).encode()).hexdigest()
        results = version_and_store(ranch, key, source, results)
        return Response(results)
