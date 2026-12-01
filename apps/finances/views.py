from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.accounts.access_policy import PermissionCode, ProfileCode
from apps.accounts.session_adapters import acting_session_for_sensitive_policy, reauthentication_freshness
from apps.accounts.sensitive_action_policy import ActingSessionState, Freshness
from apps.core.domain import require_access
from apps.core.pagination import StrictPageNumberPagination
from apps.core.responses import request_id_for
from apps.ranches.views import RanchAPIView
from apps.animals.models import EstanciaAnimal
from apps.nutrition.models import FormulaVersion
from .commands import financial_response, require_correction
from .models import FinancialEntry, FinancialPayment, FinancialPeriod
from .serializers import (EntryCreate, FinancialAdjustmentCreate, MotiveCommand, PaymentCreate, PeriodCreate,
                          validate_month)
from .services import (close_period, create_adjustment, create_entry, create_payment, create_period,
                       period_data, prepare_period, reopen_period)


def _date_filter(value):
    try:
        if len(value) != 10 or date.fromisoformat(value).isoformat() != value:
            raise ValueError
    except (TypeError, ValueError):
        raise ValidationError('Usa YYYY-MM-DD.', code='invalid_format')


def _entry_data(entry):
    from .services import _entry_data as represent
    return represent(entry)


class FinanceView(RanchAPIView):
    def check_access(self, request, ranch_id, permission, association_id=None):
        require_access(request.user, ranch_id, permission, section='FINANCE',
                       institutional_association_id=association_id)

    def check_close_authority(self, request, ranch_id):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_CLOSE)
        from apps.ranches.models import Vinculo
        now = timezone.now()
        owner_link = Vinculo.objects.filter(
            user=request.user, ranch_id=ranch_id, scope_type='RANCH', profile=ProfileCode.OWNER.value,
            status='ACTIVE', valid_from__lte=now,
        ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now)).exists()
        if not owner_link:
            raise PermissionDenied()
        acting = acting_session_for_sensitive_policy(request)
        if (acting is None or acting.state is not ActingSessionState.ACTIVE
                or reauthentication_freshness(request) is not Freshness.CURRENT):
            raise PermissionDenied()

    def check_correction_authority(self, request, ranch_id):
        require_correction(request.user, ranch_id)
        self.check_access(request, ranch_id, PermissionCode.FINANCE_CAPTURE)


class FinancialEntryListView(FinanceView):
    filters = {
        'tipo': lambda value: _choice(value, ('INCOME', 'EXPENSE')),
        'categoria_codigo': lambda value: _category(value),
        'estado_pago': lambda value: _choice(value, ('PENDING', 'PAID')),
        'fecha_desde': _date_filter,
        'fecha_hasta': _date_filter,
        'animal_id': lambda value: _uuid(value),
    }
    ordering = {'fecha_hecho': 'fecha_hecho', 'created_at': 'created_at', 'id': 'id'}

    def get(self, request, ranch_id, association_id=None):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_VIEW, association_id)
        start = request.query_params.get('fecha_desde')
        end = request.query_params.get('fecha_hasta')
        if start and end and start > end:
            raise ValidationError({'fecha_desde': 'No puede ser posterior a fecha_hasta.'})
        rows = FinancialEntry.objects.filter(ranch_id=ranch_id).select_related('period', 'actor')
        for key in self.filters:
            value = request.query_params.get(key)
            if not value:
                continue
            if key == 'tipo': rows = rows.filter(tipo=value)
            elif key == 'categoria_codigo': rows = rows.filter(categoria_codigo=value)
            elif key == 'estado_pago': rows = rows.filter(estado_pago=value)
            elif key == 'fecha_desde': rows = rows.filter(fecha_hecho__gte=value)
            elif key == 'fecha_hasta': rows = rows.filter(fecha_hecho__lte=value)
            elif key == 'animal_id': rows = rows.filter(animal_id=value)
        ordering = request.query_params.get('ordering', '-fecha_hecho')
        key = ordering.lstrip('-')
        if key not in self.ordering:
            raise ValidationError({'ordering': 'Orden no permitido.'})
        order = ('-' if ordering.startswith('-') else '') + self.ordering[key]
        rows = rows.order_by(order, '-created_at', 'id')
        pager = StrictPageNumberPagination()
        page = pager.paginate_queryset(rows, request, view=self)
        return pager.get_paginated_response([_entry_data(row) for row in page])

    def post(self, request, ranch_id):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_CAPTURE)
        serializer = EntryCreate(data=request.data)
        serializer.is_valid(raise_exception=True)
        data, created = create_entry(ranch_id, request.user, serializer.validated_data, request_id_for(request))
        return financial_response(data, request, status=201 if created else 200)


