"""Authorized consolidation preserves events and genealogical references (A-14)."""
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import NameField, StrictSerializer, UUID4Field
from apps.animals.models import Animal, EstanciaAnimal, IdentificadorAnimal
from apps.animals.domain_models import Parentage
from apps.core.domain import Command, PositiveInteger, actor_stay, evidence_for, json_data, metadata, require_access
from apps.core.exceptions import StateConflict, VersionConflict
from apps.ranches.services import base_data, operation_replay, confirm_operation, lock_ranch, audit_snapshot
from apps.accounts.services import _advisory_lock
from .correction_models import AnimalConsolidationRequest, AnimalIdentityAlias
from .duplicates import authorize


class ConsolidationChanges(StrictSerializer):
    canonical_animal_id = UUID4Field()
    duplicate_animal_id = UUID4Field()
    canonical_version = PositiveInteger(min_value=1)
    duplicate_version = PositiveInteger(min_value=1)


class ConsolidationInput(Command):
    kind = serializers.ChoiceField(choices=['ANIMAL_CONSOLIDATION'])
    resource_id = UUID4Field()
    resource_version = PositiveInteger(min_value=1)
    proposed_changes = ConsolidationChanges()
    motivo = NameField(min_length=10, max_length=1000)
    evidence_ids = serializers.ListField(child=UUID4Field(), max_length=20, required=False)
    sin_evidencia_motivo = NameField(min_length=10, max_length=1000, required=False)

    def validate(self, data):
        changes = data['proposed_changes']
        if changes['canonical_animal_id'] == changes['duplicate_animal_id']:
            raise ValidationError({'proposed_changes': 'Selecciona dos identidades diferentes.'})
        if data['resource_id'] != changes['duplicate_animal_id'] or data['resource_version'] != changes['duplicate_version']:
            raise ValidationError({'resource_id': 'La ficha revisada debe ser la identidad duplicada.'})
        if not data.get('evidence_ids') and not data.get('sin_evidencia_motivo'):
            raise ValidationError({'sin_evidencia_motivo': 'Adjunta evidencia o justifica su ausencia.'})
        return data


class ConsolidationResolveInput(Command):
    base_version = PositiveInteger(min_value=1)
    decision = serializers.ChoiceField(choices=['APPROVE', 'REJECT'])
    resource_version = PositiveInteger(min_value=1)
    motivo = NameField(min_length=10, max_length=1000)


def data(row):
    return json_data({**base_data(row), 'kind': 'ANIMAL_CONSOLIDATION', 'ranch_id': row.ranch_id,
        'resource_id': row.duplicate_id, 'resource_version': row.duplicate_version,
        'status': row.status, 'motivo': row.reason, 'requester_id': row.created_by.public_id if row.created_by_id else None,
        'proposed_changes': {'canonical_animal_id': row.canonical_id, 'duplicate_animal_id': row.duplicate_id,
            'canonical_version': row.canonical_version, 'duplicate_version': row.duplicate_version},
        'evidence_ids': row.evidence_ids, 'sin_evidencia_motivo': row.no_evidence_reason or None,
        'resolution': None if row.resolved_at is None else {'decision': row.status,
            'motivo': row.decision_reason, 'resolved_by': row.resolved_by.public_id if row.resolved_by_id else None,
            'resolved_at': row.resolved_at}})


def _locked_animals(actor, ranch_id, canonical_id, duplicate_id, permission):
    # Canonical and duplicate must both belong to the requested, authorized ranch.
    for identity in sorted((canonical_id, duplicate_id), key=str):
        actor_stay(actor, ranch_id, identity, permission, lock=True, section='FILIATION')
    rows = Animal.objects.select_for_update().in_bulk([canonical_id, duplicate_id])
    return rows[canonical_id], rows[duplicate_id]


