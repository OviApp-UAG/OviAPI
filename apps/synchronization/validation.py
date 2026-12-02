"""Historical intake checks. These do not grant access to business resources."""
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.core.models import Afiliacion, EstanciaAnimal, Vinculo

MONTHLY_CUTOFF_ZONE = ZoneInfo('America/Mexico_City')


def monthly_cutoff_for(day):
    """First local instant outside the calendar month containing ``day``."""
    if isinstance(day, datetime):
        if timezone.is_naive(day):
            raise ValueError('day must include a timezone')
        day = day.astimezone(MONTHLY_CUTOFF_ZONE).date()
    if not isinstance(day, date):
        raise TypeError('day must be a date or datetime')
    year, month = (day.year + 1, 1) if day.month == 12 else (day.year, day.month + 1)
    return datetime.combine(date(year, month, 1), time.min, tzinfo=MONTHLY_CUTOFF_ZONE)


def interval_crosses_monthly_cutoff(interval):
    if interval is None:
        return False
    start, end = (value.astimezone(MONTHLY_CUTOFF_ZONE) for value in interval)
    if end < start:
        raise ValueError('capture interval end precedes start')
    return start.strftime('%Y-%m') != end.strftime('%Y-%m')


def snapshot_context(user, ranch_id, sections, now):
    live = Vinculo.objects.filter(user=user, status='ACTIVE', valid_from__lte=now).filter(
        Q(valid_until__isnull=True) | Q(valid_until__gt=now))
    direct = live.filter(scope_type='RANCH', ranch_id=ranch_id).first()
    links, affiliations = [], []
    if direct:
        links.append(direct)
    if direct is None or direct.profile == 'ASSOCIATION_VET':
        from apps.associations.services import q_viva
        candidates = live.filter(scope_type='ASSOCIATION')
        if direct is not None:
            candidates = candidates.filter(profile='ASSOCIATION_VET', delegated_ranches=ranch_id)
        for link in candidates.order_by('pk'):
            affiliation = Afiliacion.objects.filter(ranch_id=ranch_id, association_id=link.association_id).filter(
                q_viva(now)).first()
            if affiliation:
                links.append(link)
                affiliations.append(affiliation)
                break
    context = {'sections': list(sections),
        'links': [{'id': str(link.pk), 'revision': link.access_revision, 'profile_version': link.profile_version,
                   'profile': link.profile, 'permissions': link.permissions} for link in links],
        'affiliations': [{'id': str(row.pk), 'sections': row.shared_sections} for row in affiliations]}
    if any(link.profile in ('PRIVATE_VET', 'ASSOCIATION_VET', 'EVALUATOR_TECH') for link in links):
        from apps.accounts.credentials import ProfessionalAccreditation
        context['accreditations'] = [str(pk) for pk in ProfessionalAccreditation.objects.filter(
            user=user, ranch_id=ranch_id, active=True, valid_from__lte=now
            ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now)).values_list('pk', flat=True)]
    return context


def capture_interval(auth, context):
    declared = context.get('declared_at')
    elapsed = context.get('monotonic_elapsed_ms')
    client_reference = context.get('server_reference_at')
    if declared is None or elapsed is None:
        return None
    try:
        estimated = auth.server_reference_at + timedelta(milliseconds=elapsed)
        uncertainty = abs(declared - estimated)
        lower, upper = estimated - uncertainty, estimated + uncertainty
    except OverflowError:
        raise ValidationError({'declared_at': 'Fecha de captura fuera de rango válido.'}) from None
    # A mismatched reference is not evidence of clock continuity.
    if (client_reference != auth.server_reference_at or not context.get('boot_context_id')
            or context.get('time_confidence') != 'CONTRASTABLE'):
        return None
    return lower, upper


def declared_clock_skew_exceeds_tolerance(auth, context):
    declared = context.get('declared_at')
    elapsed = context.get('monotonic_elapsed_ms')
    reference = context.get('server_reference_at')
    if declared is None or elapsed is None or reference != auth.server_reference_at:
        return False
    try:
        estimated = auth.server_reference_at + timedelta(milliseconds=elapsed)
    except OverflowError:
        return True
    return abs(declared - estimated) > timedelta(minutes=5)


