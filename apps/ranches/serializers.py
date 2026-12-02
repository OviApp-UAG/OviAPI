import re
from importlib.resources import files
from uuid import UUID
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from rest_framework import serializers

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import NameField, PhoneField, StrictCharField, StrictSerializer
from apps.core.versioning import BaseVersionField


COUNTRIES = frozenset(
    line.split()[0]
    for line in files('tzdata.zoneinfo').joinpath('iso3166.tab').read_text(encoding='utf-8').splitlines()
    if line and not line.startswith('#')
)


class OperationId(serializers.UUIDField):
    def to_internal_value(self, data):
        if not isinstance(data, str) or not re.fullmatch(
            r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', data,
        ):
            self.fail('invalid', value=data)
        value = UUID(data)
        if value.version != 4:
            self.fail('invalid', value=data)
        return value


class BaseVersion(BaseVersionField):
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if value > 2147483647:
            raise serializers.ValidationError('Versión fuera de rango.', code='out_of_range')
        return value


class Coordinate(serializers.DecimalField):
    def to_internal_value(self, data):
        if type(data) not in (int, float):
            self.fail('invalid')
        return super().to_internal_value(data)


class OnlineOperation(StrictSerializer):
    operation_id = OperationId()


class VersionedOperation(OnlineOperation):
    base_version = BaseVersion()


class ReasonOperation(VersionedOperation):
    motivo = NameField(min_length=10, max_length=1000)


class OptionalReasonOperation(ReasonOperation):
    motivo = NameField(min_length=10, max_length=1000, required=False)


class RanchCreate(OnlineOperation):
    nombre = NameField(source='name', min_length=2, max_length=120)
    pais = StrictCharField(source='country', min_length=2, max_length=2, trim_whitespace=False)
    estado = NameField(source='state', max_length=120)
    municipio = NameField(source='municipality', max_length=120)
    localidad = NameField(source='locality', max_length=120)
    ubicacion_descriptiva = NameField(source='descriptive_location', max_length=1000)
    timezone = StrictCharField(max_length=64)
    upp = NameField(max_length=64, allow_null=True, required=False)
    direccion = NameField(source='address', max_length=500, allow_null=True, required=False)
    latitude = Coordinate(9, 6, min_value=-90, max_value=90, allow_null=True, required=False)
    longitude = Coordinate(9, 6, min_value=-180, max_value=180, allow_null=True, required=False)

    def validate_pais(self, value):
        if value not in COUNTRIES:
            raise serializers.ValidationError('Código de país desconocido.')
        return value

    def validate_timezone(self, value):
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError):
            raise serializers.ValidationError('Zona IANA desconocida.') from None
        if '/' not in value and value != 'UTC':
            raise serializers.ValidationError('Usa una zona IANA explícita.')
        return value

    def validate(self, attrs):
        if (('latitude' in attrs) != ('longitude' in attrs)
                or (attrs.get('latitude') is None) != (attrs.get('longitude') is None)):
            raise serializers.ValidationError({'latitude': 'Envía o retira ambas coordenadas juntas.'})
        for field in ('upp', 'address'):
            if field in attrs and attrs[field] is None:
                attrs[field] = ''
        return attrs


class RanchUpdate(RanchCreate, VersionedOperation):
    motivo = NameField(min_length=10, max_length=1000, required=False)

    def get_fields(self):
        fields = super().get_fields()
        for name, field in fields.items():
            if name not in ('operation_id', 'base_version'):
                field.required = False
        return fields

    def validate(self, attrs):
        attrs = super().validate(attrs)
        if not (attrs.keys() - {'operation_id', 'base_version', 'motivo'}):
            raise serializers.ValidationError('Envía al menos un campo editable.')
        return attrs


class RanchPermissionList(StrictSerializer):
    permissions = serializers.ListField(
        child=serializers.ChoiceField(choices=[item.value for item in PermissionCode]),
        max_length=len(PermissionCode),
    )

    def validate_permissions(self, value):
        if len(value) != len(set(value)):
            raise serializers.ValidationError('No se admiten permisos repetidos.')
        return sorted(value)


class MemberPermissionsUpdate(ReasonOperation, RanchPermissionList):
    pass


class OwnerInvitationCreate(OnlineOperation, RanchPermissionList):
    telefono = PhoneField(source='phone')
    profile = serializers.ChoiceField(choices=['OWNER', 'WORKER', 'PRIVATE_VETERINARIAN', 'ASSOCIATION_VETERINARIAN', 'PRIVATE_VET', 'ASSOCIATION_VET'])