class FinancialEntryDetailView(FinanceView):
    def get(self, request, ranch_id, entry_id, association_id=None):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_VIEW, association_id)
        entry = FinancialEntry.objects.filter(ranch_id=ranch_id, pk=entry_id).select_related('period', 'actor').first()
        if entry is None:
            raise NotFound()
        return Response(_entry_data(entry))


def _required_dates(params):
    result = {}
    for key in ('fecha_desde', 'fecha_hasta'):
        value = params.get(key)
        if value is None:
            raise ValidationError({key: 'Este parámetro es obligatorio.'})
        _date_filter(value)
        result[key] = date.fromisoformat(value)
    if result['fecha_desde'] > result['fecha_hasta']:
        raise ValidationError({'fecha_desde': 'No puede ser posterior a fecha_hasta.'})
    return result


class CashReportView(FinanceView):
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        _validate_report_query(request.query_params, {'fecha_desde', 'fecha_hasta'})
    def get(self, request, ranch_id, association_id=None):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_VIEW, association_id)
        dates = _required_dates(request.query_params)
        payments = FinancialPayment.objects.filter(
            entry__ranch_id=ranch_id, fecha_pago__gte=dates['fecha_desde'], fecha_pago__lte=dates['fecha_hasta'],
        )
        income = payments.filter(entry__tipo=FinancialEntry.INCOME).aggregate(total=Sum('importe_mxn'))['total'] or Decimal('0.00')
        expense_payments = payments.filter(entry__tipo=FinancialEntry.EXPENSE)
        investment = expense_payments.filter(entry__categoria_codigo='INVESTMENT_EQUIPMENT').aggregate(
            total=Sum('importe_mxn'))['total'] or Decimal('0.00')
        operating = expense_payments.exclude(entry__categoria_codigo='INVESTMENT_EQUIPMENT').aggregate(
            total=Sum('importe_mxn'))['total'] or Decimal('0.00')
        total_payments = operating + investment
        pending = FinancialEntry.objects.filter(
            ranch_id=ranch_id,
            fecha_hecho__gte=dates['fecha_desde'], fecha_hecho__lte=dates['fecha_hasta'],
        ).select_related('period')
        from .services import outstanding_at
        receivable = sum((outstanding_at(entry, dates['fecha_hasta']) for entry in pending
                          if entry.tipo == FinancialEntry.INCOME), Decimal('0.00'))
        payable = sum((outstanding_at(entry, dates['fecha_hasta']) for entry in pending
                       if entry.tipo == FinancialEntry.EXPENSE), Decimal('0.00'))
        return Response({
            'fecha_desde': dates['fecha_desde'].isoformat(), 'fecha_hasta': dates['fecha_hasta'].isoformat(),
            'moneda': 'MXN', 'cobros_confirmados_mxn': str(income),
            'pagos_operativos_confirmados_mxn': str(operating),
            'pagos_inversion_confirmados_mxn': str(investment),
            'pagos_confirmados_total_mxn': str(total_payments),
            'saldo_caja_mxn': str(income - total_payments),
            'compromisos_por_cobrar_mxn': str(receivable), 'compromisos_por_pagar_mxn': str(payable),
            'result_type': 'CASH_FLOW_ONLY', 'is_net_profit': False,
        })


