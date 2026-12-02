"""Immutable consultation packages, independent of the offline capture queue."""
from datetime import timedelta
from hashlib import sha256
from itertools import batched, chain
import json

from django.db import DatabaseError, connection, transaction
from django.utils import timezone
from rest_framework.exceptions import APIException, NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PermissionCode, Scope, ScopeKind, evaluate_access
from apps.accounts.credentials import DatabaseAccreditationReader
from apps.accounts.sensitive_action_policy import ActingSessionState
from apps.accounts.serializers import instant
from apps.associations import policy as affiliation_policy
from apps.associations.models import Afiliacion
from apps.core.domain import json_data
from apps.core.exceptions import IdempotencyConflict, StateConflict
from apps.ranches.models import Ranch
from apps.storage.models import EvidenceLink

from .download_models import OfflineDownload, OfflineDownloadPart
from .download_projection import photo_links, selection_rows
from .models import AutorizacionOffline
from .restricted import authorization_is_restricted, require_active_account
from .services import fingerprint_payload
from .validation import snapshot_context


SECTION_PERMISSIONS = {
    'IDENTIFICATION': PermissionCode.ANIMAL_READ,
    'INVENTORY': PermissionCode.ANIMAL_READ,
    'BIRTHS': PermissionCode.BIRTH_READ,
    'FILIATION': PermissionCode.ANIMAL_READ,
    'HEALTH': PermissionCode.HEALTH_READ,
    'REPRODUCTION': PermissionCode.REPRODUCTION_READ,
    'FINANCE': PermissionCode.FINANCE_VIEW,
    'NUTRITION': PermissionCode.NUTRITION_READ,
}
PROCEDURE_GRANTS = tuple((code, 'PROCEDURES') for code in (PermissionCode.CORRECTION_REQUEST,
    PermissionCode.CORRECTION_RESOLVE, PermissionCode.AFFILIATION_READ_SHARED, PermissionCode.AFFILIATION_REQUEST))
EXTRA_GRANTS = ((PermissionCode.MEASUREMENT_READ, 'INVENTORY'), *PROCEDURE_GRANTS)
LIMITS = {'WEB': (10_000, 150_000_000), 'MOBILE': (5_000, 2_000_000_000)}
SCHEMA_VERSION = '1.0'


class PreparationUnavailable(APIException):
    status_code = 503
    default_code = 'SERVICE_UNAVAILABLE'


def _validate_access(request, auth, ranch_id, selection, now):
    require_active_account(request)
    session = request.auth
    if (request.acting_session is None or request.acting_session.state is not ActingSessionState.ACTIVE
            or session.user_id != request.user.pk or session.device_id != auth.device_id):
        raise PermissionDenied()
    scope = str(ranch_id)
    sections = selection['sections']
    issued_context = auth.context_snapshot.get(scope, {})
    if scope not in auth.scopes or not set(sections).issubset(issued_context.get('sections', [])):
        raise PermissionDenied()
    if (auth.session.status != 'ACTIVE' or auth.session.absolute_expires_at <= now or auth.expires_at <= now
            or authorization_is_restricted(auth, ranch_id)):
        raise StateConflict()
    effective = auth.effective_permissions.get(scope, [])
    reader = DatabaseAccreditationReader()
    allowed = set()
    pairs = [(SECTION_PERMISSIONS[section], section) for section in sections if section != 'PROCEDURES']
    extras = [pair for pair in EXTRA_GRANTS if pair[1] in sections]
    for permission, section in pairs + extras:
        if permission.value in effective and evaluate_access(
                request.user, Scope(ScopeKind.RANCH, ranch_id), permission, section=section,
                session=request.acting_session, accreditation_reader=reader, now=now).allowed:
            allowed.add((permission, section))
    if not set(pairs).issubset(allowed) or ('PROCEDURES' in sections and not allowed.intersection(PROCEDURE_GRANTS)):
        raise PermissionDenied()
    current_context = snapshot_context(request.user, ranch_id, issued_context['sections'], now)
    # Compare the entire grant context as well as the active permission decisions. A new
    # direct link must never make data frozen under an institutional link reusable, or vice versa.
    if current_context != issued_context:
        raise StateConflict()
    affiliation_ids = [item['id'] for item in current_context['affiliations']]
    affiliations = list(Afiliacion.objects.filter(pk__in=affiliation_ids).order_by('pk').values_list(
        'pk', 'association_id', 'version', 'status', 'active_from', 'withdrawal_due_at',
    ))
    for _, association_id, *_ in affiliations:
        try:
            affiliation_policy.autorizar_expediente_compartido(request.user, association_id, now)
        except affiliation_policy.DecisionDenegada as exc:
            raise PermissionDenied() from exc
        assigned = affiliation_policy.ranchos_asignados(request.user, association_id, now)
        if assigned is not None and ranch_id not in assigned:
            raise PermissionDenied()
    return {'grants': sorted((code.value, section) for code, section in allowed), 'context': current_context,
            'affiliations': affiliations}


def _get_download(request, download_id, *, lock=False):
    qs = OfflineDownload.objects.select_related('authorization__session').filter(
        pk=download_id, author=request.user, authorization__device_id=request.auth.device_id,
    )
    row = (qs.select_for_update(of=('self',)) if lock else qs).first()
    if row is None:
        raise NotFound()
    return row


