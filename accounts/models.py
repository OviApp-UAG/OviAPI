from django.contrib.auth.models import AbstractUser
from django.db import models


class User(AbstractUser):
    """Usuario extensible; API-002 prepara identidad y estado mínimo del rancho."""

    STATUS_CHOICES = (
        ("ACTIVE", "Activa"),
        ("SUSPENDED", "Suspendida"),
        ("CLOSED", "Cerrada"),
    )

    phone = models.CharField(max_length=32, unique=True, null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="ACTIVE")
    phone_verified = models.BooleanField(default=False)
    phone_verified_at = models.DateTimeField(null=True, blank=True)
    email_verified = models.BooleanField(default=False)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    suspended_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)

    @property
    def allows_protected_access(self):
        """Django activation and the global account state must both allow access."""
        return self.is_active and self.status == "ACTIVE"
