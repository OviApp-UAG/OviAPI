from django.core.exceptions import ValidationError
from django.utils.translation import ngettext


class NotOnlyWhitespaceValidator:
    """Rechaza una contraseña formada solo por espacios en blanco.

    La contraseña no se recorta ni se normaliza; solo se impide este caso.
    """

    def validate(self, password, user=None):
        if not password.strip():
            raise ValidationError(
                'La contraseña no puede estar formada solo por espacios.',
                code='password_only_whitespace',
            )

    def get_help_text(self):
        return 'La contraseña no puede estar formada solo por espacios.'


class MaximumLengthValidator:
    """Rechaza contraseñas más largas que el máximo de la regla 2.5 (128)."""

    def __init__(self, max_length=128):
        self.max_length = max_length

    def validate(self, password, user=None):
        if len(password) > self.max_length:
            raise ValidationError(
                ngettext(
                    'La contraseña admite como máximo %(max_length)d carácter.',
                    'La contraseña admite como máximo %(max_length)d caracteres.',
                    self.max_length,
                ),
                code='password_too_long',
                params={'max_length': self.max_length},
            )

    def get_help_text(self):
        return ngettext(
            'La contraseña admite como máximo %(max_length)d carácter.',
            'La contraseña admite como máximo %(max_length)d caracteres.',
            self.max_length,
        ) % {'max_length': self.max_length}
