"""Explicit offline handlers; all writes use the same online domain services."""
from apps.accounts.access_policy import PermissionCode as P
from apps.core.domain import write_operation, json_data
from apps.reproduction.births import submit as submit_birth
from apps.animals.registration import register_purchase
from apps.animals.captures import create_weight, assign_corral
from apps.animals.weaning import create_weaning
from apps.health.services import create_fact, create_treatment
from apps.health.batches import create_batch
from apps.finances.services import apply_entry
from .idempotency import ONLINE_KINDS, parsed_payload
from .inputs import KIND_INPUT, RANCH_KINDS


def apply_capture(request, data):
    values = {**parsed_payload(data), 'operation_id': data['operation_id']}
    actor, ranch_id, animal_id = request.user, data['ranch_id'], data['resource_id']
    kind = data['kind']
    if kind == 'BIRTH_CREATE':
        outcome = submit_birth(actor, ranch_id, values, request.auth.device_id,
            getattr(request, 'request_id', None))
        result, status_code = outcome[:2]
        return json_data(result), status_code
    handlers = {
        'WEIGHT_CREATE': lambda ranch: create_weight(actor, ranch, animal_id, values),
        'CORRAL_ASSIGNMENT': lambda ranch: assign_corral(actor, ranch, animal_id, values),
        'TREATMENT_CREATE': lambda ranch: create_treatment(actor, ranch, animal_id, values),
        'TREATMENT_BATCH_CREATE': lambda ranch: create_batch(actor, ranch, values),
        'WEANING_CREATE': lambda ranch: create_weaning(actor, ranch, values),
        'ANIMAL_CREATE': lambda ranch: register_purchase(actor, ranch, values),
        'FINANCIAL_ENTRY_CREATE': lambda ranch: apply_entry(actor, ranch, values, getattr(request, 'request_id', None)),
    }
    facts = {'ISOLATION_CREATE': 'ISOLATION', 'REINTEGRATION_CREATE': 'REINTEGRATION',
             'DEATH_CREATE': 'DEATH', 'MISSING_REPORT_CREATE': 'MISSING'}
    handler = handlers.get(kind)
    if kind in facts:
        handler = lambda ranch: create_fact(actor, ranch, animal_id, facts[kind], values)
    result = write_operation(actor, ranch_id, KIND_INPUT[kind][1], values, ONLINE_KINDS[kind],
        str(ranch_id if kind in RANCH_KINDS else animal_id), getattr(request, 'request_id', None),
        handler, section=KIND_INPUT[kind][2])
    return json_data(result), 200 if kind == 'CORRAL_ASSIGNMENT' else 201
