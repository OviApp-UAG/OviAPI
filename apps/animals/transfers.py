"""Transferencias bilaterales. Orden de bloqueo: ranchos, propuesta, animales."""
from datetime import datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.core.exceptions import ValidationError as ModelValidationError
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PermissionCode
from apps.accounts.sensitive_action_policy import (
    PolicyDecision, Scope, ScopeKind, SensitiveAction, SensitiveOperation,
    evaluate_sensitive_operation,
)
from apps.core.domain import json_data, ranch_today, require_access, write_operation
from apps.core.exceptions import StateConflict
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import _advisory_lock, lock_ranch
from apps.health.models import HealthApplication
from apps.health.services import alerts
from apps.reproduction.models import CriaParto
from .identities import canonical_id
from .models import Animal, EstanciaAnimal, FolioEstancia, normalize_folio
from .movement_models import TransferProposal, TransferProposalMember


def state(proposal, now):
    if proposal.status == 'PENDING_ACCEPTANCE' and (proposal.expires_at is None or proposal.expires_at <= now):
        return 'EXPIRED'
    return proposal.status


def reserved_animals(ids, now):
    """API-046 debe consultar bajo el mismo bloqueo de Animal, antes de salir."""
    return set(TransferProposalMember.objects.filter(
        animal_id__in=ids, proposal__status='PENDING_ACCEPTANCE',
        proposal__expires_at__gt=now,
    ).values_list('animal_id', flat=True))


def members_by_version(rows):
    result = {row['animal_id']: row['version'] for row in rows}
    if len(result) != len(rows):
        raise ValidationError({'versiones_origen': 'No repitas animales.'})
    return result


def lock_origin_stays(ranch_id, versions):
    animals = list(Animal.objects.select_for_update().filter(pk__in=versions).order_by('pk'))
    stays = {stay.animal_id: stay for stay in EstanciaAnimal.objects.select_for_update().filter(
        animal_id__in=versions, ranch_id=ranch_id, status='OPEN')}
    if len(stays) != len(versions):
        raise StateConflict()
    stillborn = set(CriaParto.objects.filter(animal_id__in=versions, birth_condition='STILLBORN')
                    .exclude(birth__status='ANNULLED').values_list('animal_id', flat=True))
    for animal in animals:
        stay = stays[animal.pk]
        if (animal.version != versions[animal.pk] or canonical_id(animal.pk) != animal.pk
                or animal.pk in stillborn or animal.registry_status in ('ANNULLED', 'UNDER_REVIEW')
                or stay.facts.filter(kind__in=('DEATH', 'EXIT'), annulled=False).exists()
                or stay.facts.filter(kind__in=('MISSING', 'RECOVERED', 'MISSING_CLOSED'), annulled=False)
                .order_by('-effective_date', '-created_at', '-pk').values_list('kind', flat=True).first()
                in ('MISSING', 'MISSING_CLOSED')):
            raise StateConflict()
    return stays


def transfer_data(proposal):
    members = list(proposal.members.select_related('destination_folio').order_by('animal_id'))
    status = state(proposal, timezone.now())
    return {
        'id': proposal.pk, 'version': proposal.version, 'tipo': 'TRANSFER',
        'created_at': proposal.created_at, 'updated_at': proposal.updated_at,
        'origen_ranch_id': proposal.origin_id, 'destino_ranch_id': proposal.destination_id,
        'status': status, 'expires_at': proposal.expires_at if status == 'PENDING_ACCEPTANCE' else None,
        'fecha_entrega': proposal.delivery_date,
        'animal_ids': [member.animal_id for member in members],
        'accepted_animal_ids': [member.animal_id for member in members if member.destination_folio_id],
        'folios_destino': [{'animal_id': member.animal_id, 'folio': member.destination_folio.folio}
                           for member in members if member.destination_folio_id],
    }


@transaction.atomic
def prepare(actor, ranch_id, values, request_id):
    require_access(actor, ranch_id, PermissionCode.MOVEMENT_DRAFT)
    destination_id = values['destino_ranch_id']
    versions = members_by_version(values['versiones_origen'])
    if destination_id == ranch_id or len(values['animal_ids']) != len(versions) or set(values['animal_ids']) != versions.keys():
        raise ValidationError('Selecciona un destino distinto y una versión por animal.')

    if not Ranch.objects.filter(pk=destination_id).exists():
        raise ValidationError({'destino_ranch_id': 'Destino no disponible.'})
    _advisory_lock('business-operation', f'{actor.pk}:{values["operation_id"]}')
    for key in sorted((ranch_id, destination_id)):
        lock_ranch(key)

    def create(ranch):
        stays = lock_origin_stays(ranch.pk, versions)
        proposal = TransferProposal.objects.create(
            origin=ranch, destination_id=destination_id, delivery_date=values['fecha_entrega'],
            created_by=actor, created_by_type='USER')
        TransferProposalMember.objects.bulk_create([
            TransferProposalMember(proposal=proposal, animal_id=key, origin_stay=stay,
                                   origin_resource_version=versions[key], created_by=actor, created_by_type='USER')
            for key, stay in stays.items()
        ])
        return proposal, transfer_data(proposal)

    return write_operation(actor, ranch_id, PermissionCode.MOVEMENT_DRAFT, values,
                           'TRANSFER_PREPARE', None, request_id, create)