class FeedBudgetReportView(FinanceView):
    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        _validate_report_query(request.query_params, {
            'formula_id', 'formula_version', 'animal_ids', 'fecha_desde', 'fecha_hasta',
        })
    def get(self, request, ranch_id):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_VIEW)
        require_access(request.user, ranch_id, PermissionCode.NUTRITION_READ, section='NUTRITION')
        dates = _required_dates(request.query_params)
        formula_id = request.query_params.get('formula_id')
        version = request.query_params.get('formula_version')
        animal_ids_raw = request.query_params.get('animal_ids')
        if not formula_id or not version or animal_ids_raw is None:
            raise ValidationError({key: 'Este parámetro es obligatorio.' for key, value in (
                ('formula_id', formula_id), ('formula_version', version), ('animal_ids', animal_ids_raw),
            ) if value is None or value == ''})
        try:
            formula_uuid = UUID(formula_id)
            if str(formula_uuid) != formula_id.lower() or formula_uuid.version != 4:
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValidationError({'formula_id': 'Se requiere un UUID v4.'})
        if not version.isascii() or not version.isdecimal() or int(version) < 1:
            raise ValidationError({'formula_version': 'Se requiere un entero positivo.'})
        raw_ids = animal_ids_raw.split(',')
        try:
            animal_ids = [UUID(value) for value in raw_ids]
            if any(str(parsed) != raw.lower() or parsed.version != 4 for parsed, raw in zip(animal_ids, raw_ids)):
                raise ValueError
        except (ValueError, TypeError, AttributeError):
            raise ValidationError({'animal_ids': 'Usa UUID v4 separados por coma.'})
        if not animal_ids or len(set(animal_ids)) != len(animal_ids):
            raise ValidationError({'animal_ids': 'La lista debe ser no vacía y sin duplicados.'})
        eligible = EstanciaAnimal.objects.filter(
            ranch_id=ranch_id, animal_id__in=animal_ids, entry_date__lte=dates['fecha_desde'],
        ).exclude(status='ANNULLED').filter(Q(exit_date__isnull=True) | Q(exit_date__gt=dates['fecha_hasta']))
        if eligible.values('animal_id').distinct().count() != len(animal_ids):
            raise NotFound()
        formula = FormulaVersion.objects.filter(ranch_id=ranch_id, identity=formula_uuid,
                                                revision=int(version)).prefetch_related('components__ingredient').first()
        if formula is None:
            raise NotFound()

        days = (dates['fecha_hasta'] - dates['fecha_desde']).days + 1
        missing = []
        daily_kg = formula.daily_kg
        if daily_kg is None:
            missing.append('FORMULA_DAILY_QUANTITY_NOT_AVAILABLE')
        components = list(formula.components.all())
        if not components or sum((item.fraction for item in components), Decimal('0')) != Decimal('1'):
            missing.append('FORMULA_COMPOSITION_INCOMPLETE')
        if formula.base != 'TCO':
            missing.append('FORMULA_BASE_NOT_COMPARABLE')
        if formula.valid_from and dates['fecha_desde'] < formula.valid_from:
            missing.append('FORMULA_OUTSIDE_VALIDITY')
        if formula.valid_until and dates['fecha_hasta'] > formula.valid_until:
            missing.append('FORMULA_OUTSIDE_VALIDITY')
        unit_cost = Decimal('0')
        for component in components:
            price = component.ingredient.price
            if price is None:
                missing.append(f'INGREDIENT_PRICE_NOT_AVAILABLE:{component.ingredient.identity}:{component.ingredient.revision}')
            else:
                unit_cost += component.fraction * price
        estimate = None
        if not missing:
            estimate = (daily_kg * Decimal(days) * Decimal(len(animal_ids)) * unit_cost).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP)
        return Response({
            'presupuesto_estimado_mxn': str(estimate) if estimate is not None else None,
            'moneda': 'MXN', 'dias_periodo': days, 'cantidad_animales': len(animal_ids),
            'supuestos': {
                'formula_id': str(formula.identity), 'formula_version': formula.revision,
                'base': formula.base, 'cantidad_diaria_kg_por_animal': str(daily_kg) if daily_kg is not None else None,
                'costo_estimado_mxn_kg': str(unit_cost) if not any(item.startswith('INGREDIENT_PRICE_NOT_AVAILABLE') for item in missing) else None,
                'periodo_inclusivo': True, 'poblacion_planificada_constante': True,
            },
            'faltantes': missing,
            'is_planned_budget': True, 'is_observed_consumption': False, 'creates_financial_entry': False,
        })