def crosses_birth_cutoff(kind, ranch, interval):
    if kind != 'BIRTH_CREATE' or interval is None:
        return False
    # The institutional close is a fixed calendar boundary for this product
    # version; a ranch timezone must not move a closed month retroactively.
    if not interval_crosses_monthly_cutoff(interval):
        return False
    from apps.associations.services import q_viva
    return Afiliacion.objects.filter(ranch=ranch).filter(q_viva(timezone.now())).exists()


def historical_cutoff(auth, ranch_id, *, require_history=False):
    cutoffs = [auth.expires_at, auth.revoked_at, auth.session.absolute_expires_at, auth.session.revoked_at]
    snapshot = auth.context_snapshot.get(str(ranch_id), {})
    if require_history and not snapshot.get('links'):
        raise PermissionDenied('No se conserva el vínculo que otorgó el permiso.')
    if not snapshot:
        # Authorizations issued before the context migration still retain usable
        # membership end dates. Missing evidence always goes to manual review.
        legacy = Vinculo.objects.filter(user_id=auth.user_id, ranch_id=ranch_id,
            scope_type='RANCH', valid_from__lte=auth.issued_at).filter(
                Q(valid_until__isnull=True) | Q(valid_until__gte=auth.issued_at))
        for link in legacy:
            cutoffs.append(link.valid_until)
            if link.access_revision != auth.access_revision and link.updated_at >= auth.issued_at:
                cutoffs.append(link.updated_at)
    for saved in snapshot.get('links', []):
        link = Vinculo.objects.filter(pk=saved['id'], user_id=auth.user_id).first()
        if link is None:
            if require_history:
                raise PermissionDenied()
            continue  # Missing history can only be reviewed, never applied automatically.
        cutoffs.append(link.valid_until)
        changed = (link.access_revision != saved['revision'] or link.profile != saved['profile']
                   or link.profile_version != saved.get('profile_version') or link.permissions != saved['permissions']
                   or link.status != 'ACTIVE')
        if changed and link.updated_at >= auth.issued_at:
            cutoffs.append(link.updated_at)
        if changed:
            from apps.auditing.models import Auditoria
            first_change = Auditoria.objects.filter(resource_type='Vinculo', resource_id=link.pk,
                recorded_at__gte=auth.issued_at, action__in=('CHANGE_PERMISSIONS', 'REVOKE', 'UPDATE')
                ).order_by('recorded_at').values_list('recorded_at', flat=True).first()
            cutoffs.append(first_change)
            if require_history and link.access_revision > saved['revision'] + 1 and first_change is None:
                raise PermissionDenied('No se conserva la secuencia de permisos históricos.')
    for saved in snapshot.get('affiliations', []):
        row = Afiliacion.objects.filter(pk=saved['id'], ranch_id=ranch_id).first()
        if row:
            cutoffs.extend((row.ended_at, row.withdrawal_due_at))
            if row.shared_sections != saved['sections'] and row.updated_at >= auth.issued_at:
                cutoffs.append(row.updated_at)
                from apps.auditing.models import Auditoria
                cutoffs.append(Auditoria.objects.filter(resource_type='Afiliacion', resource_id=row.pk,
                    recorded_at__gte=auth.issued_at, action__in=('CHANGE_PERMISSIONS', 'WITHDRAW')
                    ).order_by('recorded_at').values_list('recorded_at', flat=True).first())
        elif require_history:
            raise PermissionDenied()
    saved_affiliations = [item['id'] for item in snapshot.get('affiliations', [])]
    # An offline grant through a direct ranch link may not include affiliation
    # rows in its scope snapshot, but an affiliation active at issuance still
    # bounds historical delivery when it ends or its withdrawal takes effect.
    unsnapshotted_affiliations = Afiliacion.objects.filter(
        ranch_id=ranch_id, active_from__lte=auth.issued_at,
    ).filter(Q(ended_at__isnull=True) | Q(ended_at__gte=auth.issued_at)).exclude(pk__in=saved_affiliations)
    for row in unsnapshotted_affiliations:
        cutoffs.extend((row.ended_at, row.withdrawal_due_at))
    if any(saved['profile'] in ('PRIVATE_VET', 'ASSOCIATION_VET', 'EVALUATOR_TECH') for saved in snapshot.get('links', [])):
        from apps.accounts.credentials import ProfessionalAccreditation
        credentials = ProfessionalAccreditation.objects.filter(pk__in=snapshot.get('accreditations', []),
            user_id=auth.user_id, ranch_id=ranch_id, valid_from__lte=auth.issued_at)
        ends = []
        for cred in credentials:
            if not cred.active and cred.updated_at < auth.issued_at and require_history and not cred.valid_until:
                continue
            retired = cred.updated_at if not cred.active and cred.updated_at >= auth.issued_at else None
            ends.append(min(filter(None, (cred.valid_until, retired, auth.expires_at))))
        if ends:
            cutoffs.append(max(ends))
        elif require_history:
            raise PermissionDenied('No se conserva la acreditación profesional al capturar.')
    return min(value for value in cutoffs if value is not None)


