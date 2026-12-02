"""Correcciones tipadas y versionadas de un parto conforme al corte de afiliación."""
from zoneinfo import ZoneInfo

from django.db import transaction
from rest_framework import serializers
from rest_framework.exceptions import NotFound, ValidationError

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import NameField, StrictSerializer
from apps.associations.services import regla_edicion_parto
from apps.core.domain import Command, DomainAPIView, UUID4Field, require_access
from apps.core.exceptions import StateConflict
from apps.core.responses import request_id_for
from apps.core.versioning import BaseVersionField
from apps.ranches.services import assert_version, audit_snapshot, base_data, confirm_operation, lock_ranch, operation_replay
from apps.storage.models import EvidenceLink
from .birth_changes import BirthChange, apply_changes, validate_fields
from .models import Parto


class BirthCorrectionInput(Command):
    base_version = BaseVersionField()
    changes = serializers.ListField(child=BirthChange(), min_length=1, max_length=6)
    motivo = NameField(min_length=10, max_length=1000)
    evidence_ids = serializers.ListField(child=UUID4Field(), required=False, max_length=20)
    sin_evidencia_motivo = NameField(min_length=10, max_length=1000, required=False)

    def validate(self, values):
        validate_fields(values['changes'])
        evidence_ids = values.get('evidence_ids', [])
        if len(set(evidence_ids)) != len(evidence_ids):
            raise ValidationError({'evidence_ids': 'No repitas evidencias.'})
        if not evidence_ids and not values.get('sin_evidencia_motivo'):
            raise ValidationError({'sin_evidencia_motivo': 'Indica por qué no se cuenta con evidencia.'})
        return values


def _birth_summary(birth, hora):
    children = getattr(birth, 'effective_children', None)
    if children is None:
        children = birth.crias.exclude(animal__registry_status='ANNULLED').order_by('pk')
    return {
        **base_data(birth), 'tipo': 'BIRTH', 'status': birth.status,
        'fecha_efectiva': birth.effective_date.isoformat(), 'hora_efectiva': hora,
        'responsable_id': str(birth.responsible.public_id),
        'actor_id': str(birth.created_by.public_id) if birth.created_by_id else None,
        'madre_id': str(birth.mother_id), 'gestacion_id': str(birth.pregnancy_id) if birth.pregnancy_id else None,
        'nacidos_vivos': sum(child.birth_condition == 'LIVE' for child in children),
        'mortinatos': sum(child.birth_condition == 'STILLBORN' for child in children),
        'client_refs': [{'client_ref': str(child.client_ref), 'animal_id': str(child.animal_id)} for child in children],
    }


@transaction.atomic
def correct_birth_time(actor, ranch_id, birth_id, values, request_id):
    kind = 'BIRTH_CORRECTION'
    require_access(actor, ranch_id, PermissionCode.ANIMAL_EDIT_DIRECT, section='BIRTHS')
    fingerprint, replay = operation_replay(actor, kind, values, str(birth_id), ranch_id=ranch_id)
    ranch = lock_ranch(ranch_id)
    require_access(actor, ranch_id, PermissionCode.ANIMAL_EDIT_DIRECT, section='BIRTHS')
    require_access(actor, ranch_id, PermissionCode.BIRTH_READ, section='BIRTHS')
    birth = Parto.objects.select_for_update(of=('self',)).filter(pk=birth_id, ranch=ranch).select_related(
        'responsible', 'created_by',
    ).first()
    if birth is None:
        raise NotFound()
    if replay is not None:
        return replay
    if birth.status != 'CONFIRMED' or regla_edicion_parto(birth).requiere_correccion_institucional:
        raise StateConflict()
    assert_version(birth, values)

    validate_evidence(actor, birth, values.get('evidence_ids', []))
    trail = apply_changes(actor, ranch, birth, values['changes'])
    result = birth_summary(birth, values['changes'])
    operation = confirm_operation(actor, ranch, kind, values, fingerprint, birth, result)
    audit_changes(actor, ranch, operation, request_id, trail, values)
    return result


def validate_evidence(actor, birth, ids):
    active = EvidenceLink.objects.filter(birth=birth, ranch_id=birth.ranch_id, purpose='BIRTH',
        unlinked_at__isnull=True, file_id__in=ids, file__ranch_id=birth.ranch_id, file__status='AVAILABLE',
        file__purpose='BIRTH').values_list('file_id', flat=True)
    supporting = EvidenceLink.objects.filter(birth=birth, ranch_id=birth.ranch_id, purpose='CORRECTION',
        unlinked_at__isnull=True, file_id__in=ids, file__ranch_id=birth.ranch_id, file__status='AVAILABLE',
        file__uploader=actor, file__purpose='CORRECTION').values_list('file_id', flat=True)
    if set(active) | set(supporting) != set(ids):
        raise ValidationError({'evidence_ids': 'La evidencia indicada no corresponde a este parto o solicitante.'})


def birth_summary(birth, changes):
    hour = next((item['value'] for item in changes if item['field'] == 'hora_efectiva'),
                birth.effective_time.astimezone(ZoneInfo(birth.ranch.timezone)).isoformat().split('T', 1)[1]
                if birth.effective_time else None)
    return _birth_summary(birth, hour)


def audit_changes(actor, ranch, operation, request_id, trail, values):
    for record, before, after in trail:
        audit_snapshot(record, 'CORRECT' if before is not None else 'CREATE', actor, ranch, operation, request_id,
            {**after, 'correction_evidence_ids': values.get('evidence_ids', []),
             'sin_evidencia_motivo': values.get('sin_evidencia_motivo')},
            before=before, motivo=values['motivo'])


class BirthCorrectionView(DomainAPIView):
    def post(self, request, ranch_id, birth_id):
        from .correction_views import durable_response
        values = self.input(BirthCorrectionInput)
        result = correct_birth_time(request.user, ranch_id, birth_id, values, request_id_for(request))
        return durable_response(request.user, values, result)