@transaction.atomic
def create(actor, ranch_id, values, request_id):
    require_access(actor, ranch_id, PermissionCode.CORRECTION_REQUEST, section='FILIATION')
    fingerprint, replay = operation_replay(actor, 'ANIMAL_CONSOLIDATION_REQUEST', values, str(ranch_id))
    ranch = lock_ranch(ranch_id)
    require_access(actor, ranch_id, PermissionCode.CORRECTION_REQUEST, section='FILIATION')
    if replay is not None:
        return replay
    changes = values['proposed_changes']
    canonical, duplicate = _locked_animals(actor, ranch_id, changes['canonical_animal_id'],
        changes['duplicate_animal_id'], PermissionCode.CORRECTION_REQUEST)
    if (canonical.version, duplicate.version) != (changes['canonical_version'], changes['duplicate_version']):
        raise VersionConflict()
    if AnimalIdentityAlias.objects.filter(duplicate_id__in=[canonical.pk, duplicate.pk]).exists():
        raise StateConflict()
    files = evidence_for(ranch_id, values.get('evidence_ids', []), ['CORRECTION', 'ANIMAL', 'FILIATION'])
    row = AnimalConsolidationRequest.objects.create(**metadata(actor), ranch=ranch,
        canonical=canonical, duplicate=duplicate, canonical_version=canonical.version,
        duplicate_version=duplicate.version, reason=values['motivo'],
        evidence_ids=[str(file.pk) for file in files], no_evidence_reason=values.get('sin_evidencia_motivo', ''))
    result = data(row)
    op = confirm_operation(actor, ranch, 'ANIMAL_CONSOLIDATION_REQUEST', values, fingerprint, row, result)
    audit_snapshot(row, 'CREATE', actor, ranch, op, request_id, result, motivo=values['motivo'])
    return result


def _validate_identity(canonical, duplicate):
    # Explicit reviewer attestation is necessary but cannot override contradictory facts.
    if canonical.registry_status == 'ANNULLED' or duplicate.registry_status == 'ANNULLED':
        raise StateConflict()
    if canonical.sex != 'UNKNOWN' and duplicate.sex != 'UNKNOWN' and canonical.sex != duplicate.sex:
        raise ValidationError({'proposed_changes': 'Los sexos registrados contradicen una misma identidad.'})
    if canonical.birth_date and duplicate.birth_date and canonical.birth_date != duplicate.birth_date:
        raise ValidationError({'proposed_changes': 'Las fechas exactas contradicen una misma identidad.'})
    official = lambda animal: set(IdentificadorAnimal.objects.filter(animal=animal, status='ACTIVE',
        tipo__in=['OFFICIAL', 'SINIIGA']).values_list('tipo', 'valor', 'emisor'))
    first, second = official(canonical), official(duplicate)
    if first and second and first != second:
        raise ValidationError({'proposed_changes': 'Las identificaciones oficiales son incompatibles.'})
    # A canonical substitution must not introduce self-parentage, ancestry cycles,
    # or two different known parents for the same role.
    mapping = {duplicate.pk: canonical.pk}
    mapping.update(AnimalIdentityAlias.objects.values_list('duplicate_id', 'canonical_id'))
    graph, known = {}, {}
    def identity(pk):
        seen = set()
        while pk in mapping:
            if pk in seen:
                raise StateConflict()
            seen.add(pk)
            pk = mapping[pk]
        return pk
    for row in Parentage.objects.filter(active=True):
        child = identity(row.animal_id)
        parent = identity(row.parent_id) if row.parent_id else None
        if row.external_parent_id:
            key, signature = (child, row.role), ('EXTERNAL', row.external_parent_id)
            if key in known and known[key] != signature:
                raise ValidationError({'proposed_changes': 'Las filiaciones externas conocidas son incompatibles.'})
            known[key] = signature
        if parent:
            key = (child, row.role)
            if key in known and known[key] != parent:
                raise ValidationError({'proposed_changes': 'Las filiaciones conocidas son incompatibles.'})
            known[key] = parent
            graph.setdefault(child, set()).add(parent)
    from .models import CriaParto
    for child_id, mother_id in CriaParto.objects.exclude(birth__status='ANNULLED').values_list('animal_id', 'birth__mother_id'):
        child, parent = identity(child_id), identity(mother_id)
        key = (child, 'MOTHER')
        if key in known and known[key] != parent:
            raise ValidationError({'proposed_changes': 'Las madres registradas son incompatibles.'})
        known[key] = parent
        graph.setdefault(child, set()).add(parent)
    def visit(node, pending, visited):
        if node in pending:
            raise ValidationError({'proposed_changes': 'La consolidación formaría un ciclo genealógico.'})
        if node in visited:
            return
        pending.add(node)
        for parent in graph.get(node, ()):
            visit(parent, pending, visited)
        pending.remove(node)
        visited.add(node)
    visited = set()
    for node in graph:
        visit(node, set(), visited)


