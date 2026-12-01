from rest_framework import serializers
from apps.accounts.serializers import NameField, StrictSerializer, StrictCharField, StrictBooleanField
from apps.core.domain import Command, UUID4Field, PositiveInteger, StrictNumber, StrictDate
from apps.core.versioning import BaseVersionField
from apps.core.domain import TimeWithZoneField


class ProductInput(Command):
    nombre = NameField(min_length=2, max_length=120)
    tipo = serializers.ChoiceField(choices=['MEDICATION', 'VACCINE', 'OTHER'])
    unidad = StrictCharField(max_length=30)
    principio_activo = NameField(max_length=120, required=False)
    concentracion = NameField(max_length=120, required=False)
    via = NameField(max_length=80, required=False)
    fabricante = NameField(max_length=120, required=False)
    fuente = NameField(max_length=1000, required=False)


class ProductUpdateInput(ProductInput):
    base_version = BaseVersionField()
    activo = StrictBooleanField(required=False)

    def get_fields(self):
        fields = super().get_fields()
        for name, field in fields.items():
            if name not in ('operation_id', 'base_version'):
                field.required = False
        return fields

    def validate(self, values):
        if not values.keys() - {'operation_id', 'base_version'}:
            raise serializers.ValidationError('Indica los datos que cambian.')
        return values


class TreatmentInput(Command):
    fecha_efectiva = StrictDate()
    hora_efectiva = TimeWithZoneField(required=False, allow_null=True)
    responsable_id = UUID4Field()
    producto_id = UUID4Field()
    producto_version = PositiveInteger(min_value=1)
    cantidad = StrictNumber(max_digits=12, decimal_places=3, min_value=0.001)
    unidad = serializers.ChoiceField(choices=['mL', 'L', 'mg', 'g', 'kg', 'UI', 'dosis'])
    via = NameField(min_length=1, max_length=80)
    motivo = NameField(min_length=10, max_length=1000)
    proxima_fecha = StrictDate(required=False, allow_null=True)
    retiro_carne_dias = PositiveInteger(min_value=0, max_value=36500, required=False, allow_null=True)
    retiro_leche_dias = PositiveInteger(min_value=0, max_value=36500, required=False, allow_null=True)

    def validate(self, values):
        if values.get('proxima_fecha') and values['proxima_fecha'] < values['fecha_efectiva']:
            raise serializers.ValidationError({'proxima_fecha': 'La siguiente aplicación no puede anteceder a esta.'})
        return values


class ExcludedAnimalInput(StrictSerializer):
    animal_id = UUID4Field()
    motivo = NameField(min_length=10, max_length=1000)


class TreatmentBatchInput(TreatmentInput):
    """Sanidad común más los miembros exactos del lote (DOC-002 §1.6.2.D y §1.6.2.E)."""
    MAX_MEMBERS = 5000

    animal_ids = serializers.ListField(child=UUID4Field(), min_length=1, max_length=MAX_MEMBERS)
    excluded_animal_ids = serializers.ListField(child=ExcludedAnimalInput(), max_length=MAX_MEMBERS, required=False)

    def validate(self, values):
        values = super().validate(values)
        included = values['animal_ids']
        excluded = [item['animal_id'] for item in values.get('excluded_animal_ids', [])]
        if len(set(included)) != len(included):
            raise serializers.ValidationError({'animal_ids': 'No repitas animales.'})
        if len(set(excluded)) != len(excluded):
            raise serializers.ValidationError({'excluded_animal_ids': 'No repitas animales excluidos.'})
        if set(included) & set(excluded):
            raise serializers.ValidationError({'excluded_animal_ids': 'Un animal no puede estar aplicado y excluido a la vez.'})
        if len(included) + len(excluded) > self.MAX_MEMBERS:
            raise serializers.ValidationError({'animal_ids': 'El lote supera el máximo de miembros por operación.'})
        return values


class TreatmentCorrectionInput(TreatmentInput):
    base_version = BaseVersionField()

    def get_fields(self):
        fields = super().get_fields()
        for name, field in fields.items():
            if name not in ('operation_id', 'base_version', 'motivo'):
                field.required = False
        return fields

    def validate(self, values):
        if ('producto_id' in values) != ('producto_version' in values):
            raise serializers.ValidationError('Aporta producto y versión juntos.')
        if not values.keys() - {'operation_id', 'base_version', 'motivo'}:
            raise serializers.ValidationError('Indica los campos a corregir.')
        return values


class MissingResolutionInput(Command):
    base_version = BaseVersionField()
    decision = serializers.ChoiceField(choices=['RECOVERED', 'CLOSED'])
    fecha_efectiva = StrictDate()
    hora_efectiva = TimeWithZoneField(required=False, allow_null=True)
    responsable_id = UUID4Field()
    motivo = NameField(min_length=10, max_length=1000)


class AlertRecognition(StrictSerializer):
    alerta_id = UUID4Field()
    version = PositiveInteger(min_value=1)


class FactInput(Command):
    fecha_efectiva = StrictDate()
    hora_efectiva = TimeWithZoneField(required=False, allow_null=True)
    responsable_id = UUID4Field()
    motivo = NameField(min_length=10, max_length=1000, required=False)
    causa = NameField(max_length=1000, allow_null=True, required=False)
    alertas_reconocidas = serializers.ListField(child=AlertRecognition(), required=False, max_length=100)


class OriginVersion(StrictSerializer):
    animal_id = UUID4Field()
    version = PositiveInteger(min_value=1)


class ExternalPartyInput(StrictSerializer):
    nombre = NameField(min_length=2, max_length=120)
    referencia = NameField(max_length=120, required=False)
    contacto = StrictCharField(max_length=254, required=False)


class ExternalExitInput(FactInput):
    animal_ids = serializers.ListField(child=UUID4Field(), min_length=1, max_length=100)
    versiones_origen = serializers.ListField(child=OriginVersion(), min_length=1, max_length=100)
    tipo = serializers.ChoiceField(choices=['EXTERNAL_SALE', 'DONATION', 'SLAUGHTER', 'VENTA', 'DONACION', 'SACRIFICIO'])
    destinatario_externo = ExternalPartyInput(required=False)
    importe_mxn = StrictNumber(max_digits=12, decimal_places=2, min_value=0, required=False)
    evidence_ids = serializers.ListField(child=UUID4Field(), max_length=20, required=False)

    def validate(self, values):
        identities = [item['animal_id'] for item in values['versiones_origen']]
        if len(identities) != len(set(identities)) or set(identities) != set(values['animal_ids']):
            raise serializers.ValidationError('Las versiones deben corresponder exactamente al lote.')
        return values
