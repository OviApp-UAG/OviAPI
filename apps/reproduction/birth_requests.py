"""Solicitud, revisión y resolución institucional de una corrección de parto (DOC-002 §1.6.14.C)."""
from datetime import timedelta

from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import NameField
from apps.associations.policy import vinculos_vigentes
from apps.associations.serializers import usuario_minimo
from apps.associations.services import fecha_limite_baja, regla_edicion_parto
from apps.core.domain import Command, UUID4Field, json_data, metadata, require_access
from apps.core.exceptions import StateConflict, VersionConflict
from apps.core.versioning import BaseVersionField
from apps.ranches.services import audit_snapshot, base_data, confirm_operation, lock_ranch, operation_replay
from .birth_changes import BirthChange, apply_changes, date_review_versions, validate_fields
from .birth_corrections import audit_changes, birth_summary, validate_evidence
from .correction_models import BirthCorrectionRequest
from .duplicates import authorize
from .models import Parto


class RequestInput(Command):
    kind = serializers.ChoiceField(choices=['BIRTH_CORRECTION'])
    resource_id = UUID4Field()
    resource_version = BaseVersionField()
    proposed_changes = BirthChange(many=True, min_length=1, max_length=6, allow_empty=False)
    motivo = NameField(min_length=10, max_length=1000)
    evidence_ids = serializers.ListField(child=UUID4Field(), max_length=20, required=False)
    sin_evidencia_motivo = NameField(min_length=10, max_length=1000, required=False)
    previous_request_id = UUID4Field(required=False)

    def validate(self, values):
        validate_fields(values['proposed_changes'])
        ids = values.get('evidence_ids', [])
        if len(ids) != len(set(ids)):
            raise ValidationError({'evidence_ids': 'No repitas evidencias.'})
        if not ids and not values.get('sin_evidencia_motivo'):
            raise ValidationError({'sin_evidencia_motivo': 'Explica por qué no existe evidencia.'})
        return values


def require_requester(actor, ranch_id):
    require_access(actor, ranch_id, PermissionCode.CORRECTION_REQUEST, section='BIRTHS')
    if not vinculos_vigentes(actor).filter(ranch_id=ranch_id, scope_type='RANCH', profile__in=('OWNER', 'WORKER')).exists():
        raise PermissionDenied()


def data(row, *, now=None):
    now = now or timezone.now()
    reminder = fecha_limite_baja(row.created_at, dias=2) - timedelta(days=1)
    escalation = fecha_limite_baja(row.created_at, dias=5) - timedelta(days=1)
    attention = fecha_limite_baja(row.created_at, dias=3)
    return json_data({**base_data(row), 'kind': 'BIRTH_CORRECTION', 'ranch_id': row.birth.ranch_id,
        'association_id': row.affiliation.association_id, 'resource_id': row.birth_id,
        'resource_version': row.resource_version, 'current_resource_version': row.birth.version,
        'proposed_changes': row.proposed_changes, 'motivo': row.reason,
        'evidence_ids': row.evidence_ids, 'sin_evidencia_motivo': row.no_evidence_reason or None,
        'previous_request_id': row.previous_request_id, 'status': row.status,
        'requested_by': usuario_minimo(row.created_by), 'requested_at': row.created_at,
        'resolved_by': usuario_minimo(row.resolved_by), 'resolved_at': row.resolved_at,
        'resolution_reason': row.decision_reason or None,
        'attention_due_at': attention, 'attention_overdue': row.status == 'PENDING' and now >= attention,
        'reminder_due': row.status == 'PENDING' and now >= reminder,
        'escalation_due': row.status == 'PENDING' and now >= escalation})


def visible(actor, ranch_id):
    rows = BirthCorrectionRequest.objects.select_related('birth', 'affiliation', 'created_by', 'resolved_by').filter(
        birth__ranch_id=ranch_id)
    try:
        affiliation = authorize(actor, ranch_id)
    except APIException as exc:
        if exc.status_code not in (403, 404):
            raise
        affiliation = None
    if affiliation is not None:
        return rows.filter(affiliation=affiliation)
    require_requester(actor, ranch_id)
    return rows.filter(created_by=actor)


def _lock_birth(ranch, pk):
    birth = Parto.objects.select_for_update(of=('self',)).filter(ranch=ranch, pk=pk).select_related(
        'ranch', 'mother', 'responsible', 'created_by').first()
    if birth is None:
        raise NotFound()
    return birth


