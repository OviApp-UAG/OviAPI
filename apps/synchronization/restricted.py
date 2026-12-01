"""Historical delivery never restores withdrawn access to ranch data."""
from django.utils import timezone

from apps.core.exceptions import GlobalSuspensionRequiresSupport


def require_active_account(request):
    from django.contrib.auth import get_user_model
    current = get_user_model().objects.filter(pk=request.user.pk).values('status', 'is_active').first()
    if current is None or current['status'] != 'ACTIVE' or not current['is_active']:
        raise GlobalSuspensionRequiresSupport()


def delivery_is_restricted(operation):
    auth = operation.offline_authorization
    if auth is None:
        return False
    from apps.core.models import Afiliacion, Vinculo
    now = timezone.now()
    if auth.revoked_at is not None:
        return True
    saved = auth.context_snapshot.get(str(operation.ranch_id), {})
    if not saved.get('links'):
        # Legacy grants contain no per-link snapshot. Never expose a historical
        # payload by guessing which current membership issued that authorization.
        return True
    for grant in saved['links']:
        link = Vinculo.objects.filter(pk=grant['id'], user_id=operation.author_id).first()
        if (link is None or link.status != 'ACTIVE' or link.valid_from > now
                or (link.valid_until is not None and link.valid_until <= now)
                or link.access_revision != grant['revision'] or link.profile != grant['profile']
                or link.profile_version != grant.get('profile_version')
                or link.permissions != grant['permissions']):
            return True
    for grant in saved.get('affiliations', []):
        row = Afiliacion.objects.filter(pk=grant['id'], ranch_id=operation.ranch_id).first()
        if (row is None or row.status not in ('ACTIVE', 'WITHDRAWAL_PENDING')
                or row.shared_sections != grant['sections']
                or (getattr(row, 'withdrawal_due_at', None) is not None and row.withdrawal_due_at <= now)):
            return True
    return False


def minimal_restricted_receipt(operation):
    from .idempotency import receipt_status
    # No ranch identifier, resource, private payload, evidence metadata, or field
    # values leave this channel. Purging is instructed only after durable intake.
    return {'operation_id': str(operation.operation_id), 'status': receipt_status(operation),
            'received_at': operation.received_at.isoformat(), 'restricted_channel': True,
            'purge_local_copy': True}
