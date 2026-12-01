"""Políticas de conservación de negocio, seguridad, evidencia y temporales.

La auditoría de negocio es inmutable y nunca se incluye en las políticas de purga.
Las supresiones conservan solo la identidad técnica necesaria para reconciliar un
respaldo; no copian el dato eliminado.
"""

from dataclasses import dataclass
from datetime import timedelta

from django.apps import apps
from django.db import transaction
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
    RetentionPolicy("security.sessions", SECURITY, "accounts.SesionDispositivo", "absolute_expires_at", timedelta(days=180), ("REVOKED", "EXPIRED")),
    RetentionPolicy("security.events", SECURITY, "accounts.RegistroSeguridadSesion", "created_at", timedelta(days=180)),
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
            if relation.many_to_many and relation.through._meta.auto_created:
                reverse = relation.field.related_query_name()
                rows = rows.filter(**{f"{reverse}__isnull": True})
    return model, rows.distinct()


@transaction.atomic
def apply_retention(*, now=None):
    """Apply registered non-business policies and write a tombstone before each purge."""
    now = now or timezone.now()
    summary = {category: 0 for category in (BUSINESS, SECURITY, EVIDENCE, TEMPORARY)}
    # Explicitly report BUSINESS as retained. There is deliberately no purge policy for it.
    for policy in RETENTION_POLICIES:
        if policy.never_delete:
            continue
        model, rows = _expired_queryset(policy, now)
        ids = list(rows.values_list("pk", flat=True))
        if not ids:
            continue
        for object_id in ids:
            if policy.model_label == "core.TemporaryArtifact":
                artifact = model.objects.get(pk=object_id)
                default_storage.delete(artifact.object_key)
            RetentionSuppression.objects.get_or_create(
                model_label=policy.model_label,
                object_id=str(object_id),
                category=policy.category,
                defaults={"policy_key": policy.key},
            )
        deleted, _ = model.objects.filter(pk__in=ids).delete()
        summary[policy.category] += deleted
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
        deleted, _ = model.objects.filter(pk=tombstone.object_id).delete()
        counts[tombstone.category] += deleted
    return counts