def _verify_download(request, download, now):
    if not download.manifest or download.expires_at <= now:
        raise StateConflict()
    try:
        snapshot = _validate_access(request, download.authorization, download.ranch_id,
                                    download.manifest['selection'], now)
    except PermissionDenied as exc:
        raise StateConflict() from exc
    if json_data(snapshot) != {key: value for key, value in download.access_snapshot.items() if key != 'photo_links'}:
        raise StateConflict()
    saved_links = download.access_snapshot['photo_links']
    if saved_links and len(saved_links) != EvidenceLink.objects.filter(pk__in=saved_links, unlinked_at__isnull=True).count():
        raise StateConflict()


def _preparation(request, values):
    # SET TRANSACTION must precede the first query in the enclosing transaction.
    with transaction.atomic(durable=True), connection.cursor() as cursor:
        cursor.execute('SET TRANSACTION ISOLATION LEVEL REPEATABLE READ')
        cursor.execute("SET LOCAL statement_timeout = '20s'")
        cursor.execute('SELECT transaction_timestamp()')
        now, = cursor.fetchone()
        selection = json_data({name: sorted(values.get(name, [])) for name in ('sections', 'animal_ids', 'lote_ids')})
        selection['include_photos'] = values['include_photos']
        fingerprint = fingerprint_payload({**values, **selection})
        previous = OfflineDownload.objects.select_related('authorization__session').filter(
            author=request.user, operation_id=values['operation_id'],
        ).first()
        if previous is not None:
            if previous.fingerprint != fingerprint:
                raise IdempotencyConflict()
            _verify_download(request, previous, now)
            return previous

        auth = AutorizacionOffline.objects.select_related('session').filter(
            pk=values['authorization_id'], user=request.user, device_id=values['device_id'],
        ).first()
        if auth is None:
            raise PermissionDenied()
        ranch_id = values['ranch_id']
        access = json_data(_validate_access(request, auth, ranch_id, selection, now))
        ranch = Ranch.objects.get(pk=ranch_id)
        max_animals, max_bytes = LIMITS[request.auth.client_type]
        animal_ids, coverage, rows = selection_rows(request.user, ranch, selection, access, now, max_animals)
        photo_refs, links, photos_by_section = photo_links(ranch_id, selection, animal_ids, now)
        access['photo_links'] = links
        expires = min(now + timedelta(hours=24), auth.expires_at)
        download = OfflineDownload.objects.create(
            author=request.user, ranch=ranch, authorization=auth, operation_id=values['operation_id'],
            fingerprint=fingerprint, expires_at=expires, access_snapshot=access,
        )
        parts, counts, total_bytes = [], {}, sum(file['size_bytes'] for file in photo_refs)
        for section, records in rows:
            counts[section] = 0
            for batch in batched(chain(records, photos_by_section.get(section, ())), 100):
                number = len(parts) + 1
                content = json.dumps(json_data({'download_id': download.pk, 'part_number': number,
                                              'section': section, 'records': batch}),
                                     ensure_ascii=False, separators=(',', ':'), allow_nan=False).encode('utf-8')
                total_bytes += len(content)
                if total_bytes > max_bytes or timezone.now() > now + timedelta(seconds=25):
                    raise ValidationError({'selection': 'Reduce la selección para preparar la copia completa.'})
                OfflineDownloadPart.objects.create(download=download, number=number, content=content)
                counts[section] += len(batch)
                parts.append({'part_number': number, 'type': section, 'record_count': len(batch),
                              'size_bytes': len(content), 'sha256': sha256(content).hexdigest()})
        download.manifest = {
            'download_id': str(download.pk), 'schema_version': SCHEMA_VERSION, 'ranch_id': str(ranch_id),
            'as_of': instant(now), 'authorization_id': str(auth.pk), 'offline_expires_at': instant(auth.expires_at),
            'expires_at': instant(expires), 'selection': selection, 'coverage': coverage, 'counts': counts,
            'size_bytes': total_bytes, 'parts': parts, 'files': photo_refs, 'confirmed_at': None,
        }
        download.save(update_fields=('manifest',))
        return download


def prepare(request, values):
    # Two simultaneous preparations may collide after seeing the same snapshot. Only a
    # fresh transaction can reuse the first committed operation under REPEATABLE READ.
    for _ in range(2):
        try:
            download = _preparation(request, values)
            _verify_download(request, download, timezone.now())
            return download
        except DatabaseError as exc:
            cause = exc.__cause__
            constraint = getattr(getattr(cause, 'diag', None), 'constraint_name', None)
            if getattr(cause, 'sqlstate', None) not in ('40001', '40P01', '57014', '55P03') and constraint != 'offline_download_operation_unique':
                raise
    raise PreparationUnavailable()


def retrieve(request, download_id):
    row = _get_download(request, download_id)
    _verify_download(request, row, timezone.now())
    return row


@transaction.atomic
def confirm(request, download_id, operation_id):
    row = _get_download(request, download_id, lock=True)
    now = timezone.now()
    _verify_download(request, row, now)
    if row.confirmation_operation_id is not None and row.confirmation_operation_id != operation_id:
        if OfflineDownload.objects.filter(author=request.user, confirmation_operation_id=operation_id).exists():
            raise IdempotencyConflict()
        raise StateConflict()
    if row.confirmed_at is None:
        row.confirmation_operation_id = operation_id
        row.confirmed_at = now
        try:
            with transaction.atomic():
                row.save(update_fields=('confirmed_at', 'confirmation_operation_id'))
        except DatabaseError as exc:
            if getattr(getattr(exc.__cause__, 'diag', None), 'constraint_name', None) == 'offline_confirm_operation_unique':
                raise IdempotencyConflict() from exc
            raise
    return row


def manifest(download):
    return {**download.manifest, 'confirmed_at': instant(download.confirmed_at) if download.confirmed_at else None}
