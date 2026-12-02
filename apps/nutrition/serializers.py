from rest_framework import serializers
from apps.accounts.serializers import NameField, StrictCharField, StrictSerializer
from apps.core.domain import Command, UUID4Field, PositiveInteger, StrictDate, StrictNumber
from apps.core.versioning import BaseVersionField
from .applicability import DIMENSIONS


def number(**kwargs):
    return StrictNumber(max_digits=16, decimal_places=6, **kwargs)


class AnalysisInput(StrictSerializer):
    nutriente_codigo = StrictCharField(max_length=40)
    valor = number(min_value=0)
    unidad = StrictCharField(max_length=30)
    base = serializers.ChoiceField(choices=['DM', 'TCO'])


class IngredientInput(Command):
    nombre = NameField(min_length=2, max_length=120)
    unidad_compra = StrictCharField(max_length=30)
    kg_por_unidad = number(min_value=0.000001)
    precio_mxn_kg_tco = StrictNumber(max_digits=13, decimal_places=6, min_value=0, allow_null=True, required=False)
    fraccion_ms = StrictNumber(max_digits=7, decimal_places=6, min_value=0, max_value=1, allow_null=True, required=False)
    analisis = serializers.ListField(child=AnalysisInput(), allow_null=True, required=False, max_length=50)
    fuente = NameField(min_length=1, max_length=1000)
    fecha_fuente = StrictDate()
    base_version = BaseVersionField(required=False)
    motivo = NameField(min_length=10, max_length=1000, required=False)

    def validate_analisis(self, values):
        codes = [(value['nutriente_codigo'], value['unidad'], value['base']) for value in values or []]
        if len(set(codes)) != len(codes):
            raise serializers.ValidationError('No repitas nutriente, unidad y base.')
        return values


class LimitInput(StrictSerializer):
    nutriente_codigo = StrictCharField(max_length=40)
    unidad = StrictCharField(max_length=30)
    base = serializers.ChoiceField(choices=['DM', 'TCO'])
    minimo = number(min_value=0, allow_null=True, required=False)
    maximo = number(min_value=0, allow_null=True, required=False)

    def validate(self, values):
        low, high = values.get('minimo'), values.get('maximo')
        if low is None and high is None:
            raise serializers.ValidationError('Indica al menos un límite conocido.')
        if low is not None and high is not None and low > high:
            raise serializers.ValidationError('El mínimo no puede superar el máximo.')
        return values


class RestrictionInput(StrictSerializer):
    ingrediente_id = UUID4Field()
    minimo_fraccion = number(min_value=0, max_value=1, allow_null=True, required=False)
    maximo_fraccion = number(min_value=0, max_value=1, allow_null=True, required=False)

    def validate(self, values):
        low, high = values.get('minimo_fraccion'), values.get('maximo_fraccion')
        if (low is None and high is None) or (low is not None and high is not None and low > high):
            raise serializers.ValidationError('Indica límites conocidos y ordenados.')
        return values


class ProfileCriteriaInput(StrictSerializer):
    sexo = serializers.ChoiceField(choices=sorted(DIMENSIONS['sexo']), required=False)
    gestacion = serializers.ChoiceField(choices=sorted(DIMENSIONS['gestacion']), required=False)
    lactancia = serializers.ChoiceField(choices=sorted(DIMENSIONS['lactancia']), required=False)
    sanidad = serializers.ChoiceField(choices=sorted(DIMENSIONS['sanidad']), required=False)


