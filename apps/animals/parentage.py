"""Filiación global, historial por rol y consulta limitada al ámbito del lector."""
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError, PermissionDenied
from apps.accounts.access_policy import PermissionCode, effective_vinculo_permissions
from apps.accounts.services import _advisory_lock
from apps.animals.models import Animal, EstanciaAnimal
from apps.associations.models import Afiliacion
from apps.core.domain import actor_stay, require_access, domain_error, metadata
from apps.core.exceptions import StateConflict
from apps.ranches.models import Vinculo
from .movement_models import TransferProposalMember
from apps.ranches.services import audit_snapshot
from .domain_models import Parentage, ExternalAncestor
from .genealogia import check_parentage, GenealogyValidationError


def _animal_data(animal):
    return {'sexo': animal.sex, 'fecha_nacimiento': animal.birth_date, 'nacimiento_exacto': animal.birth_date is not None}


def visible_parent_stay(actor, parent_id, preferred_ranch_id):
    candidates = list(EstanciaAnimal.objects.filter(animal_id=parent_id).exclude(status='ANNULLED').select_related('animal').order_by('-entry_date'))
    candidates.sort(key=lambda stay: stay.ranch_id != preferred_ranch_id)
    for stay in candidates:
        try:
            require_access(actor, stay.ranch_id, PermissionCode.ANIMAL_READ, section='FILIATION')
            return stay
        except (NotFound, PermissionDenied):
            continue
    return None


