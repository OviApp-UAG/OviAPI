"""Historical intake checks. These do not grant access to business resources."""
from datetime import timedelta

from django.db.models import Q
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.core.models import Afiliacion, EstanciaAnimal, Vinculo


def snapshot_context(user, ranch_id, sections, now):
    live = Vinculo.objects.filter(user=user, status='ACTIVE', valid_from__lte=now).filter(
        Q(valid_until__isnull=True) | Q(valid_until__gt=now))
    direct = live.filter(scope_type='RANCH', ranch_id=ranch_id).first()
    links, affiliations = [], []
    if direct:
        links.append(direct)
    if direct is None or direct.profile == 'ASSOCIATION_VET':
        for link in live.filter(scope_type='ASSOCIATION').order_by('pk'):
            affiliation = Afiliacion.objects.filter(ranch_id=ranch_id, association_id=link.association_id,
                status__in=('ACTIVE', 'WITHDRAWAL_PENDING')).first()
            if affiliation:
                links.append(link)
                affiliations.append(affiliation)
                break
    return {'sections': list(sections),
        'links': [{'id': str(link.pk), 'revision': link.access_revision, 'profile_version': link.profile_version,
                   'profile': link.profile, 'permissions': link.permissions} for link in links],
        'affiliations': [{'id': str(row.pk), 'sections': row.shared_sections} for row in affiliations]}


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


def check_historical_cutoffs(auth, ranch_id, interval):
    cutoffs = [auth.expires_at, auth.revoked_at, auth.session.absolute_expires_at, auth.session.revoked_at]
    snapshot = auth.context_snapshot.get(str(ranch_id), {})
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
            continue  # Missing history can only be reviewed, never applied automatically.
        cutoffs.append(link.valid_until)
        changed = (link.access_revision != saved['revision'] or link.profile != saved['profile']
                   or link.permissions != saved['permissions'])
        if changed and link.updated_at >= auth.issued_at:
            cutoffs.append(link.updated_at)
    for saved in snapshot.get('affiliations', []):
        row = Afiliacion.objects.filter(pk=saved['id'], ranch_id=ranch_id).first()
        if row:
            cutoffs.append(row.ended_at)
            if row.shared_sections != saved['sections'] and row.updated_at >= auth.issued_at:
                cutoffs.append(row.updated_at)
    if interval:
        lower, upper = interval
        if upper < auth.issued_at or lower > min(value for value in cutoffs if value is not None):
            raise PermissionDenied('La captura ocurrió fuera del período autorizado.')


def may_apply(auth, ranch_id, interval, access, now):
    if (interval is None or not access.allowed or auth.revoked_at is not None
            or auth.session.status != 'ACTIVE' or auth.session.revoked_at is not None or now > auth.expires_at):
        return False
    lower, upper = interval
    if upper - lower > timedelta(minutes=10):
        return False
    if lower < auth.issued_at or upper > min(now, auth.expires_at, auth.session.absolute_expires_at):
        return False
    snapshot = auth.context_snapshot.get(str(ranch_id), {})
    if not snapshot.get('links'):
        return False
    for saved in snapshot['links']:
        link = Vinculo.objects.filter(pk=saved['id'], user_id=auth.user_id, status='ACTIVE').first()
        if (link is None or link.access_revision != saved['revision'] or link.profile != saved['profile']
                or link.profile_version != saved.get('profile_version')
                or link.valid_from > lower
                or link.permissions != saved['permissions'] or (link.valid_until and upper > link.valid_until)):
            return False
    for saved in snapshot.get('affiliations', []):
        row = Afiliacion.objects.filter(pk=saved['id'], status__in=('ACTIVE', 'WITHDRAWAL_PENDING')).first()
        if row is None or row.shared_sections != saved['sections']:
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
