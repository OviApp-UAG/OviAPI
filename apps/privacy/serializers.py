from rest_framework import serializers

from apps.accounts.serializers import NameField, PhoneField, EmailField

from apps.accounts.serializers import StrictBooleanField, StrictCharField, StrictSerializer, UUID4Field
from apps.accounts.contacts import ContactFormatError, normalize_email, normalize_phone
from apps.core.domain import PositiveInteger


class ContactClaimField(StrictCharField):
    def to_internal_value(self, value):
        value = super().to_internal_value(value)
        if not value:
            return value
        if '@' in value:
            try:
                return normalize_email(value)
            except ContactFormatError:
                self.fail('invalid')
        try:
            return normalize_phone(value)
        except ContactFormatError:
            self.fail('invalid')


class CreatePrivacyRequestSerializer(StrictSerializer):
    TYPES = ('ACCESS', 'RECTIFICATION', 'CANCELLATION', 'OPPOSITION', 'DISSOCIATION')
    operation_id = UUID4Field()
    request_type = serializers.ChoiceField(choices=TYPES)
    motivo = StrictCharField(min_length=10, max_length=1000, trim_whitespace=True)
    legal_exception = StrictBooleanField(required=False, default=False)
    legal_exception_ref = StrictCharField(required=False, allow_blank=True, max_length=500, default='')
    contact_claim = ContactClaimField(required=False, allow_blank=True, max_length=254, default='')
    subject_id = UUID4Field(required=False)
    verification_reference = StrictCharField(required=False, min_length=10, max_length=500)


class PrivacyAccountChangesSerializer(StrictSerializer):
    nombre = NameField(required=False)
    phone = PhoneField(required=False)
    email = EmailField(required=False)


class ResolvePrivacyRequestSerializer(StrictSerializer):
    operation_id = UUID4Field()
    base_version = PositiveInteger(min_value=1)
    decision = serializers.ChoiceField(choices=('APPROVED', 'PARTIALLY_APPROVED', 'REJECTED'))
    motivo = StrictCharField(min_length=10, max_length=1000, trim_whitespace=True)
    exception_validated = StrictBooleanField(required=False, default=False)
    treatment = serializers.ChoiceField(choices=('ACCESS_ACCOUNT', 'RECTIFY_ACCOUNT', 'BLOCK_ACCOUNT', 'DISSOCIATE_ACCOUNT'), required=False)
    changes = PrivacyAccountChangesSerializer(required=False)
    fields = serializers.ListField(child=serializers.ChoiceField(choices=('nombre', 'phone', 'email', 'credentials')), required=False, allow_empty=False)
