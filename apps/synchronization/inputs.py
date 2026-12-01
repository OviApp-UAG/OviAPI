"""Typed offline envelopes reuse the registered domain input schemas."""
from datetime import datetime

from django.utils import timezone
from rest_framework import serializers

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import NameField, StrictBooleanField, StrictCharField, StrictSerializer
from apps.animals.serializers import AnimalPurchaseInput
from apps.core.domain import PositiveInteger, StrictDate, StrictNumber, UUID4Field
from apps.core.versioning import BaseVersionField
from apps.health.serializers import FactInput, TreatmentInput
from apps.reproduction.serializers import BirthInput
from apps.animals.captures import WeightInput, CorralInput
from apps.animals.weaning import WeaningInput
from apps.health.batches import TreatmentBatchInput
from apps.finances.serializers import EntryCreate as FinancialEntryInput
from .evidence_manifest import DeclaredEvidenceInput, MAX_DECLARED_EVIDENCE, normalize_declared_evidence


KIND_INPUT = {
    'WEIGHT_CREATE': (WeightInput, PermissionCode.MEASUREMENT_CAPTURE, 'INVENTORY'),
    'ISOLATION_CREATE': (FactInput, PermissionCode.ISOLATION_CAPTURE, 'INVENTORY'),
    'REINTEGRATION_CREATE': (FactInput, PermissionCode.ISOLATION_CAPTURE, 'INVENTORY'),
    'TREATMENT_CREATE': (TreatmentInput, PermissionCode.HEALTH_CAPTURE, 'HEALTH'),
    'BIRTH_CREATE': (BirthInput, PermissionCode.BIRTH_CAPTURE, 'BIRTHS'),
    'ANIMAL_CREATE': (AnimalPurchaseInput, PermissionCode.ANIMAL_CAPTURE, 'INVENTORY'),
    'TREATMENT_BATCH_CREATE': (TreatmentBatchInput, PermissionCode.HEALTH_CAPTURE, 'HEALTH'),
    'WEANING_CREATE': (WeaningInput, PermissionCode.ANIMAL_CAPTURE, 'INVENTORY'),
    'CORRAL_ASSIGNMENT': (CorralInput, PermissionCode.ANIMAL_CAPTURE, 'INVENTORY'),
    'DEATH_CREATE': (FactInput, PermissionCode.MORTALITY_CAPTURE, 'INVENTORY'),
    'MISSING_REPORT_CREATE': (FactInput, PermissionCode.MORTALITY_CAPTURE, 'INVENTORY'),
    'FINANCIAL_ENTRY_CREATE': (FinancialEntryInput, PermissionCode.FINANCE_CAPTURE, 'FINANCE'),
}
RANCH_KINDS = {'ANIMAL_CREATE', 'WEANING_CREATE', 'TREATMENT_BATCH_CREATE', 'FINANCIAL_ENTRY_CREATE'}
KIND_PERMISSION = {kind: definition[1] for kind, definition in KIND_INPUT.items()}
SECTIONS = ('IDENTIFICATION', 'INVENTORY', 'BIRTHS', 'FILIATION', 'PROCEDURES',
            'HEALTH', 'REPRODUCTION', 'FINANCE', 'NUTRITION')
MAX_AUTHORIZED_RANCHES = 50
MAX_MONOTONIC_ELAPSED_MS = 7 * 24 * 60 * 60 * 1000


class AuthorizationInput(StrictSerializer):
    device_id = UUID4Field()
    ranch_ids = serializers.ListField(child=UUID4Field(), allow_empty=False, max_length=MAX_AUTHORIZED_RANCHES)
    sections = serializers.ListField(child=serializers.ChoiceField(choices=SECTIONS), allow_empty=False, max_length=len(SECTIONS))


class ZonedDateTimeField(serializers.DateTimeField):
    def to_internal_value(self, value):
        try:
            if not isinstance(value, str) or timezone.is_naive(datetime.fromisoformat(value.replace('Z', '+00:00'))):
                self.fail('invalid', format='ISO-8601 con zona horaria')
        except ValueError:
            self.fail('invalid', format='ISO-8601 con zona horaria')
        return super().to_internal_value(value)


class CaptureContextInput(StrictSerializer):
    declared_at = ZonedDateTimeField(required=False, allow_null=True)
    server_reference_at = ZonedDateTimeField(required=False, allow_null=True)
    monotonic_elapsed_ms = PositiveInteger(required=False, allow_null=True, min_value=0, max_value=MAX_MONOTONIC_ELAPSED_MS)
    boot_context_id = UUID4Field(required=False, allow_null=True)
    time_confidence = serializers.ChoiceField(choices=('CONTRASTABLE', 'UNCERTAIN'), required=False, allow_null=True)


