from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.base_models import BaseRegistro
from apps.ranches.models import Ranch


class Association(BaseRegistro):
    STATUS_CHOICES = (("ACTIVE", "Activa"), ("SUSPENDED", "Suspendida"), ("CLOSED", "Cerrada"))

    name = models.CharField(max_length=120)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="ACTIVE")
    description = models.CharField(max_length=1000, blank=True, default="")

    class Meta:
        app_label = 'core'


class Afiliacion(BaseRegistro):
    STATUS_CHOICES = (
        ("PENDING", "Pendiente"),
        ("ACTIVE", "Activa"),
        ("WITHDRAWAL_PENDING", "Salida pendiente"),
        ("ENDED", "Terminada"),
        ("REJECTED", "Rechazada"),
    )

    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="afiliaciones")
    association = models.ForeignKey(Association, on_delete=models.PROTECT, related_name="afiliaciones")
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="PENDING")
    shared_sections = models.JSONField(default=list)
    terms_version = models.CharField(max_length=20)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="afiliaciones_solicitadas")
    requested_at = models.DateTimeField()
    active_from = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(
                fields=["ranch"],
                condition=Q(status__in=["ACTIVE", "WITHDRAWAL_PENDING"]),
                name="uniq_active_afiliacion_ranch",
            ),
        ]