@transaction.atomic
def create(actor, ranch_id, values, request_id):
    kind = 'BIRTH_CORRECTION_REQUEST'
    fingerprint, replay = operation_replay(actor, kind, values, str(ranch_id), ranch_id=ranch_id)
    ranch = lock_ranch(ranch_id)
    require_requester(actor, ranch_id)
    birth = _lock_birth(ranch, values['resource_id'])
    if replay is not None:
        return replay
    rule = regla_edicion_parto(birth)
    if birth.status != 'CONFIRMED' or not rule.requiere_correccion_institucional:
        raise StateConflict()
    if birth.version != values['resource_version']:
        raise VersionConflict()
    evidence = values.get('evidence_ids', [])
    validate_evidence(actor, birth, evidence)
    previous = None
    if 'previous_request_id' in values:
        previous = BirthCorrectionRequest.objects.filter(pk=values['previous_request_id'], birth=birth,
            affiliation_id=rule.afiliacion_id, created_by=actor).first()
        if previous is None:
            raise NotFound()
        if previous.status == 'PENDING' or not {str(pk) for pk in evidence}.difference(previous.evidence_ids):
            raise ValidationError({'previous_request_id': 'La nueva petición requiere una resolución previa y evidencia nueva.'})
    for change in values['proposed_changes']:
        if change['field'] == 'evidence_replace':
            from apps.storage.services import validate_birth_evidence_replacement
            validate_birth_evidence_replacement(ranch, birth, **change['value'])
        if change['field'] in ('crias', 'anular_crias'):
            requested = {item['animal_id']: item['base_version'] for item in change['value']}
            actual = dict(birth.crias.filter(animal_id__in=requested).values_list('animal_id', 'animal__version'))
            if set(actual) != set(requested):
                raise ValidationError({'proposed_changes': 'Selecciona exclusivamente crías de este parto.'})
            if actual != requested:
                raise VersionConflict()
    date_versions = date_review_versions(birth, values['proposed_changes'])
    row = BirthCorrectionRequest.objects.create(**metadata(actor), birth=birth, affiliation_id=rule.afiliacion_id,
        resource_version=birth.version, reviewed_date_versions=date_versions, proposed_changes=json_data(values['proposed_changes']),
        evidence_ids=json_data(evidence), previous_request=previous, reason=values['motivo'],
        no_evidence_reason=values.get('sin_evidencia_motivo', ''))
    result = data(row)
    op = confirm_operation(actor, ranch, kind, values, fingerprint, row, result)
    audit_snapshot(row, 'CREATE', actor, ranch, op, request_id, result, motivo=row.reason)
    return result


@transaction.atomic
def decide(actor, ranch_id, row_id, values, request_id, *, cancel=False, expected_association_id=None):
    kind = 'BIRTH_CORRECTION_CANCEL' if cancel else 'BIRTH_CORRECTION_RESOLVE'
    fingerprint, replay = operation_replay(actor, kind, values, str(row_id), ranch_id=ranch_id)
    ranch = lock_ranch(ranch_id)
    row = BirthCorrectionRequest.objects.select_for_update(of=('self',)).select_related(
        'created_by', 'affiliation').filter(pk=row_id, birth__ranch=ranch).first()
    if row is None:
        raise NotFound()
    if cancel:
        require_requester(actor, ranch_id)
        if row.created_by_id != actor.pk:
            raise NotFound()
    else:
        from apps.accounts.credentials import ProfessionalAccreditation
        from apps.ranches.models import Vinculo
        list(Vinculo.objects.select_for_update().filter(user=actor, association_id=row.affiliation.association_id)
             .order_by('pk').values_list('pk', flat=True))
        list(ProfessionalAccreditation.objects.select_for_update().filter(user=actor, ranch=ranch)
             .order_by('pk').values_list('pk', flat=True))
        affiliation = authorize(actor, ranch_id, capturer_id=row.created_by_id,
            expected_association_id=expected_association_id)
        if affiliation is None or affiliation.pk != row.affiliation_id:
            raise NotFound()
    birth = row.birth = _lock_birth(ranch, row.birth_id)
    if replay is not None:
        return replay
    if row.status != 'PENDING':
        raise StateConflict()
    if row.version != values['base_version']:
        raise VersionConflict()
    if not cancel and (values['resource_version'] != birth.version or
                       (values['decision'] == 'APPROVE' and row.resource_version != birth.version)):
        raise VersionConflict()
    before = data(row)
    row.status = 'CANCELLED' if cancel else ('APPROVED' if values['decision'] == 'APPROVE' else 'REJECTED')
    row.resolved_at, row.resolved_by, row.decision_reason = timezone.now(), actor, values['motivo']
    row.version += 1
    row.updated_by = actor
    row.save()
    result_resource = None
    trail = []
    if row.status == 'APPROVED':
        if birth.status != 'CONFIRMED' or regla_edicion_parto(birth).afiliacion_id != row.affiliation_id:
            raise StateConflict()
        evidence_ids = [UUID4Field().run_validation(pk) for pk in row.evidence_ids]
        validate_evidence(row.created_by, birth, evidence_ids)
        changes = BirthChange(many=True).run_validation(row.proposed_changes)
        trail = apply_changes(actor, ranch, birth, changes, reviewed=row)
        result_resource = birth_summary(birth, changes)
    snapshot = data(row)
    result = snapshot if cancel else {'request': snapshot, 'resource': result_resource}
    op = confirm_operation(actor, ranch, kind, values, fingerprint, row, result)
    if row.status == 'APPROVED':
        audit_changes(actor, ranch, op, request_id, trail, {**values, 'evidence_ids': row.evidence_ids,
            'sin_evidencia_motivo': row.no_evidence_reason})
        for change in changes:
            if change['field'] == 'evidence_replace':
                from apps.storage.services import replace_reviewed_birth_evidence
                replace_reviewed_birth_evidence(actor, ranch, birth, **change['value'], operation=op,
                    request_id=request_id, reason=values['motivo'])
    audit_snapshot(row, 'CANCEL' if cancel else 'RESOLVE', actor, ranch, op, request_id, snapshot,
        before=before, motivo=values['motivo'])
    return result