class ProfileInput(Command):
    nombre = NameField(min_length=2, max_length=120)
    especie = StrictCharField(max_length=40)
    categoria = StrictCharField(max_length=40)
    situacion_fisiologica = StrictCharField(max_length=80)
    criterios = ProfileCriteriaInput(required=False)
    fuente = NameField(min_length=1, max_length=1000)
    vigencia_desde = StrictDate()
    vigencia_hasta = StrictDate(allow_null=True, required=False)
    peso_desde_kg = StrictNumber(max_digits=12, decimal_places=6, min_value=0.000001, allow_null=True, required=False)
    peso_hasta_kg = StrictNumber(max_digits=12, decimal_places=6, min_value=0.000001, allow_null=True, required=False)
    limites = serializers.ListField(child=LimitInput(), min_length=1, max_length=50)
    restricciones_ingredientes = serializers.ListField(child=RestrictionInput(), required=False, max_length=100)

    def validate(self, values):
        criteria = values.get('criterios', {})
        label = values['situacion_fisiologica']
        for key in ('gestacion', 'lactancia', 'sanidad'):
            if label in DIMENSIONS[key] and key in criteria and criteria[key] != label:
                raise serializers.ValidationError({'criterios': 'La situación y el criterio de la misma dimensión se contradicen.'})
        maternal = ('gestacion' in criteria or 'lactancia' in criteria
                    or label in DIMENSIONS['gestacion'] or label in DIMENSIONS['lactancia'])
        if maternal and criteria.get('sexo') == 'MALE':
            raise serializers.ValidationError({'criterios': 'Los estados de gestación y lactancia materna corresponden a hembras.'})
        if (criteria.get('gestacion', label) == 'NO_DIAGNOSIS'
                and criteria.get('lactancia', label) == 'NURSING'):
            raise serializers.ValidationError({'criterios': 'La lactancia exige aclarar la situación gestacional para este alcance.'})
        codes = [item['nutriente_codigo'] for item in values['limites']]
        ids = [item['ingrediente_id'] for item in values.get('restricciones_ingredientes', [])]
        if len(set(codes)) != len(codes) or len(set(ids)) != len(ids):
            raise serializers.ValidationError('No repitas límites ni restricciones.')
        if values.get('vigencia_hasta') and values['vigencia_desde'] > values['vigencia_hasta']:
            raise serializers.ValidationError({'vigencia_hasta': 'La vigencia está invertida.'})
        low, high = values.get('peso_desde_kg'), values.get('peso_hasta_kg')
        if low is not None and high is not None and low > high:
            raise serializers.ValidationError({'peso_hasta_kg': 'El rango de peso está invertido.'})
        return values


class ComponentInput(StrictSerializer):
    ingrediente_id = UUID4Field()
    version = PositiveInteger(min_value=1)
    fraccion = number(min_value=0.000001, max_value=1)


class FormulaInput(Command):
    nombre = NameField(min_length=2, max_length=120)
    base = serializers.ChoiceField(choices=['TCO'])
    ingredientes = serializers.ListField(child=ComponentInput(), min_length=1, max_length=100)
    perfil_id = UUID4Field(allow_null=True, required=False)
    perfil_version = PositiveInteger(min_value=1, allow_null=True, required=False)
    cantidad_diaria_kg = StrictNumber(max_digits=12, decimal_places=6, min_value=0.000001, required=False, allow_null=True)
    vigencia_desde = StrictDate(required=False, allow_null=True)
    vigencia_hasta = StrictDate(required=False, allow_null=True)
    base_version = BaseVersionField(required=False)
    motivo = NameField(min_length=10, max_length=1000, required=False)

    def validate(self, values):
        if bool(values.get('perfil_id')) != bool(values.get('perfil_version')):
            raise serializers.ValidationError('Aporta o retira perfil y versión juntos.')
        start, end = values.get('vigencia_desde'), values.get('vigencia_hasta')
        if start and end and start > end:
            raise serializers.ValidationError('La vigencia está invertida.')
        return values


class SubstitutionInput(StrictSerializer):
    ingrediente_origen_id = UUID4Field()
    version_origen = PositiveInteger(min_value=1)
    ingrediente_destino_id = UUID4Field()
    version_destino = PositiveInteger(min_value=1)
    fraccion = number(min_value=0.000001, max_value=1)


class EvaluationInput(Command):
    formula_id = UUID4Field()
    formula_version = PositiveInteger(min_value=1)
    perfil_id = UUID4Field()
    perfil_version = PositiveInteger(min_value=1)
    sustituciones = serializers.ListField(child=SubstitutionInput(), required=False, max_length=100)
    fecha_aplicacion = StrictDate(required=False)


class ProfileValidationInput(Command):
    base_version = PositiveInteger(min_value=1)
    evidence_ids = serializers.ListField(child=UUID4Field(), max_length=100)
    motivo = NameField(min_length=10, max_length=1000)


class FormulaValidationInput(ProfileValidationInput):
    evaluation_id = UUID4Field()
    evaluation_version = PositiveInteger(min_value=1)


class NutritionRevocationInput(Command):
    base_version = PositiveInteger(min_value=1)
    motivo = NameField(min_length=10, max_length=1000)


class ProfileRevisionInput(ProfileInput):
    base_version = PositiveInteger(min_value=1)
    motivo = NameField(min_length=10, max_length=1000)


class DietAssignmentInput(Command):
    formula_id = UUID4Field()
    formula_version = PositiveInteger(min_value=1)
    cantidad_diaria_kg = StrictNumber(max_digits=12, decimal_places=6, min_value=0.000001)
    fecha_inicio = StrictDate()
    fecha_fin = StrictDate(allow_null=True, required=False)
    motivo = NameField(min_length=10, max_length=1000)

    def validate(self, values):
        if values.get('fecha_fin') and values['fecha_inicio'] > values['fecha_fin']:
            raise serializers.ValidationError({'fecha_fin': 'El período de asignación está invertido.'})
        return values
