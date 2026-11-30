"""Contact gate for the demonstration, independent of ownership and RBAC."""
from django.conf import settings


def needs_contact_verification(user):
    return (
        settings.CONTACT_VERIFICATION_REQUIRED
        and not user.phone_verified
        and not user.email_verified
    )
