"""Central MOBILE session fixture for tests of authenticated product endpoints."""
from uuid import uuid4

from .models import SesionDispositivo
from .services import SESSION_TTL, _issue_session_tokens, now


def authenticate_client(client, user):
    current = now()
    session = SesionDispositivo.objects.create(
        user=user, device_id=uuid4(), client_type='MOBILE', started_at=current,
        absolute_expires_at=current + SESSION_TTL, last_user_activity_at=current,
    )
    access, _, _ = _issue_session_tokens(session, current)
    client.credentials(HTTP_AUTHORIZATION=f'Bearer {access}')
    return session
