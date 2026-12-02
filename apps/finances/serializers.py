import re
from decimal import Decimal

from rest_framework import serializers

from apps.accounts.serializers import StrictSerializer, StrictBooleanField
from apps.core.domain import StrictDate, StrictNumber, PositiveInteger, UUID4Field
from apps.ranches.serializers import OperationId


# Códigos iniciales derivados de los conceptos enumerados en REGLAS_DE_NEGOCIO §8.2.
FINANCIAL_CATEGORIES = {
    'INCOME': frozenset({'ANIMAL_SALE', 'PRODUCT_SALE', 'SERVICES', 'SUPPORT', 'OTHER_INCOME', 'FINANCIAL_ADJUSTMENT'}),
    'EXPENSE': frozenset({'FEED', 'ANIMAL_PURCHASE', 'MEDICINE_HEALTH', 'LABOR', 'TRANSPORT',
                          'MAINTENANCE', 'SERVICES', 'INVESTMENT_EQUIPMENT', 'FINANCIAL_ADJUSTMENT'}),
}


class PositiveMoney(StrictNumber):
    def __init__(self, **kwargs):
        super().__init__(max_digits=14, decimal_places=2, min_value=Decimal('0.01'),
                         max_value=Decimal('9999999999.99'), **kwargs)


class AllocationMemberInput(StrictSerializer):
    animal_id = UUID4Field(required=False)
    lote_id = UUID4Field(required=False)
    importe_mxn = StrictNumber(max_digits=14, decimal_places=2, min_value=Decimal('0'), required=False)
    animal_dias = PositiveInteger(min_value=0, required=False)


class CostAllocationInput(StrictSerializer):
    criterio = serializers.ChoiceField(choices=('DIRECT', 'ANIMAL_DAY'))
    criterio_version = PositiveInteger(min_value=1, required=False, default=1)
    miembros = serializers.ListField(child=AllocationMemberInput(), min_length=1, max_length=5000)

    def validate(self, data):
        targets = set()
        for index, member in enumerate(data['miembros']):
            fields = {'animal_id', 'lote_id'} & member.keys()
            if len(fields) != 1:
                raise serializers.ValidationError({'miembros': f'Miembro {index} requiere un animal_id o un lote_id.'})
            field = fields.pop()
            target = (field, member[field])
            if target in targets:
                raise serializers.ValidationError({'miembros': 'No repitas animales ni lotes.'})
            targets.add(target)
        if data['criterio'] == 'DIRECT':
            for index, member in enumerate(data['miembros']):
                if 'importe_mxn' not in member or member.get('animal_dias') is not None:
                    raise serializers.ValidationError({'miembros': f'Miembro {index} requiere importe_mxn y no admite animal_dias.'})
        else:
            for index, member in enumerate(data['miembros']):
                if 'animal_id' not in member or 'animal_dias' not in member or member.get('importe_mxn') is not None:
                    raise serializers.ValidationError({'miembros': f'Miembro {index} requiere animal_id y animal_dias.'})
            if sum(member['animal_dias'] for member in data['miembros']) <= 0:
                raise serializers.ValidationError({'miembros': 'La suma de animal_dias debe ser mayor que cero.'})
        return data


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
    productive_fact_id = UUID4Field(required=False, allow_null=True)
    comprobante_id = serializers.UUIDField(required=False, allow_null=True)
    is_proposal = StrictBooleanField(required=False, default=False)
    reparto = CostAllocationInput(required=False)

    def validate(self, data):
        if (data['categoria_codigo'] == 'FINANCIAL_ADJUSTMENT'
                or data['categoria_codigo'] not in FINANCIAL_CATEGORIES[data['tipo']]):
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
        allocation = data.get('reparto')
        if allocation:
            if data['tipo'] != 'EXPENSE':
                raise serializers.ValidationError({'reparto': 'El reparto solo aplica a egresos.'})
            if allocation['criterio'] == 'DIRECT':
                total = sum((member['importe_mxn'] for member in allocation['miembros']), Decimal('0.00'))
                if total != data['importe_mxn']:
                    raise serializers.ValidationError({'reparto': 'La suma de miembros debe coincidir exactamente con importe_mxn.'})
        return data


class PaymentCreate(StrictSerializer):
    operation_id = OperationId()
    fecha_pago = StrictDate()
    importe_mxn = PositiveMoney()
    comprobante_id = serializers.UUIDField(required=False, allow_null=True)


class MotiveCommand(StrictSerializer):
    operation_id = OperationId()
    base_version = PositiveInteger(min_value=1)
    motivo = serializers.CharField(min_length=10, max_length=1000, trim_whitespace=True)


class FinancialAdjustmentCreate(MotiveCommand):
    importe_mxn = StrictNumber(max_digits=16, decimal_places=4, min_value=Decimal('0.0001'), required=False)
    productive_fact_annulled = StrictBooleanField(required=False, default=False)
    productive_fact_id = UUID4Field(required=False, allow_null=True)

    def validate(self, data):
        if data.get('productive_fact_annulled') and not data.get('productive_fact_id'):
            raise serializers.ValidationError({'productive_fact_id': 'Se requiere la referencia del hecho anulado.'})
        return data


class PeriodCreate(StrictSerializer):
    operation_id = OperationId()
    periodo = serializers.RegexField(r'^[0-9]{4}-(0[1-9]|1[0-2])$')

    def validate_periodo(self, value):
        validate_month(value)
        return value


def validate_month(value):
    if re.fullmatch(r'[0-9]{4}-(0[1-9]|1[0-2])', value) is None or value.startswith('0000-'):
        raise serializers.ValidationError('Usa YYYY-MM.', code='invalid_format')