class FinancialPaymentView(FinanceView):
    def post(self, request, ranch_id, entry_id):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_CAPTURE)
        serializer = PaymentCreate(data=request.data)
        serializer.is_valid(raise_exception=True)
        data, created = create_payment(ranch_id, entry_id, request.user, serializer.validated_data,
                                       request_id_for(request))
        return financial_response(data, request, status=201 if created else 200)


class FinancialAdjustmentView(FinanceView):
    def post(self, request, ranch_id, entry_id):
        self.check_correction_authority(request, ranch_id)
        serializer = FinancialAdjustmentCreate(data=request.data)
        serializer.is_valid(raise_exception=True)
        data, created = create_adjustment(ranch_id, entry_id, request.user, serializer.validated_data, request_id_for(request))
        return financial_response(data, request, status=201 if created else 200)


class FinancialPeriodListView(FinanceView):
    filters = {'periodo': validate_month}
    ordering = {'periodo': 'periodo', 'created_at': 'created_at', 'id': 'id'}

    def get(self, request, ranch_id, association_id=None):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_VIEW, association_id)
        rows = FinancialPeriod.objects.filter(ranch_id=ranch_id)
        periodo = request.query_params.get('periodo')
        if periodo:
            validate_month(periodo)
            rows = rows.filter(periodo=periodo)
        elif 'periodo' in request.query_params:
            raise ValidationError({'periodo': 'Usa YYYY-MM.'})
        paginator = StrictPageNumberPagination()
        page = paginator.paginate_queryset(rows.order_by('-periodo', 'id'), request, view=self)
        return paginator.get_paginated_response([period_data(period) for period in page])

    def post(self, request, ranch_id):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_CAPTURE)
        serializer = PeriodCreate(data=request.data)
        serializer.is_valid(raise_exception=True)
        period, created = create_period(ranch_id, request.user, serializer.validated_data, request_id_for(request))
        return financial_response(period, request, status=201 if created else 200)


class FinancialPeriodPrepareView(FinanceView):
    def post(self, request, ranch_id, period_id):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_CAPTURE)
        serializer = MotiveCommand(data=request.data)
        serializer.is_valid(raise_exception=True)
        result, _ = prepare_period(ranch_id, period_id, request.user, serializer.validated_data,
                                request_id_for(request), request=request)
        return financial_response(result, request)


class FinancialPeriodCloseView(FinanceView):
    def post(self, request, ranch_id, period_id):
        self.check_close_authority(request, ranch_id)
        serializer = MotiveCommand(data=request.data)
        serializer.is_valid(raise_exception=True)
        result, _ = close_period(ranch_id, period_id, request.user, serializer.validated_data,
                              request_id_for(request), request=request)
        return financial_response(result, request)


class FinancialPeriodReopenView(FinanceView):
    def post(self, request, ranch_id, period_id):
        self.check_close_authority(request, ranch_id)
        serializer = MotiveCommand(data=request.data)
        serializer.is_valid(raise_exception=True)
        result, _ = reopen_period(ranch_id, period_id, request.user, serializer.validated_data,
                               request_id_for(request), request=request)
        return financial_response(result, request)


def _choice(value, choices):
    if value not in choices:
        raise ValidationError('Valor fuera del catálogo.', code='invalid_value')


def _category(value):
    from .serializers import FINANCIAL_CATEGORIES
    if not any(value in values for values in FINANCIAL_CATEGORIES.values()):
        raise ValidationError('Categoría no reconocida.', code='invalid_value')


def _uuid(value):
    try:
        parsed = UUID(value)
        if str(parsed) != value.lower() or parsed.version != 4:
            raise ValueError
    except (ValueError, TypeError, AttributeError):
        raise ValidationError('Se requiere un UUID v4.', code='invalid_format')


def _validate_report_query(params, allowed):
    for key, values in params.lists():
        if key not in allowed or len(values) != 1 or not values[0]:
            raise ValidationError({"query": "Parámetro repetido, vacío o desconocido."})
