import re
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.core.exceptions import ValidationError
from django.db.models import Q
from django.db.models.functions import Trim, Upper

from apps.core.base_models import BaseRegistro
from apps.ranches.models import Ranch


FOLIO_PATTERN = re.compile(r"^[A-Za-z0-9_-]{1,20}$")


def validate_weight(value):
    if isinstance(value, bool):
        raise ValidationError({"value": "El peso debe ser un número decimal finito."})
    try:
        decimal_value = value if isinstance(value, Decimal) else Decimal(str(value))
    except (ArithmeticError, TypeError, ValueError):
        raise ValidationError({"value": "El peso debe ser un número decimal finito."})
    if not decimal_value.is_finite():
        raise ValidationError({"value": "El peso debe ser finito."})
    if decimal_value.as_tuple().exponent < -2:
        raise ValidationError({"value": "El peso admite máximo dos decimales."})
    if decimal_value < Decimal("0.01") or decimal_value > Decimal("9999.99"):
        raise ValidationError({"value": "El peso debe estar entre 0.01 y 9999.99 kg."})
    return decimal_value


def normalize_folio(value):
    if not isinstance(value, str):
        raise ValidationError("El folio debe ser texto.")
    folio = value.strip()
    if not folio:
        raise ValidationError("El folio no puede estar vacío.")
    if not FOLIO_PATTERN.fullmatch(folio):
        raise ValidationError("El folio solo admite caracteres alfanuméricos, guion y guion bajo.")
    return folio.upper()


class Animal(BaseRegistro):
    SEX_CHOICES = (("MALE", "Macho"), ("FEMALE", "Hembra"), ("UNKNOWN", "No determinado"))
    REGISTRY_STATUS_CHOICES = (
        ("COMPLETE", "Completa"),
        ("PROVISIONAL", "Provisional"),
        ("EVIDENCE_PENDING", "Pendiente de evidencia"),
        ("UNDER_REVIEW", "En revisión"),
        ("ANNULLED", "Anulada"),
    )

    sex = models.CharField(max_length=20, choices=SEX_CHOICES)
    breed_code = models.CharField(max_length=40)
    breed_catalog_version = models.CharField(max_length=20, default="1.0")
    color_code = models.CharField(max_length=40)
    color_catalog_version = models.CharField(max_length=20, default="1.0")
    registry_status = models.CharField(max_length=30, choices=REGISTRY_STATUS_CHOICES, default="PROVISIONAL")
    registered_at = models.DateTimeField()
    birth_date = models.DateField(null=True, blank=True)
    estimated_age_years = models.PositiveSmallIntegerField(null=True, blank=True)
    estimated_age_months = models.PositiveSmallIntegerField(null=True, blank=True)
    estimation_date = models.DateField(null=True, blank=True)
    breeder = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="bred_animals")
    observations = models.CharField(max_length=2000, blank=True, default="")
    evidence = models.ManyToManyField('core.EvidenceFile', blank=True)

    class Meta:
        app_label = 'core'


class Corral(BaseRegistro):
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="corrales")
    name = models.CharField(max_length=120)
    active = models.BooleanField(default=True)
    observations = models.CharField(max_length=1000, blank=True, default="")

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=["ranch", "name"], name="uniq_corral_name_ranch"),
            models.UniqueConstraint(fields=["id", "ranch"], name="uniq_corral_id_ranch"),
        ]


class EstanciaAnimal(BaseRegistro):
    STATUS_CHOICES = (("OPEN", "Abierta"), ("CLOSED", "Cerrada"), ("ANNULLED", "Anulada"))

    animal = models.ForeignKey(Animal, on_delete=models.PROTECT, related_name="estancias")
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="estancias")
    entry_date = models.DateField()
    entry_reason = models.CharField(max_length=40)
    custodian = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="estancias_custodiadas")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="OPEN")
    exit_date = models.DateField(null=True, blank=True)
    entry_lactation = models.CharField(max_length=30, null=True, blank=True)
    corral = models.ForeignKey(Corral, on_delete=models.PROTECT, null=True, blank=True, related_name="estancias")

    def clean(self):
        super().clean()
        if self.corral_id and self.ranch_id and self.corral.ranch_id != self.ranch_id:
            raise ValidationError({"corral": "El corral debe pertenecer al mismo rancho que la estancia."})

    def save(self, *args, **kwargs):
        self.full_clean(exclude=None, validate_unique=False)
        super().save(*args, **kwargs)

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=["id", "ranch"], name="uniq_stay_id_ranch"),
            models.UniqueConstraint(fields=["id", "animal"], name="uniq_stay_id_animal"),
            models.UniqueConstraint(
                fields=["animal"],
                condition=Q(status="OPEN"),
                name="uniq_open_stay_per_animal",
            ),
            models.CheckConstraint(
                condition=Q(exit_date__gte=models.F("entry_date")) | Q(exit_date__isnull=True),
                name="stay_exit_not_before_entry",
            ),
        ]


class FolioReservation(models.Model):
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT)
    folio_normalizado = models.CharField(max_length=20)

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=['ranch', 'folio_normalizado'], name='uniq_reserved_folio_per_ranch'),
        ]