@transaction.atomic
def resolve(actor, ranch_id, row_id, values, request_id, *, expected_association_id=None):
    authorize(actor, ranch_id, section='FILIATION', expected_association_id=expected_association_id)
    fingerprint, replay = operation_replay(actor, 'ANIMAL_CONSOLIDATION_RESOLVE', values, str(row_id))
    ranch = lock_ranch(ranch_id)
    row = AnimalConsolidationRequest.objects.select_for_update().filter(pk=row_id, ranch=ranch).first()
    if row is None:
        raise NotFound()
    affiliation = authorize(actor, ranch_id, capturer_id=row.created_by_id, section='FILIATION',
        expected_association_id=expected_association_id)
    if affiliation is not None and row.created_at < affiliation.active_from:
        raise NotFound()
    if replay is not None:
        return replay
    if row.status != 'PENDING':
        raise StateConflict()
    if row.version != values['base_version']:
        raise VersionConflict()
    _advisory_lock('parentage-graph', 'global')
    identities = {animal.pk: animal for animal in Animal.objects.select_for_update().order_by('pk').filter(
        pk__in=[row.canonical_id, row.duplicate_id])}
    canonical, duplicate = identities[row.canonical_id], identities[row.duplicate_id]
    if (canonical.version, duplicate.version) != (row.canonical_version, row.duplicate_version):
        raise VersionConflict()
    if values['resource_version'] != duplicate.version:
        raise VersionConflict()
    if AnimalIdentityAlias.objects.filter(duplicate_id__in=[canonical.pk, duplicate.pk]).exists():
        raise StateConflict()
    # Recheck both memberships without demanding the reviewer's ordinary capture grant.
    if any(not EstanciaAnimal.objects.filter(animal=animal, ranch=ranch).exclude(status='ANNULLED').exists()
           for animal in (canonical, duplicate)):
        raise NotFound()
    before = data(row)
    before_duplicate, before_canonical = duplicate.version, canonical.version
    previous_registry_status = duplicate.registry_status
    if values['decision'] == 'APPROVE':
        _validate_identity(canonical, duplicate)
        if row.evidence_ids:
            evidence_for(ranch_id, row.evidence_ids, ['CORRECTION', 'ANIMAL', 'FILIATION'])
        # Events, offspring, payments and prior links retain their original IDs.
        AnimalIdentityAlias.objects.create(**metadata(actor), ranch=ranch, duplicate=duplicate,
            canonical=canonical, resolution=row)
        duplicate.registry_status = 'ANNULLED'
        duplicate.version += 1
        duplicate.updated_by = actor
        duplicate.save(update_fields=['registry_status', 'version', 'updated_by', 'updated_at'])
        canonical.version += 1
        canonical.updated_by = actor
        canonical.save(update_fields=['version', 'updated_by', 'updated_at'])
        row.status = 'APPROVED'
    else:
        row.status = 'REJECTED'
    row.decision_reason, row.resolved_by, row.resolved_at = values['motivo'], actor, timezone.now()
    row.version += 1
    row.updated_by = actor
    row.save()
    result = data(row)
    op = confirm_operation(actor, ranch, 'ANIMAL_CONSOLIDATION_RESOLVE', values, fingerprint, row, result)
    audit_snapshot(row, 'RESOLVE', actor, ranch, op, request_id, result, before=before, motivo=values['motivo'])
    if row.status == 'APPROVED':
        from apps.auditing.services import ContextoAuditoria, ambito_rancho
        context = ContextoAuditoria(ambito=ambito_rancho(ranch), actor=actor, accion='CORRECT',
            motivo=values['motivo'], operacion=op, request_id=request_id, resolution_id=row.pk)
        context.registrar(duplicate, antes={'estado_registro': previous_registry_status},
            despues={'estado_registro': 'ANNULLED', 'canonical_animal_id': canonical.pk},
            version_antes=before_duplicate, version_despues=duplicate.version)
        context.registrar(canonical, antes={'aliases': []}, despues={'added_alias': duplicate.pk},
            version_antes=before_canonical, version_despues=canonical.version)
    return result
