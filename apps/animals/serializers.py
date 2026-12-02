from rest_framework import serializers
from apps.accounts.serializers import StrictSerializer, NameField, StrictCharField
from apps.core.domain import Command, UUID4Field, StrictDate, PositiveInteger
from apps.core.domain import StrictNumber
from apps.core.domain import TimeWithZoneField
from apps.core.versioning import BaseVersionField


class ParentInput(StrictSerializer):
    tipo = serializers.ChoiceField(choices=['INTERNAL', 'EXTERNAL', 'PRESUMED', 'UNKNOWN'])
    animal_id = UUID4Field(required=False, allow_null=True)
    referencia_externa_id = UUID4Field(required=False, allow_null=True)
    certeza = serializers.ChoiceField(choices=['DECLARED', 'DOCUMENTED', 'GENETICALLY_VERIFIED'])
    motivo = NameField(required=False, min_length=1, max_length=1000)
    evidence_ids = serializers.ListField(child=UUID4Field(), required=False, max_length=20)

    def validate(self, values):
        from .genealogia import validate_parent_shape, GenealogyValidationError
        from apps.core.domain import domain_error
        try:
            validate_parent_shape(values)
        except GenealogyValidationError as exc:
            domain_error(exc)
        return values


class ExternalInput(Command):
    nombre_o_identificador = NameField(min_length=1, max_length=120)
    emisor = NameField(required=False, max_length=120)
    folio = NameField(required=False, max_length=120)
    sexo = serializers.ChoiceField(choices=['MALE', 'FEMALE', 'UNDETERMINED'])
    evidence_ids = serializers.ListField(child=UUID4Field(), max_length=20, required=False)


class AgeInput(StrictSerializer):
    """Nacimiento exacto o edad aproximada con su fecha de estimación; nunca ambos."""
    fecha_nacimiento = StrictDate(required=False)
    edad_anios = PositiveInteger(min_value=0, max_value=100, required=False)
    edad_meses = PositiveInteger(min_value=0, max_value=11, required=False)
    fecha_estimacion = StrictDate(required=False)

    def validate(self, values):
        estimated = {'edad_anios', 'edad_meses', 'fecha_estimacion'} & values.keys()
        exact = 'fecha_nacimiento' in values
        if exact == bool(estimated) or (estimated and len(estimated) != 3):
            raise serializers.ValidationError('Usa nacimiento exacto o estimación completa, sin mezclarlos.')
        return values


class CompletionValues(StrictSerializer):
    """Solo datos faltantes identificados de la ficha (DOC-002 §1.6.5, POST A/completions/)."""
    madre = ParentInput(required=False)
    padre = ParentInput(required=False)
    sexo = serializers.ChoiceField(choices=['MALE', 'FEMALE'], required=False)
    raza_codigo = StrictCharField(max_length=40, required=False)
    color_codigo = StrictCharField(max_length=40, required=False)
    peso_actual_kg = StrictNumber(max_digits=6, decimal_places=2, min_value=0.01, max_value=9999.99, required=False)
    fecha_peso = StrictDate(required=False)
    edad = AgeInput(required=False)

    def to_internal_value(self, data):
        if isinstance(data, list):
            normalized = {}
            for item in data:
                if not isinstance(item, dict) or item.keys() != {'field', 'value'} or not isinstance(item['field'], str):
                    raise serializers.ValidationError('Cada dato requiere field y value.')
                if item['field'] in normalized:
                    raise serializers.ValidationError('Indica cada campo una sola vez.')
                normalized[item['field']] = item['value']
            data = normalized
        return super().to_internal_value(data)

    def validate(self, values):
        if not values:
            raise serializers.ValidationError('Indica el dato faltante que completas.')
        if ('peso_actual_kg' in values) != ('fecha_peso' in values):
            raise serializers.ValidationError('Aporta peso y fecha juntos.')
        return values


class CompletionInput(Command):
    base_version = BaseVersionField()
    values = CompletionValues()
    motivo = NameField(min_length=10, max_length=1000)


class EffectiveInput(Command):
    fecha_efectiva = StrictDate()
    hora_efectiva = TimeWithZoneField(required=False, allow_null=True)
    responsable_id = UUID4Field()
    motivo = NameField(required=False, min_length=10, max_length=1000)


class AssessmentMeasurementInput(StrictSerializer):
    tipo = serializers.ChoiceField(choices=['WEIGHT', 'TESTICULAR_CIRCUMFERENCE'])
    valor = StrictNumber(max_digits=6, decimal_places=2, min_value=0.01, max_value=9999.99)
    unidad = serializers.ChoiceField(choices=['kg', 'cm'])
    fecha_efectiva = StrictDate()
    responsable_id = UUID4Field()

    def validate(self, values):
        unit = 'kg' if values['tipo'] == 'WEIGHT' else 'cm'
        if values['unidad'] != unit:
            raise serializers.ValidationError({'unidad': 'La unidad no corresponde al tipo de medición.'})
        return values


class AssessmentMeasurementField(serializers.Field):
    def to_internal_value(self, value):
        # Se conservan las referencias de las capturas anteriores al contrato tipado.
        if isinstance(value, str):
            return UUID4Field().run_validation(value)
        return AssessmentMeasurementInput().run_validation(value)