class OperationsInput(StrictSerializer):
    operation_id = UUID4Field()
    supersedes_operation_id = UUID4Field(required=False, allow_null=True)
    depends_on_operation_ids = serializers.ListField(child=UUID4Field(), required=False, max_length=100)
    authorization_id = UUID4Field()
    device_id = UUID4Field()
    ranch_id = UUID4Field()
    kind = serializers.ChoiceField(choices=tuple(KIND_INPUT))
    resource_id = UUID4Field(allow_null=True)
    base_version = BaseVersionField(allow_null=True)
    fecha_efectiva = StrictDate()
    capture_context = CaptureContextInput()
    payload = serializers.DictField()
    declared_evidence = DeclaredEvidenceInput(many=True, required=False, max_length=MAX_DECLARED_EVIDENCE)

    def validate(self, values):
        dependencies = values.get('depends_on_operation_ids', [])
        previous = values.get('supersedes_operation_id')
        if previous == values['operation_id']:
            raise serializers.ValidationError({'supersedes_operation_id': 'La corrección requiere otra identidad.'})
        if (len(set(dependencies)) != len(dependencies) or values['operation_id'] in dependencies
                or previous in dependencies):
            raise serializers.ValidationError({'depends_on_operation_ids': 'Las dependencias deben ser distintas de la captura y de su corrección.'})
        kind = values['kind']
        schema = KIND_INPUT[kind][0]
        payload = values['payload']
        evidence = values.get('declared_evidence', [])
        if evidence:
            if kind not in ('BIRTH_CREATE', 'ANIMAL_CREATE') or payload.get('evidence_ids'):
                raise serializers.ValidationError({'declared_evidence': 'Declara archivos pendientes solo en un alta sin evidencia adjunta.'})
            if len({item['file_id'] for item in evidence}) != len(evidence):
                raise serializers.ValidationError({'declared_evidence': 'No repitas identidades de archivo.'})
            values['declared_evidence'] = normalize_declared_evidence(evidence)
        if 'operation_id' in payload:
            raise serializers.ValidationError({'payload': 'No anides la identidad de la operación.'})
        if kind in ('ISOLATION_CREATE', 'REINTEGRATION_CREATE', 'DEATH_CREATE', 'MISSING_REPORT_CREATE'):
            if 'alertas_reconocidas' in payload or (kind != 'DEATH_CREATE' and 'causa' in payload):
                raise serializers.ValidationError({'payload': 'Campos no admitidos para este hecho.'})
        source = dict(payload)
        if 'operation_id' in schema().fields:
            source['operation_id'] = str(values['operation_id'])
        if 'base_version' in schema().fields:
            if 'base_version' in source and source['base_version'] != values['base_version']:
                raise serializers.ValidationError({'base_version': 'La versión del sobre y del payload debe coincidir.'})
            source['base_version'] = values['base_version']
        parsed = schema(data=source)
        if not parsed.is_valid():
            raise serializers.ValidationError({'payload': parsed.errors})
        effective = parsed.validated_data.get('fecha_efectiva', parsed.validated_data.get('fecha_ingreso', parsed.validated_data.get('fecha_hecho')))
        if effective != values['fecha_efectiva']:
            raise serializers.ValidationError({'fecha_efectiva': 'La fecha del sobre y del payload debe coincidir.'})
        if kind != 'CORRAL_ASSIGNMENT' and values['base_version'] is not None:
            raise serializers.ValidationError({'base_version': 'Los tipos registrados crean hechos nuevos y requieren null.'})
        if kind in RANCH_KINDS:
            if values['resource_id'] is not None and (kind == 'ANIMAL_CREATE' or values['resource_id'] != values['ranch_id']):
                raise serializers.ValidationError({'resource_id': 'El contexto de esta alta es el rancho o null.'})
        elif kind == 'BIRTH_CREATE':
            mother = parsed.validated_data['madre_id']
            if values['resource_id'] is not None and values['resource_id'] != mother:
                raise serializers.ValidationError({'resource_id': 'Debe coincidir con la madre del parto.'})
            values['resource_id'] = mother
        elif values['resource_id'] is None:
            raise serializers.ValidationError({'resource_id': 'Identifica el animal del evento.'})
        if kind in ('ISOLATION_CREATE', 'REINTEGRATION_CREATE') and not parsed.validated_data.get('motivo'):
            raise serializers.ValidationError({'payload': {'motivo': 'Indica el motivo.'}})
        if kind == 'MISSING_REPORT_CREATE' and not parsed.validated_data.get('motivo'):
            raise serializers.ValidationError({'payload': {'motivo': 'Indica el motivo.'}})
        return values
