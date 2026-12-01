import hashlib
import json
import unicodedata

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.base_models import BaseRegistro


RANCH_LOCATION_FIELDS = ('name', 'country', 'state', 'municipality', 'locality')


def ranch_match_key(*parts):
    canonical = [' '.join(unicodedata.normalize('NFKC', value).casefold().split()) for value in parts]
    return hashlib.sha256(json.dumps(canonical, ensure_ascii=False).encode()).hexdigest()


class Ranch(BaseRegistro):
    name = models.CharField(max_length=120)
    country = models.CharField(max_length=100)
    state = models.CharField(max_length=120)
    municipality = models.CharField(max_length=120)
    locality = models.CharField(max_length=120)
    descriptive_location = models.CharField(max_length=1000)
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
    location_match_key = models.CharField(max_length=64, default='', db_index=True, editable=False)
    upp_match_key = models.CharField(max_length=64, default='', db_index=True, editable=False)

    def save(self, *args, **kwargs):
        fields = kwargs.get('update_fields')
        match_fields = set()
        if fields is None or set(fields).intersection(RANCH_LOCATION_FIELDS):
            self.location_match_key = ranch_match_key(*(getattr(self, name) for name in RANCH_LOCATION_FIELDS))
            match_fields.add('location_match_key')
        if fields is None or 'upp' in fields:
            self.upp_match_key = ranch_match_key(self.upp) if self.upp.strip() else ''
            match_fields.add('upp_match_key')
        if fields is not None and match_fields:
            kwargs['update_fields'] = set(fields) | match_fields
        return super().save(*args, **kwargs)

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
    delegated_ranches = models.ManyToManyField('core.Ranch', blank=True, related_name='institutional_assignments')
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


class RanchOwnerInvitation(BaseRegistro):
    class Status(models.TextChoices):
        PENDING = 'PENDING', 'Pendiente'
        ACCEPTED = 'ACCEPTED', 'Aceptada'
        REJECTED = 'REJECTED', 'Rechazada'
        CANCELLED = 'CANCELLED', 'Cancelada'
        EXPIRED = 'EXPIRED', 'Caducada'

    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name='owner_invitations')
    phone = models.CharField(max_length=16)
    permissions = models.JSONField(default=list)
    status = models.CharField(max_length=10, choices=Status, default=Status.PENDING)
    profile = models.CharField(max_length=40, default='OWNER')
    profile_version = models.CharField(max_length=20, default='1.0')
    accepted_link = models.ForeignKey(Vinculo, null=True, blank=True, on_delete=models.PROTECT)
    expires_at = models.DateTimeField()
    invited_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='sent_ranch_owner_invitations',
    )
    recipient = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, related_name='ranch_owner_invitations',
    )
    accepted_at = models.DateTimeField(null=True)
    cancelled_at = models.DateTimeField(null=True)

    class Meta:
        app_label = 'core'
        indexes = [
            models.Index(fields=['ranch', 'phone', 'status', 'expires_at'], name='owner_invite_ranch_phone'),
            models.Index(fields=['phone', 'status', 'expires_at'], name='owner_invite_inbox'),
        ]
