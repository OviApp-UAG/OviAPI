from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.base_models import BaseRegistro


class Ranch(BaseRegistro):
    name = models.CharField(max_length=120)
    country = models.CharField(max_length=100)
    state = models.CharField(max_length=100)
    municipality = models.CharField(max_length=100)
    locality = models.CharField(max_length=100)
    descriptive_location = models.CharField(max_length=500)
    timezone = models.CharField(max_length=64, default="America/Mexico_City")
    official_owner = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        related_name="owned_ranches",
    )
    upp = models.CharField(max_length=100, blank=True, default="")
    address = models.CharField(max_length=500, blank=True, default="")
    latitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)
    longitude = models.DecimalField(max_digits=9, decimal_places=6, null=True, blank=True)

    class Meta:
        app_label = 'core'


class Vinculo(BaseRegistro):
    SCOPE_CHOICES = (("RANCH", "Rancho"), ("ASSOCIATION", "Asociación"))
    STATUS_CHOICES = (("ACTIVE", "Activo"), ("REVOKED", "Revocado"))

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="vinculos")
    scope_type = models.CharField(max_length=20, choices=SCOPE_CHOICES)
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, null=True, blank=True, related_name="vinculos")
    association = models.ForeignKey("core.Association", on_delete=models.PROTECT, null=True, blank=True, related_name="vinculos")
    profile = models.CharField(max_length=40)
    permissions = models.JSONField(default=list)
    profile_version = models.CharField(max_length=20, default="1.0")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="ACTIVE")
    valid_from = models.DateTimeField()
    valid_until = models.DateTimeField(null=True, blank=True)
    revocation_reason = models.CharField(max_length=1000, blank=True, default="")
    access_revision = models.PositiveIntegerField(default=1)
    principal = models.BooleanField(default=False)

    class Meta:
        app_label = 'core'
        constraints = [
            models.CheckConstraint(
                condition=((Q(scope_type="RANCH") & Q(ranch__isnull=False) & Q(association__isnull=True))
                           | (Q(scope_type="ASSOCIATION") & Q(association__isnull=False) & Q(ranch__isnull=True))),
                name="vinculo_scope_exclusive",
            ),
            models.UniqueConstraint(
                fields=["user", "ranch"],
                condition=Q(status="ACTIVE", ranch__isnull=False),
                name="uniq_active_vinculo_user_ranch",
            ),
            models.UniqueConstraint(
                fields=["user", "association"],
                condition=Q(status="ACTIVE", association__isnull=False),
                name="uniq_active_vinculo_user_association",
            ),
        ]
