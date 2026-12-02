"""Explicit offline handlers; all writes use the same online domain services."""
from apps.accounts.access_policy import PermissionCode as P
from apps.core.domain import write_operation, json_data, require_responsible
from apps.reproduction.births import submit as submit_birth
from apps.animals.registration import register_purchase
from apps.animals.captures import create_weight, assign_corral
from apps.animals.weaning_config import confirm_weaning
from apps.health.services import create_fact, create_treatment
from apps.health.batches import create_batch
from apps.finances.services import apply_entry
from .idempotency import ONLINE_KINDS, parsed_payload
from .inputs import KIND_INPUT, RANCH_KINDS


def apply_capture(request, data, *, captured_at=None):
    values = {**parsed_payload(data), 'operation_id': data['operation_id']}
    actor, ranch_id, animal_id = request.user, data['ranch_id'], data['resource_id']
    kind = data['kind']
    if kind == 'BIRTH_CREATE':
        outcome = submit_birth(actor, ranch_id, values, request.auth.device_id,
            getattr(request, 'request_id', None), captured_at=captured_at)
        result, status_code = outcome[:2]
        return json_data(result), status_code
    def handler(ranch):
        return domain_capture(kind, actor, ranch, animal_id, values, getattr(request, 'request_id', None))
    result = write_operation(actor, ranch_id, KIND_INPUT[kind][1], values, ONLINE_KINDS[kind],
        str(ranch_id if kind in RANCH_KINDS else animal_id), getattr(request, 'request_id', None),
        handler, section=KIND_INPUT[kind][2])
    return json_data(result), 200 if kind == 'CORRAL_ASSIGNMENT' else 201


def domain_capture(kind, author, ranch, animal_id, values, request_id, *, authority=None,
                   resolve_responsible=require_responsible):
    """The domain owns every invariant. Review supplies its authority separately from attribution."""
    options = {'authority': authority, 'resolve_responsible': resolve_responsible}
    individual = {'WEIGHT_CREATE': create_weight, 'CORRAL_ASSIGNMENT': assign_corral,
                  'TREATMENT_CREATE': create_treatment}
    if kind in individual:
        return individual[kind](author, ranch, animal_id, values, **options)
    collective = {'TREATMENT_BATCH_CREATE': create_batch, 'WEANING_CREATE': confirm_weaning,
                  'ANIMAL_CREATE': register_purchase}
    if kind in collective:
        return collective[kind](author, ranch, values, **options)
    if kind == 'FINANCIAL_ENTRY_CREATE':
        return apply_entry(author, ranch, values, request_id, authority=authority)
    facts = {'ISOLATION_CREATE': 'ISOLATION', 'REINTEGRATION_CREATE': 'REINTEGRATION',
             'DEATH_CREATE': 'DEATH', 'MISSING_REPORT_CREATE': 'MISSING'}
    return create_fact(author, ranch, animal_id, facts[kind], values, **options)