def check_historical_cutoffs(auth, ranch_id, interval):
    if interval:
        lower, upper = interval
        if upper < auth.issued_at or lower >= historical_cutoff(auth, ranch_id):
            raise PermissionDenied('La captura ocurrió fuera del período autorizado.')


def crosses_permission_cutoff(auth, ranch_id, interval):
    if interval is None:
        return False
    lower, upper = interval
    cutoff = historical_cutoff(auth, ranch_id)
    return lower < cutoff <= upper


def affiliation_permission_changed(auth, ranch_id, now):
    snapshot = auth.context_snapshot.get(str(ranch_id), {})
    for saved in snapshot.get('affiliations', []):
        row = Afiliacion.objects.filter(pk=saved['id'], ranch_id=ranch_id).first()
        if (row is None or row.status not in ('ACTIVE', 'WITHDRAWAL_PENDING')
                or row.shared_sections != saved['sections']
                or (row.withdrawal_due_at is not None and now >= row.withdrawal_due_at)):
            return True
    # Direct ranch links do not necessarily snapshot the institution's
    # affiliation, though its withdrawal still changes birth review rules.
    return Afiliacion.objects.filter(ranch_id=ranch_id, status='ENDED',
        active_from__lte=auth.issued_at, ended_at__gte=auth.issued_at).exists()


def may_apply(auth, ranch_id, interval, access, now, context=None):
    if (interval is None or not access.allowed or auth.revoked_at is not None
            or auth.session.status != 'ACTIVE' or auth.session.revoked_at is not None or now >= auth.expires_at):
        return False
    lower, upper = interval
    if context is None or declared_clock_skew_exceeds_tolerance(auth, context):
        return False
    if upper - lower > timedelta(minutes=10):
        return False
    if lower < auth.issued_at or upper > now or upper >= min(auth.expires_at, auth.session.absolute_expires_at):
        return False
    snapshot = auth.context_snapshot.get(str(ranch_id), {})
    if not snapshot.get('links'):
        return False
    for saved in snapshot['links']:
        link = Vinculo.objects.filter(pk=saved['id'], user_id=auth.user_id, status='ACTIVE').first()
        if (link is None or link.access_revision != saved['revision'] or link.profile != saved['profile']
                or link.profile_version != saved.get('profile_version')
                or link.valid_from > lower
                or link.permissions != saved['permissions'] or (link.valid_until and upper >= link.valid_until)):
            return False
    for saved in snapshot.get('affiliations', []):
        row = Afiliacion.objects.filter(pk=saved['id'], status__in=('ACTIVE', 'WITHDRAWAL_PENDING')).first()
        if (row is None or row.shared_sections != saved['sections']
                or (row.withdrawal_due_at and (now >= row.withdrawal_due_at or upper >= row.withdrawal_due_at))):
            return False
    if affiliation_permission_changed(auth, ranch_id, now):
        return False
    return True


