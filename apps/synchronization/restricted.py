"""Historical delivery never restores withdrawn access to ranch data."""
from django.utils import timezone
from rest_framework.exceptions import PermissionDenied

from apps.core.exceptions import GlobalSuspensionRequiresSupport


def require_active_account(request):
    from django.contrib.auth import get_user_model
    current = get_user_model().objects.filter(pk=request.user.pk).values('status', 'is_active').first()
    if current is None or current['status'] != 'ACTIVE' or not current['is_active']:
        raise GlobalSuspensionRequiresSupport()


def lock_delivery_identity(request, authorization_id, original_author_id):
    """Recheck the active session and both people under the same locks as account closure."""
    from django.contrib.auth import get_user_model
    from apps.accounts.models import SesionDispositivo
    from .models import AutorizacionOffline
    people = {row.pk: row for row in get_user_model().objects.select_for_update(no_key=True).filter(
        pk__in=(request.user.pk, original_author_id)).order_by('pk')}
    if not people[request.user.pk].is_active or people[request.user.pk].status != 'ACTIVE':
        raise GlobalSuspensionRequiresSupport()
    auth = AutorizacionOffline.objects.select_for_update().get(pk=authorization_id)
    sessions = {row.pk: row for row in SesionDispositivo.objects.select_for_update(no_key=True).filter(
        pk__in=(request.auth.pk, auth.session_id)).order_by('pk')}
    session = sessions[request.auth.pk]
    if (session.user_id != request.user.pk or session.status != 'ACTIVE'
            or session.device_id != request.auth.device_id or session.revoked_at is not None
            or session.absolute_expires_at <= timezone.now()):
        raise PermissionDenied()
    auth.session = sessions[auth.session_id]
    return auth, people[original_author_id]


def delivery_is_restricted(operation):
    if operation.kind == 'FILE_UPLOAD' and (operation.response_data or {}).get('_historical_evidence') is True:
        return True
    return authorization_is_restricted(operation.offline_authorization, operation.ranch_id)


def authorization_is_restricted(auth, ranch_id):
    if auth is None:
        return False
    from django.db.models import Q
    from apps.accounts.credentials import ProfessionalAccreditation
    from apps.core.models import Afiliacion, Vinculo
    now = timezone.now()
    if auth.revoked_at is not None or auth.session.revoked_at is not None or auth.session.status == 'REVOKED':
        return True
    saved = auth.context_snapshot.get(str(ranch_id), {})
    if not saved.get('links'):
        # Legacy grants contain no per-link snapshot. Never expose a historical
        # payload by guessing which current membership issued that authorization.
        return True
    for grant in saved['links']:
        link = Vinculo.objects.filter(pk=grant['id'], user_id=auth.user_id).first()
        if (link is None or link.status != 'ACTIVE' or link.valid_from > now
                or (link.valid_until is not None and link.valid_until <= now)
                or link.access_revision != grant['revision'] or link.profile != grant['profile']
                or link.profile_version != grant.get('profile_version')
                or link.permissions != grant['permissions']):
            return True
    for grant in saved.get('affiliations', []):
        row = Afiliacion.objects.filter(pk=grant['id'], ranch_id=ranch_id).first()
        if (row is None or row.status not in ('ACTIVE', 'WITHDRAWAL_PENDING')
                or row.shared_sections != grant['sections']
                or (getattr(row, 'withdrawal_due_at', None) is not None and row.withdrawal_due_at <= now)):
            return True
    if any(grant['profile'] in ('PRIVATE_VET', 'ASSOCIATION_VET', 'EVALUATOR_TECH') for grant in saved['links']):
        return not ProfessionalAccreditation.objects.filter(
            pk__in=saved.get('accreditations', []), user_id=auth.user_id, ranch_id=ranch_id,
            active=True, valid_from__lte=now,
        ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now)).exists()
    return False


def minimal_restricted_receipt(operation):
    from apps.accounts.serializers import instant
    from .idempotency import receipt_status
    # No ranch identifier, resource, private payload, evidence metadata, or field
    # values leave this channel. Purging is instructed only after durable intake.
    return {'operation_id': str(operation.operation_id), 'status': receipt_status(operation),
            'received_at': instant(operation.received_at), 'restricted_channel': True,
            'purge_local_copy': True}
