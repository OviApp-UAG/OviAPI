"""Temporary WEB access to the specific administrator from the synthetic seed."""

from hashlib import sha256
from hmac import compare_digest
import re

from django.conf import settings
from django.db import connection, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime
from rest_framework.exceptions import NotFound

from apps.ranches.models import Vinculo

from . import services
from .models import RegistroSeguridadSesion, SesionDispositivo, User


def _deadline():
    if (not settings.DEMO_QR_DATABASE or settings.DEMO_QR_DATABASE != connection.settings_dict['NAME']
            or not re.fullmatch(r'[0-9a-f]{64}', settings.DEMO_QR_SHA256)):
        raise NotFound()
    try:
        expires = parse_datetime(settings.DEMO_QR_EXPIRES_AT)
    except ValueError:
        raise NotFound() from None
    if expires is None or timezone.is_naive(expires):
        raise NotFound()
    return expires


@transaction.atomic
def redeem_demo_access(*, code, device_id, origin):
    expires = _deadline()
    origin = services.origin_fingerprint(f'demo-qr:{origin}')
    services._advisory_lock('login-failure-origin', origin)
    current = services.now()
    failures = RegistroSeguridadSesion.objects.filter(event='LOGIN_FAILURE', origin_fingerprint=origin)
    services._check_window(failures, limit=services.LOGIN_FAILURE_LIMIT,
                           window=services.LOGIN_FAILURE_WINDOW, current=current)
    digest = sha256(code.encode('ascii')).hexdigest()
    if expires <= current or not compare_digest(digest, settings.DEMO_QR_SHA256):
        services._security_event(event='LOGIN_FAILURE', origin_fingerprint_value=origin, created_at=current)
        return None

    user = User.objects.select_for_update().filter(
        email='mariana.salcedo@example.test', phone='+12025550100', email_verified=True, phone_verified=True,
        is_active=True, status='ACTIVE', is_staff=False, is_superuser=False,
    ).first()
    if user is None or user.groups.exists() or user.user_permissions.exists():
        return None
    links = Vinculo.objects.filter(user=user, status='ACTIVE', valid_from__lte=current).filter(
        Q(valid_until__isnull=True) | Q(valid_until__gt=current),
    )
    allowed = links.filter(scope_type='ASSOCIATION', profile='ASSOCIATION_ADMIN',
                           association__status='ACTIVE', association__created_by=user,
                           association__created_by_rule='seed_demo_integral')
    if not allowed.exists() or links.exclude(pk__in=allowed).exists():
        return None

    session = SesionDispositivo(user=user, device_id=device_id, device_name='QR de la demostración',
                                client_type='WEB', started_at=current, last_user_activity_at=current)
    session.save(expires_no_later_than=expires)
    access, refresh, _ = services._issue_session_tokens(session, current)
    services._security_event(event='LOGIN_SUCCESS', origin_fingerprint_value=origin, user=user,
                             session=session, created_at=current)
    return session, access, refresh
