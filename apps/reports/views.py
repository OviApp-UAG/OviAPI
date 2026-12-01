from datetime import date

from django.db import transaction
from uuid import UUID

from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from apps.accounts.access_policy import PermissionCode
from apps.core.domain import ranch_today, require_access
from apps.ranches.models import Ranch
from apps.ranches.views import RanchAPIView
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