def require_owner(actor, ranch_id, permission, now):
    require_access(actor, ranch_id, permission)
    if not Vinculo.objects.filter(user=actor, ranch_id=ranch_id, profile='OWNER', status='ACTIVE',
                                  valid_from__lte=now).filter(
        Q(valid_until__isnull=True) | Q(valid_until__gt=now)
    ).exists():
        raise PermissionDenied()


def require_totp(actor, proposal, ranch_id, context):
    operation = SensitiveOperation(SensitiveAction.AUTHORIZE_TRANSFER, Scope(ScopeKind.RANCH, ranch_id), proposal.pk)
    session = context.acting_session() if context is not None else None
    if (session is None or session.identity.account_id != actor.public_id
            or evaluate_sensitive_operation(operation, context=context) is not PolicyDecision.INTERNAL_CHECK_PASSED):
        raise PermissionDenied('Se requiere TOTP vigente verificado.')


def settle_members(proposal, members, stays, actor, values, now):
    from apps.commercial.availability import on_animal_unavailable

    rows = values['folios_destino']
    try:
        folios = {row['animal_id']: normalize_folio(row['folio']) for row in rows}
    except ModelValidationError as exc:
        raise ValidationError({'folios_destino': exc.messages}) from exc
    if len(folios) != len(rows) or not folios or not folios.keys() <= stays.keys():
        raise ValidationError({'folios_destino': 'Indica un folio por cada animal aceptado.'})
    if folios.keys() != stays.keys() and not values.get('aceptar_lote_reducido'):
        raise ValidationError({'folios_destino': 'Confirma expresamente la reducción del lote.'})
    if len(set(folios.values())) != len(folios) or FolioEstancia.objects.filter(
        ranch=proposal.destination, folio_normalizado__in=folios.values(),
    ).exists():
        raise StateConflict()
    delivery = values['fecha_entrega']
    origin, destination = proposal.origin, proposal.destination
    if delivery > min(ranch_today(origin), ranch_today(destination)):
        raise ValidationError({'fecha_entrega': 'La entrega no puede ser futura.'})
    origin_end = now if delivery == ranch_today(origin) else datetime.combine(delivery, time.min, ZoneInfo(origin.timezone))
    valid_from = datetime.combine(delivery, time.min, ZoneInfo(destination.timezone))
    for member in members:
        if member.animal_id not in folios:
            continue
        stay = stays[member.animal_id]
        if (delivery < stay.entry_date
                or stay.facts.filter(effective_date__gt=delivery, annulled=False).exists()
                or stay.mediciones.filter(effective_date__gt=delivery).exists()
                or HealthApplication.objects.filter(stay=stay, effective_date__gt=delivery, annulled=False).exists()
                or stay.animal.partos.filter(ranch=origin, effective_date__gt=delivery).exclude(status='ANNULLED').exists()):
            raise StateConflict()
        animal = stay.animal
        member.origin_identity = json_data({
            'version': animal.version, 'created_at': animal.created_at,
            'sexo': 'UNDETERMINED' if animal.sex == 'UNKNOWN' else animal.sex,
            'raza_codigo': animal.breed_code, 'color_codigo': animal.color_code,
            'estado_registro': animal.registry_status, 'fecha_nacimiento': animal.birth_date,
        })
        stay.status = 'CLOSED'
        stay.exit_date = delivery
        stay.version += 1
        stay.updated_by = actor
        stay.save()
        retired = stay.folios.filter(status='EFFECTIVE', valid_from__lte=origin_end).update(
            status='RETIRED', valid_until=origin_end, updated_by=actor, updated_at=now)
        if retired != 1:
            raise StateConflict()
        on_animal_unavailable(stay, 'EXIT', actor)
        new_stay = EstanciaAnimal.objects.create(
            animal_id=member.animal_id, ranch=destination, entry_date=delivery, entry_reason='TRANSFERENCIA',
            custodian=actor, created_by=actor, created_by_type='USER')
        member.destination_folio = FolioEstancia.objects.create(
            estancia=new_stay, ranch=destination, folio=folios[member.animal_id],
            valid_from=valid_from, created_by=actor, created_by_type='USER')
        member.updated_by = actor
        member.save(update_fields=('destination_folio', 'origin_identity', 'updated_by', 'updated_at'))
        animal.version += 1
        animal.updated_by = actor
        animal.save(update_fields=('version', 'updated_by', 'updated_at'))
    proposal.delivery_date = delivery


