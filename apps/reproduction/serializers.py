from rest_framework import serializers
from apps.accounts.serializers import NameField, StrictCharField, StrictBooleanField, StrictSerializer
from apps.core.domain import Command, UUID4Field, StrictDate, StrictNumber
from apps.core.domain import PositiveInteger
from apps.ranches.serializers import BaseVersion
from apps.animals.serializers import ParentInput, MissingInput


class OffspringInput(StrictSerializer):
    client_ref = UUID4Field()
    folio = StrictCharField(max_length=20)
    condicion_nacimiento = serializers.ChoiceField(choices=['LIVE', 'STILLBORN'])
    sexo = serializers.ChoiceField(choices=['MALE', 'FEMALE', 'UNDETERMINED'])
    raza_codigo = StrictCharField(max_length=40)
    color_codigo = StrictCharField(max_length=40)
    padre = ParentInput()
    peso_nacimiento_kg = StrictNumber(max_digits=6, decimal_places=2, min_value=0.01, required=False, allow_null=True)
    faltantes = serializers.ListField(child=MissingInput(), required=False, max_length=20)


class InstitutionalResolveInput(Command):
    base_version = PositiveInteger(min_value=1)
    decision = serializers.ChoiceField(choices=['APPROVE', 'REJECT'])
    motivo = NameField(min_length=10, max_length=1000)

class BirthInput(Command):
    madre_id = UUID4Field()
    fecha_efectiva = StrictDate()
    hora_efectiva = StrictCharField(max_length=32, required=False, allow_null=True)
    responsable_id = UUID4Field()
    gestacion_id = UUID4Field(required=False, allow_null=True)
    crias = serializers.ListField(child=OffspringInput(), min_length=1, max_length=1000)
    evidence_ids = serializers.ListField(child=UUID4Field(), required=False, max_length=20)
    motivo_historico = NameField(min_length=10, max_length=1000, required=False)
    motivo_sin_gestacion = NameField(min_length=10, max_length=1000, required=False)
    motivo = NameField(min_length=10, max_length=1000, required=False)
    cantidad_extra_confirmada = StrictBooleanField(required=False)
    reservation_id = UUID4Field(required=False, allow_null=True)

    def validate(self, values):
        if not values.get('gestacion_id') and not values.get('motivo_sin_gestacion'):
            raise serializers.ValidationError('Sin gestación previa, indica el motivo de la regularización.')
        if len(values['crias']) > 10 and (not values.get('cantidad_extra_confirmada') or not values.get('motivo')):
            raise serializers.ValidationError('Más de diez crías requieren confirmación y motivo.')
        return values


class DuplicateResolveInput(Command):
    """DOC-002 §1.6.6: decisión, versión revisada del primer envío y Motivo.

    §1.6.1: una transición lleva además `base_version`, aquí la de la revisión que se resuelve.
    """
    base_version = BaseVersion()
    decision = serializers.ChoiceField(choices=['LINK_DUPLICATE', 'ADMIT_DISTINCT'])
    first_resource_version = BaseVersion()
    motivo = NameField(min_length=10, max_length=1000)
