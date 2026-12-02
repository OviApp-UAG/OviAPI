"""Admission of ordered offline captures without modifying earlier receipts."""
from rest_framework.exceptions import ValidationError

from apps.core.exceptions import StateConflict
from .models import Operacion


class DependencyPending(StateConflict):
    """Transport deferral. No receipt is acknowledged until the unit is admitted."""


def queue_links(data):
    links = {}
    if data.get('supersedes_operation_id'):
        links['supersedes_operation_id'] = str(data['supersedes_operation_id'])
    if data.get('depends_on_operation_ids'):
        links['depends_on_operation_ids'] = sorted(str(item) for item in data['depends_on_operation_ids'])
    return links


def dependency_rejected(actor, ranch_id, links):
    """Only inspect receipts in the submitting account and ranch after authorization."""
    from .idempotency import receipt_status

    dependencies = links.get('depends_on_operation_ids', [])
    previous = links.get('supersedes_operation_id')
    identifiers = [*dependencies, previous] if previous else dependencies
    receipts = Operacion.objects.filter(author=actor, ranch_id=ranch_id, operation_id__in=identifiers)
    indexed = {str(row.operation_id): row for row in receipts}
    if previous and (previous not in indexed or receipt_status(indexed[previous]) != 'REJECTED'):
        raise ValidationError({'supersedes_operation_id': 'Se requiere un rechazo propio del mismo rancho. Los conflictos se resuelven por su trámite.'})
    waiting = False
    for identifier in dependencies:
        receipt = indexed.get(identifier)
        status = receipt_status(receipt) if receipt else None
        if status == 'REJECTED':
            return True
        # A purchase/birth already created the animal even if its photo is due.
        # FILE_UPLOAD with pending evidence has not delivered the required file.
        applied = status == 'CONFIRMED' or (status == 'EVIDENCE_PENDING' and receipt.resource_id is not None
            and receipt.kind in ('ANIMAL_PURCHASE', 'BIRTH_CREATE', 'BIRTH_REVIEW'))
        if not applied:
            waiting = True
    if waiting:
        raise DependencyPending()
    return False
