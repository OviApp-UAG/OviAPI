"""Adaptadores comunes: ámbito resuelto, operaciones durables y campos HTTP estrictos."""
from datetime import datetime, time
from datetime import date
from decimal import Decimal
import re
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotAuthenticated, NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import PermissionCode, evaluate_access
from apps.accounts.credentials import DatabaseAccreditationReader
from apps.accounts.sensitive_action_policy import Scope, ScopeKind
from apps.accounts.serializers import StrictSerializer, UUID4Field
from apps.animals.models import Animal, EstanciaAnimal
from apps.core.exceptions import StateConflict
from apps.ranches.models import Ranch, Vinculo
from apps.ranches.services import operation_replay, confirm_operation, audit_snapshot, lock_ranch, metadata
from apps.ranches.views import RanchAPIView
from apps.ranches.serializers import OperationId


def require_access(actor, ranch_id, permission, *, section=None, professional=False, institutional_association_id=None):
    current = get_user_model().objects.filter(pk=actor.pk).values('is_active', 'status').first()
    if current is None or not current['is_active'] or current['status'] != 'ACTIVE':
        raise NotAuthenticated()
    scope = Scope(ScopeKind.RANCH, ranch_id)
    decision = evaluate_access(actor, scope, permission, section=section, accreditation_reader=DatabaseAccreditationReader(),
        institutional_association_id=institutional_association_id)
    if not decision.allowed:
        if decision.http_status == 404:
            raise NotFound()
        if decision.http_status == 401:
            raise NotAuthenticated()
        if decision.http_status == 409:
            raise StateConflict()
        raise PermissionDenied()
    if professional and not DatabaseAccreditationReader().is_verified(actor, scope):
        raise PermissionDenied()
    return decision


def ranch_today(ranch):
    return timezone.now().astimezone(ZoneInfo(ranch.timezone)).date()


def actor_stay(actor, ranch_id, animal_id, permission, *, on=None, lock=False, section='IDENTIFICATION'):
    require_access(actor, ranch_id, permission, section=section)
    query = EstanciaAnimal.objects.select_related('animal', 'ranch').filter(
        ranch_id=ranch_id, animal_id=animal_id,
    ).exclude(status='ANNULLED')
    if on is not None:
        query = query.filter(entry_date__lte=on).filter(Q(exit_date__isnull=True) | Q(exit_date__gte=on))
    stay = query.order_by('-entry_date', '-created_at').first()
    if stay is None:
        raise NotFound()
    if lock:
        # Mismo orden en escrituras y reservas: rancho/vínculos, después animal.
        lock_ranch(ranch_id)
        Animal.objects.select_for_update().get(pk=animal_id)
        require_access(actor, ranch_id, permission, section=section)
        stay.refresh_from_db()
        from apps.animals.identities import canonical_id
        if canonical_id(stay.animal_id) != stay.animal_id:
            raise StateConflict()
    return stay


def require_responsible(ranch_id, public_id):
    now = timezone.now()
    user = get_user_model().objects.filter(public_id=public_id, is_active=True, status='ACTIVE').first()
    if user is None or not Vinculo.objects.filter(user=user, ranch_id=ranch_id, status='ACTIVE', valid_from__lte=now).filter(
        Q(valid_until__isnull=True) | Q(valid_until__gt=now),
    ).exists():
        raise ValidationError({'responsable_id': 'El responsable no pertenece al ámbito.'})
    return user


def session_device(request):
    """La identidad de dispositivo viene de una sesión autenticada, nunca de un header libre."""
    device = getattr(request.auth, 'device_id', None)
    if device is not None:
        return UUID(str(device))
    if not hasattr(request, 'session') or not request.session.session_key:
        raise NotAuthenticated()
    key = 'ovi_device_id'
    if key not in request.session:
        request.session[key] = str(uuid4())
    return UUID(request.session[key])


def write_operation(actor, ranch_id, permission, values, kind, target, request_id, create, *, section=None):
    """Autoriza otra vez bajo locks y confirma resultado/auditoría en la misma TX."""
    with transaction.atomic():
        require_access(actor, ranch_id, permission, section=section)
        fingerprint, replay = operation_replay(actor, kind, values, target, ranch_id=ranch_id)
        ranch = lock_ranch(ranch_id)
        require_access(actor, ranch_id, permission, section=section)
        if replay is not None:
            return replay
        created = create(ranch)
        resource, result = created[:2]
        audit = created[2] if len(created) == 3 else {}
        result = json_data(result)
        operation = confirm_operation(actor, ranch, kind, values, fingerprint, resource, result)
        if not audit.get('skip'):
            audit_snapshot(audit.get('resource', resource), audit.get('action', 'CREATE'), actor, ranch, operation, request_id,
                           audit.get('after', result), before=audit.get('before'), motivo=values.get('motivo', ''))
        return result