class AssessmentInput(EffectiveInput):
    resultado = serializers.ChoiceField(choices=['FIT', 'UNFIT', 'REEVALUATION_REQUIRED', 'NOT_EVALUATED'])
    protocolo_ref = NameField(min_length=1, max_length=1000)
    observaciones = NameField(min_length=1, max_length=2000)
    evidence_ids = serializers.ListField(child=UUID4Field(), max_length=20, required=False)
    mediciones = serializers.ListField(child=AssessmentMeasurementField(), max_length=20, required=False)
    proxima_revision = StrictDate(required=False, allow_null=True)


class AnimalFilters(StrictSerializer):
    fecha_corte = StrictDate(required=False)
    fecha_desde = StrictDate(required=False)
    fecha_hasta = StrictDate(required=False)
    sexo = serializers.ChoiceField(choices=['MALE', 'FEMALE', 'UNDETERMINED'], required=False)
    raza_codigo = StrictCharField(max_length=40, required=False)
    etapa = serializers.ChoiceField(choices=['SUCKLING', 'REARING', 'YOUNG', 'ADULT', 'OLDER'], required=False)
    condicion = serializers.ChoiceField(choices=['NO_DIAGNOSIS', 'EXPOSED', 'CONFIRMED', 'ENDED_BY_BIRTH', 'ENDED_BY_LOSS'], required=False)
    corral_id = UUID4Field(required=False)
    estado_registro = serializers.ChoiceField(choices=['COMPLETE', 'PROVISIONAL', 'EVIDENCE_PENDING', 'UNDER_REVIEW', 'ANNULLED'], required=False)
    folio = StrictCharField(max_length=20, required=False)


class MissingInput(StrictSerializer):
    field = StrictCharField(max_length=100)
    motivo = NameField(min_length=10, max_length=1000)
    responsable_id = UUID4Field()


class PurchaseMissingInput(MissingInput):
    # Solo los datos que la ficha de compra admite dejar pendientes (REGLAS 5.1).
    field = serializers.ChoiceField(choices=['sexo', 'raza_codigo', 'color_codigo', 'peso_actual_kg', 'evidence_ids', 'edad'])


class AnimalPurchaseInput(Command):
    folio = StrictCharField(max_length=20)
    sexo = serializers.ChoiceField(choices=['MALE', 'FEMALE', 'UNDETERMINED'])
    raza_codigo = StrictCharField(max_length=40)
    color_codigo = StrictCharField(max_length=40)
    fecha_ingreso = StrictDate()
    propietario_id = UUID4Field()
    motivo_ingreso = serializers.ChoiceField(choices=['PURCHASE', 'DONATION', 'REGULARIZATION'])
    fecha_nacimiento = StrictDate(required=False, allow_null=True)
    edad_anios = PositiveInteger(min_value=0, max_value=100, required=False)
    edad_meses = PositiveInteger(min_value=0, max_value=11, required=False)
    fecha_estimacion = StrictDate(required=False)
    peso_actual_kg = StrictNumber(max_digits=6, decimal_places=2, min_value=0.01, required=False, allow_null=True)
    fecha_peso = StrictDate(required=False, allow_null=True)
    madre = ParentInput(required=False)
    padre = ParentInput(required=False)
    situacion_lactancia = serializers.ChoiceField(choices=['NURSING', 'ENDED_BY_WEANING', 'NO_ACTIVE_OFFSPRING_REVIEW', 'NO_CYCLE'], required=False, allow_null=True)
    evidence_ids = serializers.ListField(child=UUID4Field(), required=False, max_length=20)
    faltantes = serializers.ListField(child=PurchaseMissingInput(), required=False, max_length=6)

    def validate(self, values):
        fields = [item['field'] for item in values.get('faltantes', [])]
        if len(fields) != len(set(fields)):
            raise serializers.ValidationError({'faltantes': 'Declara cada dato faltante una sola vez.'})
        estimated = {'edad_anios', 'edad_meses', 'fecha_estimacion'} & values.keys()
        if (estimated and len(estimated) != 3) or (estimated and values.get('fecha_nacimiento')):
            raise serializers.ValidationError('Usa nacimiento exacto o estimación completa, sin mezclarlos.')
        if (values.get('peso_actual_kg') is None) != (values.get('fecha_peso') is None):
            raise serializers.ValidationError('Aporta peso y fecha juntos.')
        return values


class AnimalEditInput(Command):
    base_version = BaseVersionField()
    raza_codigo = StrictCharField(max_length=40, required=False)
    color_codigo = StrictCharField(max_length=40, required=False)
    observaciones = StrictCharField(max_length=1000, required=False, allow_blank=True, allow_null=True)

    def validate(self, values):
        if not {'raza_codigo', 'color_codigo', 'observaciones'} & values.keys():
            raise serializers.ValidationError('Indica al menos un dato editable de la ficha.')
        if 'observaciones' in values and values['observaciones'] is None:
            values['observaciones'] = ''
        return values


class FolioCorrectionInput(Command):
    base_version = BaseVersionField()
    folio = StrictCharField(max_length=20)
    motivo = NameField(min_length=10, max_length=1000)

    def validate_folio(self, value):
        from django.core.exceptions import ValidationError as DjangoValidationError
        from .models import normalize_folio
        try:
            normalize_folio(value)
        except DjangoValidationError as exc:
            raise serializers.ValidationError(exc.messages) from exc
        return value