class FolioEstancia(BaseRegistro):
    STATUS_CHOICES = (("EFFECTIVE", "Vigente"), ("RETIRED", "Retirado"), ("ANNULLED", "Anulado"))

    estancia = models.ForeignKey(EstanciaAnimal, on_delete=models.PROTECT, related_name="folios")
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="folios_estancia")
    folio = models.CharField(max_length=20)
    folio_normalizado = models.CharField(max_length=20)
    valid_from = models.DateTimeField()
    valid_until = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="EFFECTIVE")
    motivo = models.CharField(max_length=1000, blank=True, default="")

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(
                fields=["ranch", "folio_normalizado"],
                condition=~Q(status="ANNULLED"),
                name="uniq_folio_normalizado_ranch",
            ),
            models.UniqueConstraint(
                fields=["estancia"],
                condition=Q(status="EFFECTIVE"),
                name="uniq_effective_folio_per_stay",
            ),
            models.CheckConstraint(
                condition=~Q(folio="") & ~Q(folio_normalizado=""),
                name="folio_not_empty",
            ),
            models.CheckConstraint(
                condition=Q(folio__regex=r"^[A-Za-z0-9_-]{1,20}$")
                & Q(folio_normalizado=Upper(Trim("folio"))),
                name="folio_allowed_characters",
            ),
        ]

    def clean(self):
        super().clean()
        if not isinstance(self.folio, str):
            raise ValidationError({"folio": "El folio debe ser texto."})
        if self.estancia_id and self.ranch_id and self.estancia.ranch_id != self.ranch_id:
            raise ValidationError({"ranch": "El rancho debe coincidir con la estancia."})
        normalized = normalize_folio(self.folio)
        if self.folio_normalizado != normalized:
            raise ValidationError({"folio_normalizado": "No coincide con el folio normalizado."})

    def save(self, *args, **kwargs):
        if not isinstance(self.folio, str):
            raise ValidationError({"folio": "El folio debe ser texto."})
        self.folio = self.folio.strip()
        self.folio_normalizado = normalize_folio(self.folio)
        super().save(*args, **kwargs)


class Faltante(BaseRegistro):
    STATUS_CHOICES = (("PENDING", "Pendiente"), ("RESOLVED", "Resuelto"))

    animal = models.ForeignKey(Animal, on_delete=models.PROTECT, related_name="faltantes")
    field = models.CharField(max_length=100)
    motivo = models.CharField(max_length=1000)
    responsable = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="faltantes_asignados")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="PENDING")
    recorded_at = models.DateTimeField(auto_now_add=True)
    resolved_at = models.DateTimeField(null=True, blank=True)
    resolution_reason = models.CharField(max_length=1000, blank=True, default="")

    class Meta:
        app_label = 'core'


class IdentificadorAnimal(BaseRegistro):
    STATUS_CHOICES = (("ACTIVE", "Activo"), ("RETIRED", "Retirado"), ("ANNULLED", "Anulado"))
    VERIFICATION_CHOICES = (("DECLARED", "Declarada"), ("VERIFIED", "Verificada"))

    animal = models.ForeignKey(Animal, on_delete=models.PROTECT, related_name="identificadores")
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="identificadores_animales")
    tipo = models.CharField(max_length=40)
    valor = models.CharField(max_length=64)
    emisor = models.CharField(max_length=120, blank=True, default="")
    valid_from = models.DateTimeField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="ACTIVE")
    retired_at = models.DateTimeField(null=True, blank=True)
    # Declarada: capturada por el usuario. Verificada: confirmada por un revisor competente (5.1/5.2).
    verification_status = models.CharField(max_length=20, choices=VERIFICATION_CHOICES, default="DECLARED")
    verified_at = models.DateTimeField(null=True, blank=True)
    verified_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="identificadores_verificados",
    )

    class Meta:
        app_label = 'core'
        constraints = [
            # SINIIGA completo: único entre animales sin importar el emisor capturado (5.1).
            models.UniqueConstraint(
                fields=["valor"],
                condition=Q(status="ACTIVE", tipo="SINIIGA"),
                name="uniq_active_siniiga",
            ),
            models.UniqueConstraint(
                fields=["tipo", "valor", "emisor"],
                condition=Q(status="ACTIVE", tipo="OFFICIAL"),
                name="uniq_active_official_identifier",
            ),
            models.CheckConstraint(
                condition=(
                    Q(verification_status="DECLARED", verified_at__isnull=True, verified_by__isnull=True)
                    | Q(verification_status="VERIFIED", verified_at__isnull=False, verified_by__isnull=False)
                ),
                name="identifier_verification_consistent",
            ),

            models.UniqueConstraint(
                fields=["ranch", "tipo", "valor", "emisor"],
                condition=Q(status="ACTIVE", tipo__in=["TAG", "MANAGEMENT", "CHIP"]),
                name="uniq_active_management_identifier_ranch",
            ),
        ]


class Medicion(BaseRegistro):
    TYPE_CHOICES = (("WEIGHT", "Peso"), ("TESTICULAR_CIRCUMFERENCE", "Circunferencia testicular"))
    UNIT_CHOICES = (("kg", "Kilogramos"), ("cm", "Centímetros"))

    animal = models.ForeignKey(Animal, on_delete=models.PROTECT, related_name="mediciones")
    stay = models.ForeignKey(EstanciaAnimal, on_delete=models.PROTECT, related_name="mediciones")
    type = models.CharField(max_length=40, choices=TYPE_CHOICES)
    value = models.DecimalField(max_digits=6, decimal_places=2)
    unit = models.CharField(max_length=10, choices=UNIT_CHOICES)
    effective_date = models.DateField()
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="mediciones_responsables")

    class Meta:
        app_label = 'core'
        constraints = [
            models.CheckConstraint(condition=Q(value__gte=Decimal("0.01")) & Q(value__lte=Decimal("9999.99")), name="measurement_weight_range"),
        ]

    def clean(self):
        super().clean()
        validate_weight(self.value)
        if self.stay_id and self.animal_id and self.stay.animal_id != self.animal_id:
            raise ValidationError({"animal": "El animal debe coincidir con la estancia."})
