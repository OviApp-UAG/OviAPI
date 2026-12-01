from rest_framework import serializers
from apps.accounts.serializers import PhoneField, StrictCharField
from apps.ranches.serializers import OnlineOperation, ReasonOperation, OperationId


class MemberInvitationInput(OnlineOperation):
    telefono = PhoneField()
    profile = StrictCharField(max_length=40)
    ranch_ids = serializers.ListField(child=OperationId(), max_length=1000, required=False, default=list)

    def validate_profile(self, value):
        aliases = {'EVALUATOR': 'EVALUATOR_TECH', 'ASSOCIATION_VETERINARIAN': 'ASSOCIATION_VET'}
        value = aliases.get(value, value)
        if value not in ('ASSOCIATION_ADMIN', 'EVALUATOR_TECH', 'ASSOCIATION_VET'):
            raise serializers.ValidationError('Perfil institucional inválido.')
        return value


class AssignmentsInput(ReasonOperation):
    ranch_ids = serializers.ListField(child=OperationId(), max_length=1000)

    def validate_ranch_ids(self, value):
        if len(set(value)) != len(value):
            raise serializers.ValidationError('No repitas ranchos.')
        return value
