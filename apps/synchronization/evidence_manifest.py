"""Evidence identities frozen with the offline capture, before any bytes arrive."""
import re

from rest_framework.exceptions import ValidationError

from apps.accounts.serializers import StrictCharField, StrictSerializer, UUID4Field


MAX_DECLARED_EVIDENCE = 20


class Sha256Field(StrictCharField):
    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if re.fullmatch(r'[0-9a-f]{64}', value) is None:
            raise ValidationError('Se requiere SHA-256 en hexadecimal minúsculo.', code='invalid_format')
        return value


class DeclaredEvidenceInput(StrictSerializer):
    file_id = UUID4Field()
    sha256 = Sha256Field(trim_whitespace=False)


def normalize_declared_evidence(items):
    return sorted(({'file_id': str(item['file_id']), 'sha256': item['sha256']} for item in items),
                  key=lambda item: item['file_id'])


def pending_declared_evidence(operation):
    """Resolve delivery from immutable file bytes and their recorded historical link."""
    from apps.storage.models import EvidenceLink

    if operation.kind == 'ANIMAL_PURCHASE':
        target = {'animal_id': operation.resource_id, 'purpose__in': ('PURCHASE', 'ANIMAL')}
    else:
        birth_id = operation.resource_id
        if operation.kind == 'BIRTH_REVIEW':
            from apps.reproduction.reservation_models import BirthReview
            birth_id = BirthReview.objects.filter(pk=birth_id, ranch_id=operation.ranch_id,
                                                 status='CONFIRMED').values_list('admitted_birth_id', flat=True).first()
        target = {'birth_id': birth_id, 'purpose': 'BIRTH'}
    expected = {item['file_id']: item['sha256'] for item in operation.declared_evidence}
    resource_key = 'animal_id' if operation.kind == 'ANIMAL_PURCHASE' else 'birth_id'
    received = {}
    if target[resource_key] is not None:
        received = {str(file_id): digest for file_id, digest in EvidenceLink.objects.filter(
            **target, ranch_id=operation.ranch_id, file_id__in=expected, file__status='AVAILABLE',
            file__ranch_id=operation.ranch_id, file__uploader_id=operation.author_id,
        ).values_list('file_id', 'file__input_sha256')}
    return [{'resource_type': 'EvidenceFile', 'resource_id': file_id, 'field': 'evidence_ids'}
            for file_id, digest in expected.items() if received.get(file_id) != digest]
