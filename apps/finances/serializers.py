import re
from decimal import Decimal

from rest_framework import serializers

from apps.accounts.serializers import StrictSerializer, StrictBooleanField
from apps.core.domain import StrictDate, StrictNumber
from apps.ranches.serializers import OperationId


# Códigos iniciales derivados de los conceptos enumerados en REGLAS_DE_NEGOCIO §8.2.
FINANCIAL_CATEGORIES = {
    'INCOME': frozenset({'ANIMAL_SALE', 'PRODUCT_SALE', 'SERVICES', 'SUPPORT', 'OTHER_INCOME'}),
    'EXPENSE': frozenset({'FEED', 'ANIMAL_PURCHASE', 'MEDICINE_HEALTH', 'LABOR', 'TRANSPORT',
                          'MAINTENANCE', 'SERVICES', 'INVESTMENT_EQUIPMENT'}),
}


class PositiveMoney(StrictNumber):
    def __init__(self, **kwargs):
        super().__init__(max_digits=14, decimal_places=2, min_value=Decimal('0.01'),
                         max_value=Decimal('9999999999.99'), **kwargs)


class CounterpartyInput(StrictSerializer):
    nombre = serializers.CharField(min_length=2, max_length=120, trim_whitespace=True)
    referencia = serializers.CharField(max_length=120, required=False, allow_null=True)
    contacto = serializers.CharField(max_length=254, required=False, allow_null=True)


class EntryCreate(StrictSerializer):
    operation_id = OperationId()
    fecha_hecho = StrictDate()
    tipo = serializers.ChoiceField(choices=('INCOME', 'EXPENSE'))
    categoria_codigo = serializers.RegexField(r'^[A-Z][A-Z0-9_]{0,39}$')
    descripcion = serializers.CharField(min_length=1, max_length=1000, trim_whitespace=True)
    importe_mxn = PositiveMoney()
    estado_pago = serializers.ChoiceField(choices=('PENDING', 'PAID'))
    fecha_pago = StrictDate(required=False, allow_null=True)
    contraparte = CounterpartyInput(required=False, allow_null=True)
    animal_id = serializers.UUIDField(required=False, allow_null=True)
    lote_id = serializers.UUIDField(required=False, allow_null=True)
    movement_id = serializers.UUIDField(required=False, allow_null=True)
    comprobante_id = serializers.UUIDField(required=False, allow_null=True)
    is_proposal = StrictBooleanField(required=False, default=False)

    def validate(self, data):
        if data['categoria_codigo'] not in FINANCIAL_CATEGORIES[data['tipo']]:
            raise serializers.ValidationError({'categoria_codigo': 'La categoría no corresponde al catálogo para este tipo.'})
        if data['estado_pago'] == 'PAID' and data.get('fecha_pago') is None:
            raise serializers.ValidationError({'fecha_pago': 'Se requiere fecha de pago para un asiento PAID.'})
        if data['estado_pago'] == 'PENDING' and data.get('fecha_pago') is not None:
            raise serializers.ValidationError({'fecha_pago': 'Un asiento PENDING no admite fecha de pago.'})
        if data.get('is_proposal') and data['estado_pago'] != 'PENDING':
            raise serializers.ValidationError({'estado_pago': 'Una propuesta debe permanecer pendiente.'})
        if data.get('is_proposal') and (
            data['tipo'] != 'INCOME' or data['categoria_codigo'] != 'ANIMAL_SALE' or not data.get('movement_id')
        ):
            raise serializers.ValidationError({'movement_id': 'La propuesta de venta requiere movimiento e ingreso por venta de animal.'})
        return data


class PaymentCreate(StrictSerializer):
    operation_id = OperationId()
    fecha_pago = StrictDate()
    importe_mxn = PositiveMoney()
    comprobante_id = serializers.UUIDField(required=False, allow_null=True)


class PeriodCreate(StrictSerializer):
    periodo = serializers.RegexField(r'^[0-9]{4}-(0[1-9]|1[0-2])$')


def validate_month(value):
    if re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', value) is None:
        raise serializers.ValidationError('Usa YYYY-MM.', code='invalid_format')