COMMANDS = {
    'confirm': (PermissionCode.MOVEMENT_CONFIRM, 'origin', {'DRAFT'}, 'PENDING_ACCEPTANCE'),
    'cancel': (PermissionCode.MOVEMENT_CONFIRM, 'origin', {'DRAFT', 'PENDING_ACCEPTANCE'}, 'CANCELLED'),
    'accept': (PermissionCode.MOVEMENT_ACCEPT, 'destination', {'PENDING_ACCEPTANCE'}, 'ACCEPTED'),
    'reject': (PermissionCode.MOVEMENT_ACCEPT, 'destination', {'PENDING_ACCEPTANCE'}, 'REJECTED'),
}


@transaction.atomic
def act(actor, ranch_id, proposal_id, action, values, request_id, *, context=None):
    permission, side, allowed, status = COMMANDS[action]
    require_owner(actor, ranch_id, permission, timezone.now())
    involved = TransferProposal.objects.filter(pk=proposal_id, **{side + '_id': ranch_id})
    if side == 'destination':
        involved = involved.filter(proposed_at__isnull=False)
    pair = involved.values_list('origin_id', 'destination_id').first()
    if pair is None:
        raise NotFound()

    def change(ranch):
        proposal = involved.select_for_update().get()
        now = timezone.now()
        require_owner(actor, ranch.pk, permission, now)
        if state(proposal, now) not in allowed or proposal.version != values['base_version']:
            raise StateConflict()
        before = json_data(transfer_data(proposal))
        if action in ('confirm', 'accept'):
            require_totp(actor, proposal, ranch_id, context)
            members = list(proposal.members.order_by('animal_id'))
            versions = members_by_version(values['versiones_origen'])
            if versions != {member.animal_id: member.origin_resource_version for member in members}:
                raise StateConflict()
            stays = lock_origin_stays(proposal.origin_id, versions)
            if any(stays[member.animal_id].pk != member.origin_stay_id for member in members):
                raise StateConflict()
            delivery = values.get('fecha_entrega', proposal.delivery_date)
            if delivery is None or delivery != proposal.delivery_date:
                raise StateConflict()
            selected = stays.keys() if action == 'confirm' else {row['animal_id'] for row in values['folios_destino']}
            expected = {(alert['alerta_id'], alert['version'])
                        for key in selected & stays.keys()
                        for alert in alerts(stays[key], delivery, 'TRANSFERENCIA')}
            acknowledged = [(str(row['alerta_id']), row['version']) for row in values['alertas_reconocidas']]
            if len(acknowledged) != len(expected) or set(acknowledged) != expected:
                raise ValidationError({'alertas_reconocidas': 'Reconoce los avisos vigentes.',
                                       'avisos': [{'alerta_id': key, 'version': version} for key, version in sorted(expected)]})
            if action == 'confirm':
                if reserved_animals(versions, now):
                    raise StateConflict()
                proposal.proposed_at = now
                proposal.expires_at = now + timedelta(days=7)
            else:
                settle_members(proposal, members, stays, actor, values, now)
        if action != 'confirm':
            proposal.concluded_at = now
        proposal.status = status
        proposal.version += 1
        proposal.updated_by = actor
        proposal.save()
        result = transfer_data(proposal)
        audit_action = {'confirm': 'UPDATE', 'accept': 'TRANSFER', 'cancel': 'CANCEL', 'reject': 'CANCEL'}[action]
        return proposal, result, {'action': audit_action, 'before': before, 'after': json_data({
            **result, 'alertas_reconocidas': values.get('alertas_reconocidas', [])})}

    _advisory_lock('business-operation', f'{actor.pk}:{values["operation_id"]}')
    for key in sorted(set(pair)):
        lock_ranch(key)
    require_owner(actor, ranch_id, permission, timezone.now())
    try:
        return write_operation(actor, ranch_id, permission, values, 'TRANSFER_' + action.upper(),
                               proposal_id, request_id, change)
    except IntegrityError as exc:
        if getattr(getattr(exc.__cause__, 'diag', None), 'constraint_name', None) != 'uniq_folio_normalizado_ranch':
            raise
        raise StateConflict() from exc
