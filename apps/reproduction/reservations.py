"""Reserva central con exclusión PostgreSQL y consumo dentro del parto."""
from datetime import timedelta
from django.db import transaction
from django.utils import timezone
from rest_framework.exceptions import NotFound, ValidationError
from apps.accounts.access_policy import PermissionCode
from apps.animals.models import Animal
from apps.core.domain import actor_stay, metadata, ranch_today
from apps.core.exceptions import StateConflict
from .reservation_models import BirthReservation


def representation(reservation):
    return {'id': str(reservation.pk), 'madre_id': str(reservation.mother_id),
            'expires_at': reservation.expires_at, 'heartbeat_seconds': 10,
            'status': reservation.status}


@transaction.atomic
def reserve(actor, ranch_id, mother_id, device_id):
    stay = actor_stay(actor, ranch_id, mother_id, PermissionCode.BIRTH_CAPTURE, lock=True, section='BIRTHS')
    today = ranch_today(stay.ranch)
    if (stay.animal.sex != 'FEMALE' or stay.status != 'OPEN'
            or stay.animal.registry_status in ('ANNULLED', 'UNDER_REVIEW')
            or stay.animal.facts.filter(kind__in=['DEATH', 'EXIT'], annulled=False, effective_date__lte=today).exists()):
        raise StateConflict()
    now = timezone.now()
    BirthReservation.objects.filter(mother_id=mother_id, status='ACTIVE', expires_at__lte=now).update(status='EXPIRED')
    existing = BirthReservation.objects.filter(mother_id=mother_id, status='ACTIVE').first()
    if existing is not None:
        if existing.holder_id != actor.pk or existing.device_id != device_id or existing.ranch_id != ranch_id:
            raise StateConflict()
        existing.heartbeat_at, existing.expires_at = now, now + timedelta(seconds=30)
        existing.save(update_fields=['heartbeat_at', 'expires_at', 'updated_at'])
        return representation(existing)
    reservation = BirthReservation.objects.create(
        **metadata(actor), mother_id=mother_id, ranch_id=ranch_id, holder=actor,
        device_id=device_id, heartbeat_at=now, expires_at=now + timedelta(seconds=30),
    )
    return representation(reservation)


def _owned(actor, ranch_id, mother_id, reservation_id, device_id):
    # Las búsquedas arbitrarias no revelan quién tiene reservada una madre ajena.
    row = BirthReservation.objects.select_for_update().filter(
        pk=reservation_id, mother_id=mother_id, ranch_id=ranch_id, holder=actor, device_id=device_id,
    ).first()
    if row is None:
        raise NotFound()
    return row


@transaction.atomic
def heartbeat(actor, ranch_id, mother_id, reservation_id, device_id):
    actor_stay(actor, ranch_id, mother_id, PermissionCode.BIRTH_CAPTURE, lock=True, section='BIRTHS')
    reservation = _owned(actor, ranch_id, mother_id, reservation_id, device_id)
    now = timezone.now()
    if reservation.status != 'ACTIVE' or reservation.expires_at <= now:
        raise StateConflict()
    reservation.heartbeat_at, reservation.expires_at = now, now + timedelta(seconds=30)
    reservation.save(update_fields=['heartbeat_at', 'expires_at', 'updated_at'])
    return representation(reservation)


@transaction.atomic
def release(actor, ranch_id, mother_id, reservation_id, device_id):
    actor_stay(actor, ranch_id, mother_id, PermissionCode.BIRTH_CAPTURE, lock=True, section='BIRTHS')
    reservation = _owned(actor, ranch_id, mother_id, reservation_id, device_id)
    if reservation.status == 'ACTIVE':
        reservation.status = 'RELEASED'
        reservation.save(update_fields=['status', 'updated_at'])


def consume_for_birth(actor, ranch_id, mother_id, reservation_id, device_id):
    """Se llama con la madre ya bloqueada, dentro de create_birth_atomic."""
    if not transaction.get_connection().in_atomic_block:
        raise RuntimeError('El consumo de reserva requiere la transacción del parto.')
    if reservation_id is None:
        return
    reservation = _owned(actor, ranch_id, mother_id, reservation_id, device_id)
    if reservation.status != 'ACTIVE' or reservation.expires_at <= timezone.now():
        raise StateConflict()
    reservation.status = 'CONSUMED'
    reservation.save(update_fields=['status', 'updated_at'])
