from django.conf import settings
from django.db import models
from django.db.models import F, Q
from django.db.models.functions import Length
from django.db.models.lookups import GreaterThanOrEqual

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
    terms_version = models.CharField(max_length=32)
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="afiliaciones_solicitadas")
    requested_at = models.DateTimeField()
    active_from = models.DateTimeField(null=True, blank=True)
    ended_at = models.DateTimeField(null=True, blank=True)
    # API-013 (MODELO_DE_DATOS §1.7.3): instante en que un dueño pidió la baja y fin del
    # plazo de cinco días hábiles calculado en ese momento (REGLAS 2.4). Quién resolvió, cuándo
    # y con qué motivo viven en la Solicitud correspondiente, no se duplican aquí.
    withdrawal_requested_at = models.DateTimeField(null=True, blank=True)
    withdrawal_due_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(
                fields=["ranch"],
                condition=Q(status__in=["ACTIVE", "WITHDRAWAL_PENDING"]),
                name="uniq_active_afiliacion_ranch",
            ),
            # Una sola petición de alta en curso por rancho y asociación (REGLAS 2.4).
            models.UniqueConstraint(
                fields=["ranch", "association"],
                condition=Q(status="PENDING"),
                name="uniq_pending_afiliacion_ranch_association",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(status__in=["PENDING", "REJECTED"]) & Q(active_from__isnull=True))
                    | (Q(status="ACTIVE") & Q(active_from__isnull=False) & Q(withdrawal_requested_at__isnull=True)
                       & Q(ended_at__isnull=True))
                    | (Q(status="WITHDRAWAL_PENDING") & Q(active_from__isnull=False)
                       & Q(withdrawal_requested_at__isnull=False) & Q(withdrawal_due_at__isnull=False)
                       & Q(ended_at__isnull=True))
                    | (Q(status="ENDED") & Q(active_from__isnull=False) & Q(ended_at__isnull=False))
                ),
                name="afiliacion_fechas_coherentes",
            ),
            models.CheckConstraint(
                condition=Q(withdrawal_due_at__isnull=True) | Q(withdrawal_due_at__gt=F("withdrawal_requested_at")),
                name="afiliacion_plazo_posterior_a_solicitud",
            ),
        ]


class Solicitud(BaseRegistro):
    """Trámite institucional (MODELO_DE_DATOS §1.7.x «Solicitud y Resolucion», API-013).

    Subconjunto compatible de la Solicitud genérica: en esta entrega solo existen los tipos de
    afiliación (alta) y baja, cuyo objetivo es exactamente una ``Afiliacion``. La resolución
    (decisión, revisor, instante y motivo) se guarda en la misma fila porque una solicitud tiene
    a lo sumo una resolución definitiva y no se reabre; los tipos de corrección (API-025/026)
    agregarán su objetivo y, si lo necesitan, una tabla de resoluciones propia.
    """

    KIND_CHOICES = (("AFFILIATION", "Alta de afiliación"), ("WITHDRAWAL", "Baja de afiliación"))
    STATUS_CHOICES = (
        ("PENDING", "Pendiente"),
        ("APPROVED", "Aprobada"),
        ("REJECTED", "Rechazada"),
        ("CANCELLED", "Cancelada"),
    )
    DECISION_CHOICES = (("APPROVE", "Aprobar"), ("REJECT", "Rechazar"))

    kind = models.CharField(max_length=30, choices=KIND_CHOICES)
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="solicitudes")
    association = models.ForeignKey(Association, on_delete=models.PROTECT, related_name="solicitudes")
    afiliacion = models.ForeignKey(Afiliacion, on_delete=models.PROTECT, related_name="solicitudes")
    resource_version = models.PositiveIntegerField()
    proposed_changes = models.JSONField(default=list)
    motivo = models.CharField(max_length=1000, blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    requested_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="solicitudes_hechas")
    requested_at = models.DateTimeField()
    decision = models.CharField(max_length=20, choices=DECISION_CHOICES, blank=True, default="")
    resolved_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="solicitudes_resueltas",
    )
    # Regla de sistema que cerró el trámite cuando no lo resolvió una persona (vencimiento del
    # plazo, cierre por salida). Mismo catálogo que apps.auditing.services.REGLAS_SISTEMA.
    resolved_by_rule = models.CharField(max_length=100, blank=True, default="")
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_reason = models.CharField(max_length=1000, blank=True, default="")

    class Meta:
        app_label = 'core'
        indexes = [
            models.Index(fields=["association", "status", "created_at"], name="solicitud_asociacion_idx"),
        ]
        constraints = [
            # Cada afiliación tiene exactamente un trámite de alta y a lo sumo uno de baja.
            models.UniqueConstraint(fields=["afiliacion", "kind"], name="uniq_solicitud_tipo_por_afiliacion"),
            models.UniqueConstraint(
                fields=["ranch", "association"],
                condition=Q(kind="AFFILIATION", status="PENDING"),
                name="uniq_pending_alta_ranch_association",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(status="PENDING") & Q(resolved_at__isnull=True) & Q(resolved_by__isnull=True)
                     & Q(resolved_by_rule="") & Q(decision=""))
                    | (~Q(status="PENDING") & Q(resolved_at__isnull=False)
                       & (Q(resolved_by__isnull=False, resolved_by_rule="")
                          | Q(resolved_by__isnull=True) & ~Q(resolved_by_rule="")))
                ),
                name="solicitud_resolucion_coherente",
            ),
            models.CheckConstraint(
                condition=~Q(kind="WITHDRAWAL") | GreaterThanOrEqual(Length("motivo"), 10),
                name="solicitud_baja_con_motivo",
            ),
        ]


class ArchivoInmutable(Exception):
    """Intento de modificar o borrar el expediente congelado de una afiliación terminada."""

    def __init__(self, operacion):
        super().__init__(f"El expediente congelado es inmutable: no se permite {operacion}.")


class ArchivoAfiliacionQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise ArchivoInmutable("update()")

    def _update(self, values):
        raise ArchivoInmutable("actualización interna")

    def delete(self):
        raise ArchivoInmutable("delete()")

    def _raw_delete(self, using):
        raise ArchivoInmutable("borrado directo")

    def bulk_update(self, objs, fields, batch_size=None):
        raise ArchivoInmutable("bulk_update()")


class ArchivoAfiliacion(BaseRegistro):
    """Expediente congelado de una afiliación terminada (REGLAS 2.4 y 7.1, A-03/A-23).

    Se escribe una sola vez, en la misma transacción que pasa la afiliación a ENDED, con lo
    efectivamente compartido en ``snapshot_at`` (= ``ended_at``). No se modifica ni se borra:
    el modelo lo impide y los disparadores de ``core.0013_afiliaciones`` también. El plazo de
    conservación del archivo está pendiente de DOC-007; nada se elimina automáticamente.
    """

    afiliacion = models.OneToOneField(Afiliacion, on_delete=models.PROTECT, related_name="archivo")
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="archivos_afiliacion")
    association = models.ForeignKey(Association, on_delete=models.PROTECT, related_name="archivos_afiliacion")
    snapshot_at = models.DateTimeField()
    sections = models.JSONField(default=list)
    content = models.JSONField(default=dict)

    objects = ArchivoAfiliacionQuerySet.as_manager()

    class Meta:
        app_label = 'core'
        base_manager_name = "objects"
        constraints = [models.CheckConstraint(condition=Q(version=1), name="archivo_afiliacion_version_fija")]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise ArchivoInmutable("save() de un registro existente")
        super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise ArchivoInmutable("delete() de un registro")