def store_parentage(actor, ranch, animal, role, value, *, initial=False, authority=None, reviewed_request=None,
                    source_pregnancy=None):
    """El llamador aporta autorización, operación y TX. Serializa el grafo completo."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('La filiación se escribe dentro de una transacción.')
    _advisory_lock('parentage-graph', 'global')
    from .identities import canonical_id
    if canonical_id(animal.pk) != animal.pk:
        raise StateConflict()
    if value.get('animal_id') and canonical_id(value['animal_id']) != value['animal_id']:
        raise ValidationError({'progenitor': 'Selecciona la identidad canónica del progenitor consolidado.'})
    child = Animal.objects.select_for_update().get(pk=animal.pk)
    if not initial:
        from apps.associations.services import requiere_correccion_animal
        protected = requiere_correccion_animal(ranch.pk, child)
        if protected:
            from apps.reproduction.correction_models import BirthCorrectionRequest
            if (reviewed_request is None or not BirthCorrectionRequest.objects.filter(
                    pk=reviewed_request.pk, birth__ranch=ranch, birth__crias__animal=child,
                    status='APPROVED', resolved_by=actor).exists()):
                raise StateConflict()
    rows = Parentage.objects.filter(active=True)
    links = [{'hijo_id': str(canonical_id(row.animal_id)), 'rol': 'MADRE' if row.role == 'MOTHER' else 'PADRE',
              'progenitor_id': str(canonical_id(row.parent_id)) if row.parent_id else None} for row in rows]
    animals = {str(child.pk): _animal_data(child)}
    parent_id = value.get('animal_id')
    external_id = value.get('referencia_externa_id')
    if parent_id:
        parent_stay = visible_parent_stay(authority or actor, parent_id, ranch.pk)
        if parent_stay is None:
            raise NotFound()
        animals[str(parent_id)] = _animal_data(parent_stay.animal)
    if external_id:
        external = ExternalAncestor.objects.filter(pk=external_id, ranch=ranch).first()
        if external is None:
            raise NotFound()
        expected_sex = 'FEMALE' if role == 'MOTHER' else 'MALE'
        if external.sex not in (expected_sex, 'UNDETERMINED'):
            raise ValidationError({'progenitor': 'El sexo de la referencia externa no corresponde al rol.'})
    from apps.storage.services import evidence_by_animal
    files = evidence_by_animal(ranch.pk, value.get('evidence_ids', []),
                               ['FILIATION', 'GENETIC', 'CORRECTION'], [child.pk]).get(child.pk, [])
    if value['certeza'] == 'GENETICALLY_VERIFIED' and not any(file.purpose == 'GENETIC' for file in files):
        raise ValidationError({'certeza': 'La certeza genética necesita evidencia genética confirmada.'})
    normalized = {**value, 'animal_id': str(parent_id) if parent_id else None}
    try:
        result = check_parentage(str(child.pk), 'MADRE' if role == 'MOTHER' else 'PADRE', normalized, animals, links)
    except GenealogyValidationError as exc:
        domain_error(exc)
    if external_id and external.sex == 'UNDETERMINED':
        result = {'resultado': 'REVIEW', 'motivos': ['Sexo de la referencia externa por confirmar.']}
    old = Parentage.objects.filter(animal=child, role=role, active=True).first()
    if initial and old is not None:
        raise StateConflict()
    if old is not None:
        old.active, old.retired_at = False, timezone.now()
        old.version += 1
        old.save(update_fields=['active', 'retired_at', 'version', 'updated_at'])
    row = Parentage.objects.create(
        **metadata(actor), animal=child, ranch=ranch, role=role, kind=value['tipo'],
        parent_id=parent_id, external_parent_id=external_id,
        certainty=value['certeza'], reason=value.get('motivo', ''), source_pregnancy=source_pregnancy,
        review_required=result['resultado'] == 'REVIEW', review_reasons=result['motivos'],
    )
    row.evidence.set(files)
    return row, result


def genealogy(actor, ranch_id, animal_id):
    initial_stay = actor_stay(actor, ranch_id, animal_id, PermissionCode.ANIMAL_READ, section='FILIATION')
    from apps.auditing.transfer_history import predecessor
    now = timezone.now()
    links = Vinculo.objects.filter(user=actor, ranch_id=ranch_id, scope_type='RANCH', status='ACTIVE',
                                   valid_from__lte=now).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now))
    can_receive = any(PermissionCode.ANIMAL_READ in effective_vinculo_permissions(link) for link in links)
    from .identities import canonical_id, family_ids
    requested_id, animal_id = animal_id, canonical_id(animal_id)
    nodes, edges = {}, []
    def visit(child_id, stay, level, lineage):
        if level > 3:
            return
        rows = {}
        family = family_ids(child_id, ranch_id)
        outgoing = TransferProposalMember.objects.filter(
            origin_stay=stay, destination_folio__isnull=False, proposal__status='ACCEPTED',
        ).select_related('proposal').first()
        cutoff = outgoing.proposal.concluded_at if outgoing else None
        local = Parentage.objects.filter(animal_id__in=family, ranch_id=stay.ranch_id)
        if cutoff:
            local = local.filter(created_at__lte=cutoff).filter(
                Q(retired_at__isnull=True) | Q(retired_at__gt=cutoff))
        else:
            local = local.filter(active=True)
        for parentage in local.select_related('external_parent').order_by('-created_at', '-pk'):
            rows.setdefault(parentage.role, parentage)
        incoming = predecessor(stay) if can_receive else None
        seen = {stay.pk}
        while incoming and incoming.origin_stay_id not in seen:
            origin = incoming.origin_stay
            seen.add(origin.pk)
            at = incoming.proposal.concluded_at
            historic = Parentage.objects.filter(animal_id=child_id, ranch_id=origin.ranch_id,
                                                kind__in=('INTERNAL', 'PRESUMED'), parent__isnull=False, created_at__lte=at).filter(
                Q(retired_at__isnull=True) | Q(retired_at__gt=at))
            for parentage in historic.order_by('-created_at', '-pk'):
                rows.setdefault(parentage.role, parentage)
            if 'MOTHER' not in rows:
                from apps.reproduction.models import CriaParto
                birth = CriaParto.objects.filter(animal_id=child_id, birth__ranch_id=origin.ranch_id,
                                                birth__effective_date__range=(origin.entry_date, origin.exit_date),
                                                birth__created_at__lte=at).exclude(birth__status='ANNULLED').select_related('birth').first()
                if birth:
                    rows['MOTHER'] = Parentage(role='MOTHER', kind='INTERNAL', parent_id=birth.birth.mother_id,
                                               certainty='DECLARED', ranch_id=origin.ranch_id)
            incoming = predecessor(origin)
        # Las crías previas a esta migración ya conservan su madre en CriaParto.
        if 'MOTHER' not in rows:
            from apps.reproduction.models import CriaParto
            birth = CriaParto.objects.filter(animal_id__in=family).exclude(birth__status='ANNULLED').select_related('birth').first()
            if birth and birth.birth.ranch_id == stay.ranch_id and (cutoff is None or birth.birth.created_at <= cutoff):
                rows['MOTHER'] = Parentage(role='MOTHER', kind='INTERNAL', parent_id=birth.birth.mother_id, certainty='DECLARED')
        for role in ('MOTHER', 'FATHER'):
            row = rows.get(role)
            resolved_parent = canonical_id(row.parent_id) if row and row.parent_id else None
            edge = {'hijo_id': str(child_id), 'rol': role, 'tipo': row.kind if row else 'UNKNOWN',
                    'certeza': row.certainty if row else 'DECLARED',
                    'progenitor_id': str(resolved_parent) if resolved_parent else None,
                    'historical_parent_id': str(row.parent_id) if row and row.parent_id else None,
                    'motivo': row.reason if row else 'Sin registro de filiación.'}
            edge['requiere_revision'] = row.review_required if row else False
            if row is None:
                edge['faltantes'] = ['progenitor']
            if row and row.external_parent_id:
                ref = row.external_parent
                edge['referencia_externa'] = {'id': str(ref.pk), 'nombre_o_identificador': ref.name,
                                              'emisor': ref.issuer or None, 'folio': ref.folio or None}
            if row and row.ranch_id and row.ranch_id != stay.ranch_id:
                edge['motivo'] = ''
                edge['requiere_revision'] = False
            edges.append(edge)
            if not row or not resolved_parent or resolved_parent in lineage:
                continue
            parent_id = resolved_parent
            parent_stay = visible_parent_stay(actor, parent_id, ranch_id)
            imported = row.ranch_id and row.ranch_id != stay.ranch_id
            visible = parent_stay is not None and (not imported or parent_stay.ranch_id == ranch_id)
            node = {'id': str(parent_id), 'accesible': visible}
            if visible:
                folio = parent_stay.folios.filter(status='EFFECTIVE').first()
                node['folio'] = folio.folio if folio else None
            nodes[str(parent_id)] = node
            if visible:
                visit(parent_id, parent_stay, level + 1, lineage | {parent_id})
    visit(animal_id, initial_stay, 1, {animal_id})
    return {'animal_id': str(animal_id), 'requested_animal_id': str(requested_id),
            'profundidad': 3, 'nodos': list(nodes.values()), 'vinculos': edges,
            'aviso': 'Registro del rancho; no certifica parentesco, pureza ni consanguinidad.'}