def validate_references(data, auth):
    """Validate scope using preserved history, without requiring current write rights."""
    from django.contrib.auth import get_user_model
    from apps.core.models import BirthReservation, ExternalAncestor, Gestacion
    from apps.health.models import HealthProduct
    from apps.storage.models import EvidenceFile

    ranch_id, day, payload = data['ranch_id'], data['fecha_efectiva'], data['payload']

    def animal_in_scope(animal_id):
        if data['kind'] == 'FINANCIAL_ENTRY_CREATE':
            from calendar import monthrange
            start, end = day.replace(day=1), day.replace(day=monthrange(day.year, day.month)[1])
            exists = EstanciaAnimal.objects.filter(animal_id=animal_id, ranch_id=ranch_id,
                entry_date__lte=end).exclude(status='ANNULLED').filter(
                    Q(exit_date__isnull=True) | Q(exit_date__gte=start)).exists()
            if not exists:
                raise NotFound()
            return
        if not EstanciaAnimal.objects.filter(animal_id=animal_id, ranch_id=ranch_id,
                entry_date__lte=day).exclude(status='ANNULLED').filter(
                    Q(exit_date__isnull=True) | Q(exit_date__gte=day)).exists():
            raise NotFound()

    from .inputs import RANCH_KINDS
    if data['resource_id'] and data['kind'] not in RANCH_KINDS:
        animal_in_scope(data['resource_id'])

    def member(public_id, field):
        user = get_user_model().objects.filter(public_id=public_id).first()
        if field == 'responsable_id' and user and user.pk == auth.user_id:
            return  # The server-issued grant proves this account's historical scope.
        links = Vinculo.objects.filter(user=user, ranch_id=ranch_id,
            scope_type='RANCH', valid_from__lte=auth.expires_at).filter(
                Q(valid_until__isnull=True) | Q(valid_until__gte=auth.issued_at))
        if field == 'propietario_id':
            links = links.filter(profile='OWNER')
        if user is None or not links.exists():
            raise ValidationError({field: 'La referencia no pertenece al ámbito autorizado.'})

    def walk(values):
        if isinstance(values, list):
            for item in values:
                walk(item)
        elif isinstance(values, dict):
            for field in ('responsable_id', 'propietario_id'):
                if values.get(field):
                    member(values[field], field)
            if values.get('animal_id'):
                animal_in_scope(values['animal_id'])
            for animal_id in values.get('animal_ids', []):
                animal_in_scope(animal_id)
            if values.get('corral_id'):
                from apps.animals.models import Corral
                if not Corral.objects.filter(pk=values['corral_id'], ranch_id=ranch_id).exists():
                    raise NotFound()
            if values.get('referencia_externa_id') and not ExternalAncestor.objects.filter(
                    pk=values['referencia_externa_id'], ranch_id=ranch_id).exists():
                raise NotFound()
            ids = values.get('evidence_ids', [])
            if len(set(ids)) != len(ids) or EvidenceFile.objects.filter(pk__in=ids, ranch_id=ranch_id).count() != len(ids):
                raise ValidationError({'evidence_ids': 'La evidencia no pertenece al ámbito autorizado.'})
            for value in values.values():
                if isinstance(value, (dict, list)):
                    walk(value)

    walk(payload)
    if payload.get('gestacion_id') and not Gestacion.objects.filter(pk=payload['gestacion_id'],
            ranch_id=ranch_id, mother_id=data['resource_id']).exists():
        raise NotFound()
    if payload.get('reservation_id') and not BirthReservation.objects.filter(pk=payload['reservation_id'],
            ranch_id=ranch_id, mother_id=data['resource_id'], holder_id=auth.user_id,
            device_id=auth.device_id).exists():
        raise NotFound()
    if data['kind'] in ('TREATMENT_CREATE', 'TREATMENT_BATCH_CREATE') and not HealthProduct.objects.filter(
            identity=payload['producto_id'], revision=payload['producto_version']).exists():
        raise ValidationError({'producto_id': 'No existe esa versión del producto.'})
