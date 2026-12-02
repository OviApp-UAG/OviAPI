"""Rectificación bilateral de folios de entrega ya aceptados."""
from django.core.exceptions import ValidationError as ModelValidationError
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PermissionCode
from apps.core.domain import json_data, metadata, write_operation
from apps.core.exceptions import StateConflict
from apps.ranches.services import _advisory_lock, lock_ranch
from .models import FolioEstancia, normalize_folio
from .movement_models import TransferCorrection, TransferProposal
from .transfers import require_owner


def correction_data(row):
    return {
        'id': row.pk, 'version': row.version, 'movement_id': row.proposal_id,
        'movement_version': row.movement_version, 'created_at': row.created_at,
        'status': row.status, 'requested_by_ranch_id': row.requested_by_ranch_id,
        'proposed_changes': {'folios_destino': row.proposed_folios},
        'motivo': row.reason, 'decision_reason': row.decision_reason,
    }


def _authorize(actor, ranch_id, proposal):
    permission = (PermissionCode.MOVEMENT_CONFIRM if proposal.origin_id == ranch_id
                  else PermissionCode.MOVEMENT_ACCEPT)
    require_owner(actor, ranch_id, permission, timezone.now())
    return permission


def _known_proposal(actor, ranch_id, movement_id):
    proposal = TransferProposal.objects.filter(
        Q(origin_id=ranch_id) | Q(destination_id=ranch_id),
        pk=movement_id, status='ACCEPTED',
    ).first()
    if proposal is None:
        raise NotFound()
    _authorize(actor, ranch_id, proposal)
    return proposal


def _lock_pair(actor, proposal, operation_id):
    _advisory_lock('business-operation', f'{actor.pk}:{operation_id}')
    for key in sorted((proposal.origin_id, proposal.destination_id)):
        lock_ranch(key)


def _new_folios(proposal, rows):
    members = {str(member.animal_id): member for member in proposal.members.filter(
        destination_folio__isnull=False).select_related('destination_folio__estancia')}
    result = {}
    for row in rows:
        key = str(row['animal_id'])
        if key in result or key not in members:
            raise ValidationError({'folios_destino': 'Indica animales aceptados sin repetirlos.'})
        try:
            folio = normalize_folio(row['folio'])
        except ModelValidationError as exc:
            raise ValidationError({'folios_destino': exc.messages}) from exc
        member = members[key]
        previous = member.destination_folio
        if previous.estancia.status != 'OPEN' or previous.status != 'EFFECTIVE':
            raise StateConflict()
        result[key] = (member, folio)
    names = [folio for _, folio in result.values()]
    if len(names) != len(set(names)) or FolioEstancia.objects.filter(
        ranch_id=proposal.destination_id, folio_normalizado__in=names,
    ).exists():
        raise StateConflict()
    return result


@transaction.atomic
def request_correction(actor, ranch_id, values, request_id):
    proposal = _known_proposal(actor, ranch_id, values['movement_id'])
    _lock_pair(actor, proposal, values['operation_id'])
    permission = _authorize(actor, ranch_id, proposal)

    def create(ranch):
        movement = TransferProposal.objects.select_for_update().get(pk=proposal.pk)
        if (movement.version != values['movement_version']
                or movement.corrections.filter(status='PENDING').exists()):
            raise StateConflict()
        folios = _new_folios(movement, values['proposed_changes']['folios_destino'])
        row = TransferCorrection.objects.create(
            **metadata(actor), proposal=movement, requested_by_ranch=ranch,
            movement_version=movement.version, reason=values['motivo'],
            proposed_folios=[{'animal_id': key, 'folio': folio} for key, (_, folio) in folios.items()],
        )
        return row, correction_data(row)

    return write_operation(actor, ranch_id, permission, values, 'TRANSFER_CORRECTION_REQUEST',
                           proposal.pk, request_id, create)


@transaction.atomic
def resolve_correction(actor, ranch_id, correction_id, values, request_id):
    row = TransferCorrection.objects.filter(
        Q(proposal__origin_id=ranch_id) | Q(proposal__destination_id=ranch_id), pk=correction_id,
    ).first()
    if row is None:
        raise NotFound()
    proposal = _known_proposal(actor, ranch_id, row.proposal_id)
    if row.requested_by_ranch_id == ranch_id:
        raise PermissionDenied()
    _lock_pair(actor, proposal, values['operation_id'])
    permission = _authorize(actor, ranch_id, proposal)

    def resolve(ranch):
        movement = TransferProposal.objects.select_for_update().get(pk=proposal.pk)
        correction = TransferCorrection.objects.select_for_update().get(pk=row.pk)
        if (correction.status != 'PENDING' or correction.version != values['base_version']
                or movement.version != values['movement_version'] or movement.version != correction.movement_version):
            raise StateConflict()
        before = json_data(correction_data(correction))
        if values['decision'] == 'APPROVE':
            folios = _new_folios(movement, correction.proposed_folios)
            now = timezone.now()
            for member, folio in folios.values():
                previous = member.destination_folio
                previous.status = 'RETIRED'
                previous.valid_until = now
                previous.version += 1
                previous.updated_by = actor
                previous.save(update_fields=('status', 'valid_until', 'version', 'updated_by', 'updated_at'))
                member.destination_folio = FolioEstancia.objects.create(
                    **metadata(actor), estancia=previous.estancia, ranch_id=movement.destination_id,
                    folio=folio, valid_from=now, motivo=values['motivo'])
                member.version += 1
                member.updated_by = actor
                member.save(update_fields=('destination_folio', 'version', 'updated_by', 'updated_at'))
            movement.version += 1
            movement.updated_by = actor
            movement.save(update_fields=('version', 'updated_by', 'updated_at'))
        correction.status = 'APPROVED' if values['decision'] == 'APPROVE' else 'REJECTED'
        correction.decision_reason = values['motivo']
        correction.version += 1
        correction.updated_by = actor
        correction.save(update_fields=('status', 'decision_reason', 'version', 'updated_by', 'updated_at'))
        return correction, correction_data(correction), {'action': 'RESOLVE', 'before': before}

    return write_operation(actor, ranch_id, permission, values, 'TRANSFER_CORRECTION_RESOLVE',
                           correction_id, request_id, resolve)
