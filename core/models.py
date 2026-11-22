import re
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import Q
from django.core.exceptions import ValidationError
from django.db.models.functions import Trim, Upper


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


class BaseRegistro(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="%(class)s_created",
    )
    created_by_type = models.CharField(
        max_length=6,
        choices=(("USER", "Usuario"), ("SYSTEM", "Sistema")),
        default="SYSTEM",
    )
    created_by_rule = models.CharField(max_length=100, blank=True, default="")
    version = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)
    updated_by = models.ForeignKey(
        settings.AUTH_USER_MODEL,
        on_delete=models.PROTECT,
        null=True,
        blank=True,
        related_name="%(class)s_updated",
    )

    class Meta:
        abstract = True


class Association(BaseRegistro):
    STATUS_CHOICES = (("ACTIVE", "Activa"), ("SUSPENDED", "Suspendida"), ("CLOSED", "Cerrada"))

    name = models.CharField(max_length=120)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="ACTIVE")
    description = models.CharField(max_length=1000, blank=True, default="")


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


class Vinculo(BaseRegistro):
    SCOPE_CHOICES = (("RANCH", "Rancho"), ("ASSOCIATION", "Asociación"))
    STATUS_CHOICES = (("ACTIVE", "Activo"), ("REVOKED", "Revocado"))

    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="vinculos")
    scope_type = models.CharField(max_length=20, choices=SCOPE_CHOICES)
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, null=True, blank=True, related_name="vinculos")
    association = models.ForeignKey(Association, on_delete=models.PROTECT, null=True, blank=True, related_name="vinculos")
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
        constraints = [
            models.UniqueConstraint(
                fields=["ranch"],
                condition=Q(status__in=["ACTIVE", "WITHDRAWAL_PENDING"]),
                name="uniq_active_afiliacion_ranch",
            ),
        ]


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


class Corral(BaseRegistro):
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="corrales")
    name = models.CharField(max_length=120)
    active = models.BooleanField(default=True)
    observations = models.CharField(max_length=1000, blank=True, default="")

    class Meta:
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
    corral = models.ForeignKey(Corral, on_delete=models.PROTECT, null=True, blank=True, related_name="estancias")

    def clean(self):
        super().clean()
        if self.corral_id and self.ranch_id and self.corral.ranch_id != self.ranch_id:
            raise ValidationError({"corral": "El corral debe pertenecer al mismo rancho que la estancia."})

    def save(self, *args, **kwargs):
        self.full_clean(exclude=None, validate_unique=False)
        super().save(*args, **kwargs)

    class Meta:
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


class IdentificadorAnimal(BaseRegistro):
    STATUS_CHOICES = (("ACTIVE", "Activo"), ("RETIRED", "Retirado"), ("ANNULLED", "Anulado"))

    animal = models.ForeignKey(Animal, on_delete=models.PROTECT, related_name="identificadores")
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="identificadores_animales")
    tipo = models.CharField(max_length=40)
    valor = models.CharField(max_length=64)
    emisor = models.CharField(max_length=120, blank=True, default="")
    valid_from = models.DateTimeField()
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="ACTIVE")
    retired_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(
                fields=["tipo", "valor", "emisor"],
                condition=Q(status="ACTIVE", tipo__in=["SINIIGA", "OFFICIAL"]),
                name="uniq_active_official_identifier",
            ),

            models.UniqueConstraint(
                fields=["ranch", "tipo", "valor", "emisor"],
                condition=Q(status="ACTIVE", tipo__in=["TAG", "MANAGEMENT", "CHIP"]),
                name="uniq_active_management_identifier_ranch",
            ),
        ]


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
    breeding_event = models.ForeignKey("EventoReproductivo", on_delete=models.PROTECT, null=True, blank=True, related_name="gestaciones_emparejadas")
    diagnosis_event = models.ForeignKey("EventoReproductivo", on_delete=models.PROTECT, null=True, blank=True, related_name="gestaciones_diagnosticadas")
    father_reference = models.CharField(max_length=120, blank=True, default="")
    ended_at = models.DateTimeField(null=True, blank=True)

    class Meta:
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


class Parto(BaseRegistro):
    REGISTRATION_KIND_CHOICES = (("CURRENT", "Actual"), ("HISTORICAL", "Histórico"))
    STATUS_CHOICES = (("CONFIRMED", "Confirmado"), ("UNDER_REVIEW", "En revisión"), ("ANNULLED", "Anulado"))

    mother = models.ForeignKey(Animal, on_delete=models.PROTECT, related_name="partos")
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="partos")
    effective_date = models.DateField()
    effective_time = models.DateTimeField(null=True, blank=True)
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="partos_responsables")
    registration_kind = models.CharField(max_length=20, choices=REGISTRATION_KIND_CHOICES, default="CURRENT")
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="CONFIRMED")
    pregnancy = models.ForeignKey(Gestacion, on_delete=models.PROTECT, null=True, blank=True, related_name="partos")

    class Meta:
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
        constraints = [
            models.UniqueConstraint(fields=["birth", "animal"], name="uniq_animal_per_birth"),
            models.UniqueConstraint(fields=["birth", "client_ref"], name="uniq_client_ref_per_birth"),
            models.UniqueConstraint(fields=["animal"], name="uniq_animal_effective_birth"),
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
        constraints = [
            models.CheckConstraint(condition=Q(value__gte=Decimal("0.01")) & Q(value__lte=Decimal("9999.99")), name="measurement_weight_range"),
        ]

    def clean(self):
        super().clean()
        validate_weight(self.value)
        if self.stay_id and self.animal_id and self.stay.animal_id != self.animal_id:
            raise ValidationError({"animal": "El animal debe coincidir con la estancia."})


class Operacion(BaseRegistro):
    STATUS_CHOICES = (
        ("RECEIVED", "Recibida"),
        ("CONFIRMED", "Confirmada"),
        ("CONFLICT", "Conflicto"),
        ("REJECTED", "Rechazada"),
    )

    operation_id = models.UUIDField()
    author = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="operaciones")
    device_id = models.UUIDField()
    ranch = models.ForeignKey(Ranch, on_delete=models.PROTECT, related_name="operaciones")
    kind = models.CharField(max_length=40)
    normalized_fingerprint = models.CharField(max_length=64)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="RECEIVED")
    received_at = models.DateTimeField()
    base_version = models.PositiveIntegerField(null=True, blank=True)
    resource_id = models.UUIDField(null=True, blank=True)
    resource_version = models.PositiveIntegerField(null=True, blank=True)
    safe_error = models.JSONField(null=True, blank=True)

    class Meta:
        constraints = [
            models.CheckConstraint(condition=~Q(normalized_fingerprint=""), name="operation_fingerprint_not_empty"),
            models.UniqueConstraint(fields=["author", "operation_id"], name="uniq_operation_author_operation_id"),
        ]


class Auditoria(BaseRegistro):
    ACTOR_TYPE_CHOICES = (("USER", "Usuario"), ("SYSTEM", "Sistema"))

    scope = models.CharField(max_length=100)
    resource_type = models.CharField(max_length=100)
    resource_id = models.UUIDField()
    action = models.CharField(max_length=40)
    actor_type = models.CharField(max_length=20, choices=ACTOR_TYPE_CHOICES)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="acciones_auditoria")
    recorded_at = models.DateTimeField()
    before_version = models.PositiveIntegerField(null=True, blank=True)
    after_version = models.PositiveIntegerField(null=True, blank=True)
    reason = models.CharField(max_length=1000, blank=True, default="")
    operation = models.ForeignKey(Operacion, on_delete=models.PROTECT, null=True, blank=True, related_name="auditorias")