def json_data(value):
    if isinstance(value, dict):
        return {key: json_data(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [json_data(item) for item in value]
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def evidence_for(ranch_id, ids, purposes):
    from apps.storage.models import EvidenceFile
    if len(set(ids)) != len(ids):
        raise ValidationError({'evidence_ids': 'No repitas evidencias.'})
    files = list(EvidenceFile.objects.filter(pk__in=ids, ranch_id=ranch_id, status='AVAILABLE', purpose__in=purposes))
    if len(files) != len(ids):
        raise ValidationError({'evidence_ids': 'La evidencia no está disponible o no corresponde al ámbito/propósito.'})
    return files


class StrictDate(serializers.DateField):
    def to_internal_value(self, value):
        if not isinstance(value, str) or re.fullmatch(r'[0-9]{4}-[0-9]{2}-[0-9]{2}', value) is None:
            # El mensaje de DRF interpola el formato; sin él, un número o lista daba 500 en vez de 400.
            self.fail('invalid', format='YYYY-MM-DD')
        return super().to_internal_value(value)


class TimeWithZoneField(serializers.CharField):
    def to_internal_value(self, value):
        if not isinstance(value, str) or re.fullmatch(r'(?:[01][0-9]|2[0-3]):[0-5][0-9]:[0-5][0-9](?:\.[0-9]{1,6})?(?:Z|[+-](?:[01][0-9]|2[0-3]):[0-5][0-9])', value) is None:
            self.fail('invalid')
        try:
            time.fromisoformat(value)
        except ValueError:
            self.fail('invalid')
        return value


def effective_time(day, value):
    return datetime.combine(day, time.fromisoformat(value)) if value is not None else None


class StrictNumber(serializers.DecimalField):
    def __init__(self, *args, **kwargs):
        for key in ('min_value', 'max_value'):
            if key in kwargs:
                kwargs[key] = Decimal(str(kwargs[key]))
        super().__init__(*args, **kwargs)
    def to_internal_value(self, value):
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            self.fail('invalid')
        return super().to_internal_value(value)


class PositiveInteger(serializers.IntegerField):
    def __init__(self, **kwargs):
        kwargs.setdefault('max_value', 2147483647)
        super().__init__(**kwargs)
    def to_internal_value(self, value):
        if type(value) is not int:
            self.fail('invalid')
        return super().to_internal_value(value)


def query_positive_integer(value):
    if not isinstance(value, str) or len(value) > 10 or not value.isascii() or not value.isdigit() or not 1 <= int(value) <= 2147483647:
        raise ValidationError('Se requiere un entero positivo dentro del rango permitido.')
    return int(value)


class Command(StrictSerializer):
    operation_id = OperationId()


class DomainAPIView(RanchAPIView):
    def finalize_response(self, request, response, *args, **kwargs):
        # An offline operation already received for review is a durable replay,
        # not a new successful online write. Keep its HTTP/result semantics.
        from apps.synchronization.idempotency import PendingReplay, public_receipt, delivery_status
        if isinstance(getattr(response, 'data', None), PendingReplay):
            operation = response.data.operation
            receipt = public_receipt(operation, request.user, getattr(request, 'acting_session', None))
            response.status_code = delivery_status(operation)
            if 'error' in receipt:
                from apps.core.responses import request_id_for
                response.data = {'success': False, 'error': receipt['error'],
                    'meta': {'request_id': request_id_for(request), 'receipt': receipt}}
                response._ovi_normalized_error = True
            else:
                response.data = {'success': True, 'data': receipt, 'meta': {'receipt': receipt}}
        return super().finalize_response(request, response, *args, **kwargs)

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        for key, values in request.query_params.lists():
            if len(values) != 1 or key not in {*self.filters, 'page', 'page_size', 'ordering'} or not values[0]:
                raise ValidationError({'query': 'Parámetro repetido, vacío o desconocido.'})
            if key in self.filters:
                self.filters[key](values[0])

    def list_page(self, rows):
        from apps.core.pagination import StrictPageNumberPagination
        paginator = StrictPageNumberPagination()
        ordering = self.request.query_params.get('ordering', '-created_at')
        field = self.ordering.get(ordering.lstrip('-'), 'created_at')
        rows = sorted(rows, key=lambda row: str(row.get('id', '')))
        present = [row for row in rows if row.get(field) is not None]
        present.sort(key=lambda row: str(row[field]), reverse=ordering.startswith('-'))
        rows = present + [row for row in rows if row.get(field) is None]
        page = paginator.paginate_queryset(rows, self.request, view=self)
        return paginator.get_paginated_response(page)


def domain_error(exc):
    """Convierte validaciones puras sin exponer mensajes internos."""
    raise ValidationError({detail.get('field') or 'non_field_errors': [detail.get('message', 'Dato inválido.')]
                           for detail in getattr(exc, 'details', [])} or {'non_field_errors': 'Revisa los datos.'}) from exc
