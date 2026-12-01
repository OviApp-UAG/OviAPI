import uuid

from django.conf import settings
from django.db import models
from django.utils import timezone


class PrivacyTreatmentQuerySet(models.QuerySet):
    def update(self, **kwargs):
        if set(kwargs) - {'reapplied_count', 'last_reapplied_at'}:
            raise ValueError('La disposición de privacidad es inmutable.')
        return super().update(**kwargs)

    def delete(self):
        raise ValueError('La disposición de privacidad es inmutable.')

    def bulk_update(self, objs, fields, batch_size=None):
        if set(fields) - {'reapplied_count', 'last_reapplied_at'}:
            raise ValueError('La disposición de privacidad es inmutable.')
        return super().bulk_update(objs, fields, batch_size)


class PrivacyRequest(models.Model):
    TYPES = [(value, value.title()) for value in (
        'ACCESS', 'RECTIFICATION', 'CANCELLATION', 'OPPOSITION', 'DISSOCIATION',
    )]
    STATUSES = [(value, value.title()) for value in ('IN_REVIEW', 'RESOLVED')]
    DECISIONS = [(value, value.title()) for value in ('APPROVED', 'PARTIALLY_APPROVED', 'REJECTED')]

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    folio = models.CharField(max_length=40, unique=True)
    requester = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='privacy_requests')
    operation_id = models.UUIDField(unique=True)
    request_fingerprint = models.CharField(max_length=64)
    request_type = models.CharField(max_length=20, choices=TYPES)
    motivo = models.CharField(max_length=1000)
    legal_exception = models.BooleanField(default=False)
    legal_exception_ref = models.CharField(max_length=500, blank=True, default='')
    contact_claim = models.CharField(max_length=254, blank=True, default='')
    contact_claim_verified = models.BooleanField(default=False)
    status = models.CharField(max_length=20, choices=STATUSES, default='IN_REVIEW')
    verification_digest = models.CharField(max_length=64)
    resolution_operation_id = models.UUIDField(null=True, blank=True, unique=True)
    resolution_fingerprint = models.CharField(max_length=64, blank=True, default='')
    decision = models.CharField(max_length=24, choices=DECISIONS, blank=True, default='')
    resolution_motivo = models.CharField(max_length=1000, blank=True, default='')
    resolution_data = models.JSONField(default=dict)
    verification_reference = models.CharField(max_length=500, blank=True, default='')
    submitted_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='submitted_privacy_requests')
    exception_validated = models.BooleanField(default=False)
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
        related_name='privacy_resolutions',
    )
    resolved_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(default=timezone.now, editable=False)
    version = models.PositiveIntegerField(default=1)

    class Meta:
        permissions = [('resolve_privacyrequest', 'Can resolve privacy requests')]
        indexes = [models.Index(fields=['requester', '-created_at'], name='privacy_owner_created_idx')]


class PrivacyTreatmentRecord(models.Model):
    """Immutable disposition identity; replay counters are the only mutable fields."""
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    privacy_request = models.OneToOneField(
        PrivacyRequest, on_delete=models.PROTECT, related_name='treatment_record', null=True,
    )
    # A restored database may predate the request itself. Keep its signed technical
    # disposition recoverable without reconstructing personal data or a fictitious request.
    recovery_data = models.JSONField(default=dict, editable=False)
    target_user_id = models.UUIDField(db_index=True)
    treatment_kind = models.CharField(max_length=32)
    applied_at = models.DateTimeField(default=timezone.now, editable=False)
    digest_sha256 = models.CharField(max_length=64, editable=False)
    reapplied_count = models.PositiveIntegerField(default=0)
    last_reapplied_at = models.DateTimeField(null=True, blank=True)

    objects = PrivacyTreatmentQuerySet.as_manager()

    def save(self, *args, **kwargs):
        if not self._state.adding:
            original = type(self).objects.get(pk=self.pk)
            immutable = ('privacy_request_id', 'recovery_data', 'target_user_id', 'treatment_kind', 'applied_at', 'digest_sha256')
            if any(getattr(original, name) != getattr(self, name) for name in immutable):
                raise ValueError('La disposición de privacidad es inmutable.')
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ValueError('La disposición de privacidad es inmutable.')
