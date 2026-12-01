from datetime import date
from uuid import UUID

from django.db.models import Q
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from apps.accounts.access_policy import PermissionCode
from apps.core.domain import require_access
from apps.core.pagination import StrictPageNumberPagination
from apps.core.responses import request_id_for
from apps.ranches.views import RanchAPIView
from .commands import financial_response
from .models import FinancialEntry, FinancialPeriod
from .serializers import EntryCreate, PaymentCreate, validate_month
from .services import create_entry, create_payment, period_data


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
    def check_access(self, request, ranch_id, permission):
        require_access(request.user, ranch_id, permission)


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

    def get(self, request, ranch_id):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_VIEW)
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


class FinancialPaymentView(FinanceView):
    def post(self, request, ranch_id, entry_id):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_CAPTURE)
        serializer = PaymentCreate(data=request.data)
        serializer.is_valid(raise_exception=True)
        data, created = create_payment(ranch_id, entry_id, request.user, serializer.validated_data,
                                       request_id_for(request))
        return financial_response(data, request, status=201 if created else 200)


class FinancialPeriodListView(FinanceView):
    filters = {'periodo': validate_month}
    ordering = {'periodo': 'periodo', 'created_at': 'created_at', 'id': 'id'}

    def get(self, request, ranch_id):
        self.check_access(request, ranch_id, PermissionCode.FINANCE_VIEW)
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
