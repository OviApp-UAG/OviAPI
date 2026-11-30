"""Normalización de contactos según DOC-002 §1.6.2.C.

Hay una sola forma canónica para comparar contactos:

- Teléfono: E.164 (``+`` y dígitos ASCII).
- Correo: solo ASCII; el dominio se guarda en minúsculas y la comparación usa
  la dirección completa en minúsculas ASCII. En la base la restricción y la
  búsqueda de titulares usan ``Lower('email')``, equivalente al ser todo ASCII.
"""

import re

import phonenumbers
from django.core.exceptions import ValidationError
from django.core.validators import validate_email

PHONE_INPUT_MAX_LENGTH = 32
EMAIL_MAX_LENGTH = 254
# Solo «+», dígitos ASCII y separadores habituales; sin extensiones ni control.
PHONE_INPUT_PATTERN = re.compile(r'\+[0-9][0-9 ()\-]*', re.ASCII)


class ContactFormatError(ValueError):
    def __init__(self, code='invalid_format'):
        super().__init__(code)
        self.code = code


def normalize_phone(value):
    """Devuelve el número en E.164. Exige ``+``: nunca se supone un país."""
    if not isinstance(value, str) or len(value) > PHONE_INPUT_MAX_LENGTH:
        raise ContactFormatError()
    if not PHONE_INPUT_PATTERN.fullmatch(value):
        raise ContactFormatError()
    try:
        number = phonenumbers.parse(value, None)
    except phonenumbers.NumberParseException as exc:
        raise ContactFormatError() from exc
    if number.extension or not phonenumbers.is_valid_number(number):
        raise ContactFormatError()
    normalized = phonenumbers.format_number(number, phonenumbers.PhoneNumberFormat.E164)
    if not re.fullmatch(r'\+[0-9]{1,15}', normalized, re.ASCII):
        raise ContactFormatError()
    return normalized


def normalize_email(value):
    """Valida la dirección y pone el dominio en minúsculas; la parte local se conserva.

    Se rechazan partes locales y dominios no ASCII: evitan equivalencias Unicode
    (por ejemplo el signo Kelvin U+212A) que la base y Python normalizan distinto.
    """
    if not isinstance(value, str):
        raise ContactFormatError()
    value = value.strip()
    if not value:
        raise ContactFormatError()
    if len(value) > EMAIL_MAX_LENGTH:
        raise ContactFormatError('out_of_range')
    if not value.isascii() or any(not char.isprintable() for char in value):
        raise ContactFormatError()
    try:
        validate_email(value)
    except ValidationError as exc:
        raise ContactFormatError() from exc
    local, _, domain = value.rpartition('@')
    return f'{local}@{domain.lower()}'


def canonical_email(value):
    """Forma de comparación: minúsculas ASCII de la dirección completa."""
    return (value or '').lower()


def canonical_contact(channel, value):
    return canonical_email(value) if channel == 'EMAIL' else (value or '')


def same_contact(channel, first, second):
    return bool(first) and bool(second) and canonical_contact(channel, first) == canonical_contact(channel, second)
