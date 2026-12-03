import datetime
import re
import unicodedata

from django.contrib.auth import password_validation
from django.core.exceptions import ValidationError as DjangoValidationError
from rest_framework import serializers
from rest_framework.exceptions import ErrorDetail, ValidationError

from .contacts import ContactFormatError, normalize_email, normalize_phone
from apps.core.versioning import BaseVersionField

from .services import CODE_DIGITS, current_privacy_notice_version


def instant(value):
    """Instante de salida en UTC con sufijo ``Z`` (DOC-002 §1.6.2.B)."""
    if value is None:
        return None
    return serializers.DateTimeField(default_timezone=datetime.timezone.utc).to_representation(value)


class StrictSerializer(serializers.Serializer):
    """Rechaza un cuerpo que no sea objeto y cualquier campo no enumerado (§1.6.1)."""

    def to_internal_value(self, data):
        if isinstance(data, dict):
            unknown = sorted(set(data) - set(self.fields))
            if unknown:
                raise ValidationError({
                    name: [ErrorDetail('Campo no permitido.', code='invalid')] for name in unknown
                })
        return super().to_internal_value(data)


class StrictCharField(serializers.CharField):
    """Cadena JSON sin conversiones implícitas desde números o booleanos."""

    def to_internal_value(self, data):
        if not isinstance(data, str):
            raise ValidationError([ErrorDetail('Se requiere una cadena de texto.', code='invalid_format')])
        return super().to_internal_value(data)


def _format_error():
    return ValidationError([ErrorDetail('El formato del dato es incorrecto.', code='invalid_format')])


class PhoneField(StrictCharField):
    def __init__(self, **kwargs):
        super().__init__(trim_whitespace=False, **kwargs)

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        try:
            return normalize_phone(value)
        except ContactFormatError:
            raise _format_error() from None


class EmailField(StrictCharField):
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        try:
            return normalize_email(value)
        except ContactFormatError as exc:
            if exc.code == 'out_of_range':
                raise ValidationError([ErrorDetail('Máximo 254 caracteres.', code='out_of_range')]) from None
            raise _format_error() from None


VISIBLE_CATEGORIES = ('L', 'N', 'P', 'S')


class NameField(StrictCharField):
    """Nombre visible: sin caracteres de control y con al menos un carácter visible."""

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if any(unicodedata.category(char) in ('Cc', 'Cs', 'Zl', 'Zp') for char in value):
            raise _format_error()
        if not any(unicodedata.category(char)[0] in VISIBLE_CATEGORIES for char in value):
            raise _format_error()
        return value


class CodeField(StrictCharField):
    """Código de verificación: se recortan los extremos y se exigen exactamente
    ``CODE_DIGITS`` dígitos ASCII. Otro formato es 400 sin consumir intento.
    No se convierte a entero: los ceros a la izquierda se conservan."""

    def __init__(self, **kwargs):
        super().__init__(trim_whitespace=True, max_length=128, **kwargs)

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if not re.fullmatch(f'[0-9]{{{CODE_DIGITS}}}', value, re.ASCII):
            raise _format_error()
        return value


class StrictBooleanField(serializers.BooleanField):
    def to_internal_value(self, data):
        if type(data) is not bool:
            raise ValidationError([ErrorDetail('Se requiere true o false.', code='invalid_format')])
        return data


class UUID4Field(serializers.UUIDField):
    """UUID v4 in its canonical string form; never coerce JSON integers."""

    def to_internal_value(self, value):
        if not isinstance(value, str) or re.fullmatch(r'[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}', value) is None:
            self.fail('invalid')
        result = super().to_internal_value(value)
        if result.version != 4:
            self.fail('invalid')
        return result


class DemoAccessSerializer(StrictSerializer):
    code = serializers.RegexField(r'\A[A-Za-z0-9_-]{43}\Z', trim_whitespace=False)
    device_id = UUID4Field()


class LoginSerializer(StrictSerializer):
    identifier = StrictCharField(trim_whitespace=False, min_length=1, max_length=254)
    password = StrictCharField(trim_whitespace=False, min_length=1, max_length=128, write_only=True)
    client_type = serializers.ChoiceField(choices=("WEB", "MOBILE"))
    device_id = UUID4Field()
    device_name = StrictCharField(max_length=120, required=False, allow_blank=True, default="")


class RefreshSerializer(StrictSerializer):
    refresh_token = StrictCharField(trim_whitespace=False, min_length=1, max_length=4096, required=False)


class LogoutSerializer(StrictSerializer):
    refresh_token = StrictCharField(trim_whitespace=False, min_length=1, max_length=4096, required=False)


class ReauthenticateSerializer(StrictSerializer):
    password = StrictCharField(trim_whitespace=False, min_length=1, max_length=128, write_only=True)


class MePatchSerializer(StrictSerializer):
    nombre = NameField(min_length=2, max_length=120)
    base_version = BaseVersionField()


class RegisterSerializer(StrictSerializer):
    nombre = NameField(min_length=2, max_length=120)
    telefono = PhoneField()
    email = EmailField()
    # La contraseña no se recorta ni normaliza (DOC-002 §1.6.2.C).
    password = StrictCharField(trim_whitespace=False, min_length=15, max_length=128, write_only=True)
    privacy_notice_version = StrictCharField(trim_whitespace=False, min_length=1, max_length=32)
    privacy_accepted = StrictBooleanField()

    def validate_privacy_notice_version(self, value):
        if value != current_privacy_notice_version():
            raise ValidationError([ErrorDetail('Acepta el aviso de privacidad vigente.', code='invalid')])
        return value

    def validate_privacy_accepted(self, value):
        if value is not True:
            raise ValidationError([ErrorDetail('Se requiere aceptar el aviso de privacidad.', code='invalid')])
        return value

    def validate(self, attrs):
        from .models import User

        candidate = User(nombre=attrs['nombre'], phone=attrs['telefono'], email=attrs['email'])
        try:
            password_validation.validate_password(attrs['password'], user=candidate)
        except DjangoValidationError as exc:
            codes = {error.code for error in exc.error_list}
            code = 'out_of_range' if codes & {'password_too_short', 'password_too_long'} else 'invalid'
            raise ValidationError({'password': [ErrorDetail('La contraseña no es aceptable.', code=code)]}) from None
        return attrs


class PhoneVerificationSerializer(StrictSerializer):
    telefono = PhoneField()


class EmailVerificationSerializer(StrictSerializer):
    email = EmailField()


class ConfirmVerificationSerializer(StrictSerializer):
    code = CodeField()


def own_user_data(user, memberships=None):
    """Usuario propio (DOC-002 §1.6.2.F). Nunca incluye contraseña ni hash."""
    return {
        'id': str(user.public_id),
        'version': user.version,
        'created_at': instant(user.date_joined),
        'updated_at': instant(user.updated_at),
        'nombre': user.nombre,
        'telefono': user.phone,
        'email': user.email,
        'phone_verified': user.phone_verified,
        'email_verified': user.email_verified,
        'memberships': memberships or [],
    }


def challenge_data(challenge):
    """Desafio (DOC-002 §1.6.2.F): sin código ni destinatario."""
    return {
        'challenge_id': str(challenge.id),
        'status': 'PENDING',
        'expires_at': instant(challenge.expires_at),
    }


def confirmation_data(challenge):
    return {
        'challenge_id': str(challenge.id),
        'status': 'VERIFIED',
        'channel': challenge.channel,
        'verified_at': instant(challenge.verified_at),
    }
