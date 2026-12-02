from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.animals.models import Animal
from apps.core.base_models import BaseRegistro
from apps.ranches.models import Ranch


class Gestacion(BaseRegistro):
    STATUS_CHOICES = (
        ("NO_DIAGNOSIS", "Sin diagnóstico"),
        ("EXPOSED", "Expuesta"),
        ("CONFIRMED", "Confirmada"),
        ("ENDED_BY_BIRTH", "Finalizada por parto"),
        ("ENDED_BY_LOSS", "Finalizada por pérdida"),
    )

    mother = models.ForeignKey(Animal, on_delete=models.PROTECT, related_name="gestaciones")
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="gestaciones")
    status = models.CharField(max_length=30, choices=STATUS_CHOICES, default="NO_DIAGNOSIS")
    cohort_id = models.UUIDField(null=True, blank=True, db_index=True)
    breeding_event = models.ForeignKey("EventoReproductivo", on_delete=models.PROTECT, null=True, blank=True, related_name="gestaciones_emparejadas")
    diagnosis_event = models.ForeignKey("EventoReproductivo", on_delete=models.PROTECT, null=True, blank=True, related_name="gestaciones_diagnosticadas")
    father_reference = models.CharField(max_length=120, blank=True, default="")
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=["id", "mother", "ranch"], name="uniq_gestacion_id_mother_ranch"),
        ]


class EventoReproductivo(BaseRegistro):
    TYPE_CHOICES = (
        ("BREEDING", "Empadre"),
        ("DIAGNOSIS", "Diagnóstico"),
        ("PREGNANCY_LOSS", "Pérdida gestacional"),
    )

    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="eventos_reproductivos")
    type = models.CharField(max_length=30, choices=TYPE_CHOICES)
    effective_date = models.DateField()
    effective_time = models.DateTimeField(null=True, blank=True)
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="eventos_reproductivos")
    data = models.JSONField(default=dict)

    class Meta:
        app_label = 'core'


class Parto(BaseRegistro):
    REGISTRATION_KIND_CHOICES = (("CURRENT", "Actual"), ("HISTORICAL", "Histórico"))
    STATUS_CHOICES = (("CONFIRMED", "Confirmado"), ("UNDER_REVIEW", "En revisión"), ("ANNULLED", "Anulado"))

    mother = models.ForeignKey(Animal, on_delete=models.PROTECT, related_name="partos")
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="partos")
    effective_date = models.DateField()
    effective_time = models.DateTimeField(null=True, blank=True)
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="partos_responsables")
    registration_kind = models.CharField(max_length=20, choices=REGISTRATION_KIND_CHOICES, default="CURRENT")
    captured_at = models.DateTimeField(null=True, blank=True)
    historical_reason = models.CharField(max_length=1000, blank=True, default="")
    no_pregnancy_reason = models.CharField(max_length=1000, blank=True, default="")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="CONFIRMED")
    pregnancy = models.ForeignKey(Gestacion, on_delete=models.PROTECT, null=True, blank=True, related_name="partos")

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(
                fields=["pregnancy"],
                condition=Q(status="CONFIRMED", pregnancy__isnull=False),
                name="uniq_confirmed_birth_per_pregnancy",
            ),
        ]


class CriaParto(BaseRegistro):
    CONDITION_CHOICES = (("LIVE", "Nacido vivo"), ("STILLBORN", "Mortinato"))

    birth = models.ForeignKey(Parto, on_delete=models.PROTECT, related_name="crias")
    animal = models.ForeignKey(Animal, on_delete=models.PROTECT, related_name="nacimiento")
    client_ref = models.UUIDField()
    birth_condition = models.CharField(max_length=20, choices=CONDITION_CHOICES)

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=["birth", "animal"], name="uniq_animal_per_birth"),
            models.UniqueConstraint(fields=["birth", "client_ref"], name="uniq_client_ref_per_birth"),
            models.UniqueConstraint(fields=["animal"], name="uniq_animal_effective_birth"),
        ]
