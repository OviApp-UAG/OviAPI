"""Políticas de conservación de negocio, seguridad, evidencia y temporales.

La auditoría de negocio es inmutable y nunca se incluye en las políticas de purga.
Las supresiones conservan solo la identidad técnica necesaria para reconciliar un
respaldo; no copian el dato eliminado.
"""

from dataclasses import dataclass
from datetime import timedelta

from django.apps import apps
from django.db import transaction
from django.db.models.deletion import ProtectedError
from django.utils import timezone
from django.core.files.storage import default_storage

from .models import RetentionSuppression


BUSINESS = "BUSINESS"
SECURITY = "SECURITY"
EVIDENCE = "EVIDENCE"
TEMPORARY = "TEMPORARY"


@dataclass(frozen=True)
class RetentionPolicy:
    key: str
    category: str
    model_label: str
    date_field: str
    age: timedelta
    statuses: tuple[str, ...] = ()
    never_delete: bool = False


# Security records are available for 180 days. Unconfirmed evidence is an
# orphan until linked; linked/confirmed evidence follows the business fact.
# Birth reservations are short lived temporary records (30 seconds).
RETENTION_POLICIES = (
    RetentionPolicy("business.audit", BUSINESS, "core.Auditoria", "recorded_at", timedelta(0), never_delete=True),
    RetentionPolicy("security.challenges", SECURITY, "accounts.DesafioVerificacion", "expires_at", timedelta(0)),
    RetentionPolicy("security.refresh_tokens", SECURITY, "accounts.TokenRenovacion", "expires_at", timedelta(days=180)),
    RetentionPolicy("security.events", SECURITY, "accounts.RegistroSeguridadSesion", "created_at", timedelta(days=180)),
    RetentionPolicy("security.sessions", SECURITY, "accounts.SesionDispositivo", "absolute_expires_at", timedelta(days=180), ("REVOKED", "EXPIRED")),
    # Legacy pending rows only; API-020's UPLOADING bytes use its 24-hour maintenance.
    RetentionPolicy("evidence.pending", EVIDENCE, "core.EvidenceFile", "created_at", timedelta(days=7), ("PENDING",)),
    RetentionPolicy("temporary.birth_reservations", TEMPORARY, "core.BirthReservation", "expires_at", timedelta(0), ("EXPIRED", "RELEASED")),
    RetentionPolicy("temporary.artifacts", TEMPORARY, "core.TemporaryArtifact", "expires_at", timedelta(0)),
)


def _expired_queryset(policy, now):
    model = apps.get_model(policy.model_label)
    query = {f"{policy.date_field}__lt": now - policy.age}
    rows = model.objects.filter(**query)
    if policy.statuses:
        rows = rows.filter(status__in=policy.statuses)
    if policy.category == EVIDENCE:
        # An evidence object can only be purged while pending and unlinked.
        for relation in model._meta.related_objects:
            if relation.many_to_many or relation.one_to_many or relation.one_to_one:
                rows = rows.filter(**{f"{relation.name}__isnull": True})
    return model, rows.distinct()


@transaction.atomic
def apply_retention(*, now=None):
    """Purge expired records and commit each deletion with its tombstone."""
    now = now or timezone.now()
    summary = {category: 0 for category in (BUSINESS, SECURITY, EVIDENCE, TEMPORARY)}
    for policy in RETENTION_POLICIES:
        if policy.never_delete:
            continue
        model, rows = _expired_queryset(policy, now)
        for object_id in list(rows.values_list('pk', flat=True)):
            try:
                with transaction.atomic():
                    record = model.objects.select_for_update().filter(pk=object_id).first()
                    _, current = _expired_queryset(policy, now)
                    if record is None or not current.filter(pk=object_id).exists():
                        continue
                    if policy.model_label == 'core.TemporaryArtifact':
                        default_storage.delete(record.object_key)
                    RetentionSuppression.objects.get_or_create(
                        model_label=policy.model_label, object_id=str(object_id), category=policy.category,
                        defaults={'policy_key': policy.key})
                    deleted, _ = record.delete()
                    summary[policy.category] += deleted
            except ProtectedError:
                # Keep the surrogate required by business history; the savepoint
                # also removes its tentative tombstone, so no deletion is claimed.
                continue
    return summary


@transaction.atomic
def reapply_suppressions(*, backup_cutoff=None):
    """Repeat tombstoned deletions after restoring an older backup, idempotently."""
    tombstones = RetentionSuppression.objects.all().order_by("suppressed_at", "id")
    if backup_cutoff is not None:
        tombstones = tombstones.filter(suppressed_at__gt=backup_cutoff)
    counts = {category: 0 for category in (SECURITY, EVIDENCE, TEMPORARY)}
    for tombstone in tombstones.iterator():
        if tombstone.category == BUSINESS:
            continue
        try:
            model = apps.get_model(tombstone.model_label)
        except (LookupError, ValueError):
            continue
        if tombstone.model_label == 'core.TemporaryArtifact':
            for key in model.objects.filter(pk=tombstone.object_id).values_list('object_key', flat=True):
                default_storage.delete(key)
        deleted, _ = model.objects.filter(pk=tombstone.object_id).delete()
        counts[tombstone.category] += deleted
    return counts
