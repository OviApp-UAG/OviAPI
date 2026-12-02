"""Entradas de la oferta comercial (DOC-002 §1.6.2 «Oferta» y §1.6.11)."""
import re

from rest_framework import serializers

from apps.accounts.serializers import (
    EmailField, NameField, PhoneField, StrictBooleanField, StrictSerializer, UUID4Field,
)
from apps.core.domain import Command, StrictNumber
from apps.core.versioning import BaseVersionField

from .models import CONTACT_CHANNELS, OFFER_STATUSES, VISIBILITIES

#: Campos del animal que el dueño puede elegir mostrar (REGLAS §12: raza, sexo, edad conocida
#: o aproximada e identificación pública elegida). Lo demás de la ficha nunca sale en la oferta.
ANIMAL_PUBLIC_FIELDS = ('raza_codigo', 'sexo', 'edad', 'folio')
MAX_PHOTOS = 10

_EMAIL_LIKE = re.compile(r'[^\s@]+@[^\s@]+\.[^\s@]+')
_PHONE_LIKE = re.compile(r'(?:\d[\s().-]{0,2}){10,}')


class PublicText(NameField):
    """Texto que verá la audiencia: no admite teléfonos ni correos escritos a mano.

    El único contacto publicado es ``contacto_autorizado``, con consentimiento del dueño
    (REGLAS §12 y aviso contextual «Oferta/contacto»).
    """

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if _EMAIL_LIKE.search(value) or _PHONE_LIKE.search(value):
            raise serializers.ValidationError(
                'No escribas teléfonos ni correos aquí; usa el contacto autorizado.', code='invalid',
            )
        return value


class ContactInput(StrictSerializer):
    canal = serializers.ChoiceField(choices=CONTACT_CHANNELS)
    valor = NameField(min_length=1, max_length=254)
    consentimiento = StrictBooleanField()

    def validate(self, values):
        if values['consentimiento'] is not True:
            raise serializers.ValidationError({'consentimiento': 'El contacto requiere consentimiento expreso.'})
        field = PhoneField() if values['canal'] == 'PHONE' else EmailField()
        try:
            values['valor'] = field.run_validation(values['valor'])
        except serializers.ValidationError as exc:
            raise serializers.ValidationError({'valor': exc.detail}) from None
        return values


class PhotoIds(serializers.ListField):
    child = UUID4Field()

    def __init__(self, **kwargs):
        super().__init__(allow_empty=True, max_length=MAX_PHOTOS, **kwargs)

    def to_internal_value(self, data):
        values = super().to_internal_value(data)
        if len(set(values)) != len(values):
            raise serializers.ValidationError('No repitas fotos.', code='invalid')
        return values


class OfferFields(StrictSerializer):
    descripcion = PublicText(min_length=1, max_length=1000)
    photo_ids = PhotoIds()
    precio_mxn = StrictNumber(max_digits=12, decimal_places=2, min_value=0.01, required=False, allow_null=True)
    municipio = NameField(min_length=1, max_length=120)
    contacto_autorizado = ContactInput()
    visibilidad = serializers.ChoiceField(choices=VISIBILITIES)


class OfferInput(OfferFields, Command):
    animal_id = UUID4Field()


class OfferPatchInput(OfferFields, Command):
    """PATCH: solo campos editables; ni el animal ni el estado se asignan por aquí."""
    base_version = BaseVersionField()

    def get_fields(self):
        fields = super().get_fields()
        for name, field in fields.items():
            if name not in ('operation_id', 'base_version'):
                field.required = False
        return fields

    def validate(self, values):
        if not values.keys() - {'operation_id', 'base_version'}:
            raise serializers.ValidationError('Indica al menos un campo editable.')
        return values


class Transition(Command):
    base_version = BaseVersionField()


class AudienceInput(StrictSerializer):
    visibilidad = serializers.ChoiceField(choices=VISIBILITIES)
    association_id = UUID4Field()


class AnimalFieldList(serializers.ListField):
    child = serializers.ChoiceField(choices=ANIMAL_PUBLIC_FIELDS)

    def __init__(self, **kwargs):
        super().__init__(allow_empty=True, **kwargs)

    def to_internal_value(self, data):
        values = super().to_internal_value(data)
        if len(set(values)) != len(values):
            raise serializers.ValidationError('No repitas campos.', code='invalid')
        return sorted(values)


class PublishInput(Transition):
    campos_publicos_confirmados = AnimalFieldList()
    audiencia_confirmada = AudienceInput()


class PauseInput(Transition):
    motivo = NameField(min_length=10, max_length=1000)


class ReserveInput(Transition):
    nota_reserva = PublicText(min_length=1, max_length=500, required=False)


class CloseInput(Transition):
    motivo_cierre = NameField(min_length=10, max_length=1000)
    movement_id = UUID4Field(required=False)


STATUS_FILTER = serializers.ChoiceField(choices=OFFER_STATUSES)
SEX_FILTER = serializers.ChoiceField(choices=['MALE', 'FEMALE', 'UNDETERMINED'])
