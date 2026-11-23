import re
import uuid
from decimal import Decimal

from django.conf import settings
from django.db import models
from django.db.models import F, Func, Q, Value
from django.core.exceptions import ValidationError
from django.db.models.functions import Cast, Length, Now, Trim, Upper
from django.db.models.lookups import Exact, GreaterThanOrEqual, LessThanOrEqual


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


class AuditoriaInmutable(Exception):
    """Intento de modificar o borrar un registro de auditoría (API-055, RNF-08).

    La bitácora solo admite altas. El modelo y su queryset lo rechazan antes de llegar a
    la base y, si alguien lo intenta por SQL, los disparadores de la migración
    ``core.0003_auditoria_inmutable`` también lo rechazan.
    """

    def __init__(self, operacion):
        super().__init__(
            f"La auditoría es inmutable: no se permite {operacion}. "
            "Un cambio o una reversión se registran como un evento nuevo que referencia al anterior."
        )
        self.operacion = operacion


# Formas publicadas (API-055, DOC-003 §1.7.18). Se repiten en las restricciones de la base.
AUDIT_SCOPE_REGEX = r"^(ranch|association|account):[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
AUDIT_ACTION_REGEX = r"^[A-Z][A-Z0-9_]{1,39}$"
AUDIT_RESOURCE_TYPE_REGEX = r"^[A-Z][A-Za-z0-9]{1,59}$"
AUDIT_SYSTEM_RULE_REGEX = r"^[a-z][a-z0-9_]{1,99}$"
# Acciones de alta: no tienen versión anterior y sí una versión resultante.
AUDIT_CREATION_ACTIONS = ("CREATE", "BIRTH_CREATED")
# Acciones que cambian un recurso existente: exigen versión anterior y resultante.
AUDIT_CHANGE_ACTIONS = (
    "UPDATE", "CORRECT", "ANNUL", "REVOKE", "CLOSE", "REOPEN", "CANCEL", "WITHDRAW", "CHANGE_PERMISSIONS",
    "PHONE_VERIFIED", "EMAIL_VERIFIED", "PHONE_VERIFICATION_REVOKED", "EMAIL_VERIFICATION_REVOKED",
)
# Acciones que, hechas por una persona, exigen Motivo de 10 a 1,000 caracteres
# (CONTRATOS_API §1.6.2 «Motivo» y las rutas que lo piden; REGLAS 3.4 y 7.2;
# DOC-003 §1.7.18 «Causa de altas ordinarias»). Toda compensación también lo exige.
AUDIT_REASON_REQUIRED_ACTIONS = (
    "CORRECT", "ANNUL", "RESOLVE", "REVOKE", "CLOSE", "REOPEN", "VALIDATE", "CANCEL", "WITHDRAW",
    "CHANGE_PERMISSIONS",
)
AUDIT_MIN_REASON = 10
AUDIT_MAX_REASON = 1000
# Tope de la forma de texto de ``changes`` en la base (el servicio aplica uno menor).
AUDIT_MAX_CHANGES_TEXT = 100_000
# Cada elemento de ``changes`` es {field, before, after} o {field, changed: true, redacted: "SENSITIVE"}.
AUDIT_CHANGES_SHAPE_PATH = (
    '$[*] ? (@.type() != "object" || !exists(@.field) || @.field.type() != "string" || '
    '!((exists(@.before) && exists(@.after) && !exists(@.changed) && !exists(@.redacted)) || '
    '(@.changed == true && @.redacted == "SENSITIVE" && !exists(@.before) && !exists(@.after))))'
)
# Red de seguridad: un campo con nombre inequívoco de secreto no puede llevar valores, ni arriba
# ni anidado (dentro de un objeto solo se admite el marcador {"redacted": "SENSITIVE"}). El criterio completo vive en core.audit.es_campo_sensible.
AUDIT_SECRET_NAME_REGEX = (
    "password|passwd|passphrase|contrase|api_?key|bearer|private_?key|secret_?key|client_?secret"
    "|access_?token|refresh_?token"
)
AUDIT_CHANGES_SECRET_PATH = (
    f'$[*] ? (exists(@.before) && (@.field like_regex "{AUDIT_SECRET_NAME_REGEX}" flag "i" || '
    f'exists(@.before.** ? (@.type() == "object").keyvalue() ? (@.key like_regex "{AUDIT_SECRET_NAME_REGEX}" flag "i" && !(@.value.redacted == "SENSITIVE"))) || '
    f'exists(@.after.** ? (@.type() == "object").keyvalue() ? (@.key like_regex "{AUDIT_SECRET_NAME_REGEX}" flag "i" && !(@.value.redacted == "SENSITIVE")))))'
)


def _jsonb_path_exists(path):
    return Func(
        F("changes"), Value(path, output_field=models.CharField()),
        function="jsonb_path_exists", template="%(function)s(%(expressions)s::jsonpath)",
        output_field=models.BooleanField(),
    )


class AuditoriaQuerySet(models.QuerySet):
    """Solo lectura. Ninguna vía del ORM escribe, modifica ni borra la bitácora.

    La única alta es ``core.audit.registrar_auditoria``, que inserta por su propia vía.
    Las variantes asíncronas (``acreate``, ``aupdate``…) llaman a estas y también fallan.
    """

    def create(self, **kwargs):
        raise AuditoriaInmutable("create(); usa core.audit.registrar_auditoria")

    def get_or_create(self, *args, **kwargs):
        raise AuditoriaInmutable("get_or_create(); usa core.audit.registrar_auditoria")

    def update_or_create(self, *args, **kwargs):
        raise AuditoriaInmutable("update_or_create()")

    def bulk_create(self, objs, *args, **kwargs):
        raise AuditoriaInmutable("bulk_create(); usa core.audit.registrar_auditoria")

    def bulk_update(self, objs, fields, batch_size=None):
        raise AuditoriaInmutable("bulk_update()")

    def update(self, **kwargs):
        raise AuditoriaInmutable("update() sobre el queryset")

    def _update(self, values):
        raise AuditoriaInmutable("actualización interna del queryset")

    def delete(self):
        raise AuditoriaInmutable("delete() sobre el queryset")

    def _raw_delete(self, using):
        raise AuditoriaInmutable("borrado directo del queryset")


class Auditoria(BaseRegistro):
    """Historial de negocio (RF-19, RNF-08, DOC-003 §1.7.18). Solo admite altas.

    Se escribe únicamente con ``core.audit.registrar_auditoria``, dentro del mismo bloque
    atómico que el hecho. Las restricciones de la base (abajo) y los disparadores de
    ``core.0003_auditoria_inmutable`` la protegen aunque se use SQL directo.

    ``resolution_id`` es una referencia lógica sin llave foránea: el modelo de
    resoluciones (RF-07/RF-19) aún no existe. Cuando exista, una migración propia podrá
    agregar la llave sin reescribir filas.

    La acción solo se restringe por su forma, no con una lista cerrada en la base: cada
    módulo publica acciones nuevas en ``core.audit.ACCIONES`` sin una migración por acción.
    """

    ACTOR_TYPE_CHOICES = (("USER", "Usuario"), ("SYSTEM", "Sistema"))

    scope = models.CharField(max_length=100)
    resource_type = models.CharField(max_length=100)
    resource_id = models.UUIDField()
    action = models.CharField(max_length=40)
    actor_type = models.CharField(max_length=20, choices=ACTOR_TYPE_CHOICES)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="acciones_auditoria")
    system_rule = models.CharField(max_length=100, blank=True, default="")
    responsable = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name="auditorias_responsable",
    )
    # Instante de registro central: lo fija la base (disparador de alta), nunca el cliente.
    recorded_at = models.DateTimeField(db_default=Now())
    before_version = models.PositiveIntegerField(null=True, blank=True)
    after_version = models.PositiveIntegerField(null=True, blank=True)
    changes = models.JSONField(default=list, blank=True)
    reason = models.CharField(max_length=1000, blank=True, default="")
    resolution_id = models.UUIDField(null=True, blank=True)
    effective_date = models.DateField(null=True, blank=True)
    effective_time = models.DateTimeField(null=True, blank=True)
    operation = models.ForeignKey(Operacion, on_delete=models.PROTECT, null=True, blank=True, related_name="auditorias")
    request_id = models.UUIDField(null=True, blank=True)
    compensates = models.ForeignKey(
        "self", on_delete=models.PROTECT, null=True, blank=True, related_name="compensaciones",
    )

    objects = AuditoriaQuerySet.as_manager()

    class Meta:
        # El administrador base de Django (_base_manager) también es de solo lectura.
        base_manager_name = "objects"
        indexes = [
            models.Index(fields=["resource_type", "resource_id", "recorded_at"], name="auditoria_recurso_idx"),
            models.Index(fields=["scope", "recorded_at"], name="auditoria_ambito_idx"),
        ]
        constraints = [
            models.CheckConstraint(
                condition=(
                    Q(actor_type="USER", actor__isnull=False, system_rule="")
                    | (Q(actor_type="SYSTEM", actor__isnull=True) & Q(system_rule__regex=AUDIT_SYSTEM_RULE_REGEX))
                ),
                name="auditoria_actor_coherente",
            ),
            models.CheckConstraint(
                # Comparaciones explícitas con IS NULL: en SQL «x = NULL» no es falso sino
                # desconocido, y una CHECK desconocida se acepta.
                condition=(
                    Q(created_by_type=F("actor_type"), created_by_rule=F("system_rule"))
                    & (Q(created_by__isnull=False, actor__isnull=False, created_by=F("actor"))
                       | Q(created_by__isnull=True, actor__isnull=True))
                    & (Q(updated_by__isnull=False, actor__isnull=False, updated_by=F("actor"))
                       | Q(updated_by__isnull=True, actor__isnull=True))
                ),
                name="auditoria_metadatos_coherentes",
            ),
            models.CheckConstraint(
                condition=(
                    (Q(before_version__isnull=True) | Q(before_version__gte=1))
                    & (Q(after_version__isnull=True) | Q(after_version__gte=1))
                    & (Q(before_version__isnull=True)
                       | Q(after_version__isnull=False, after_version__gt=F("before_version")))
                    & (~Q(action__in=AUDIT_CREATION_ACTIONS) | Q(before_version__isnull=True, after_version__isnull=False))
                    & (~Q(action__in=AUDIT_CHANGE_ACTIONS) | Q(before_version__isnull=False, after_version__isnull=False))
                ),
                name="auditoria_versiones_coherentes",
            ),
            models.CheckConstraint(condition=Q(action__regex=AUDIT_ACTION_REGEX), name="auditoria_accion_codigo"),
            models.CheckConstraint(condition=Q(scope__regex=AUDIT_SCOPE_REGEX), name="auditoria_ambito_tipado"),
            models.CheckConstraint(
                condition=Q(resource_type__regex=AUDIT_RESOURCE_TYPE_REGEX), name="auditoria_tipo_recurso",
            ),
            models.CheckConstraint(
                # Equivale a str.strip() para los espacios de [[:space:]]: TRIM de PostgreSQL solo
                # quita el carácter espacio y aceptaría tabuladores o saltos de línea.
                condition=~Q(reason__regex=r"^[[:space:]]|[[:space:]]$")
                & LessThanOrEqual(Length("reason"), AUDIT_MAX_REASON),
                name="auditoria_motivo_recortado",
            ),
            models.CheckConstraint(
                condition=(
                    Q(actor_type="SYSTEM")
                    | ~Q(action__in=AUDIT_REASON_REQUIRED_ACTIONS)
                    | GreaterThanOrEqual(Length("reason"), AUDIT_MIN_REASON)
                ),
                name="auditoria_motivo_requerido",
            ),
            models.CheckConstraint(
                condition=Q(compensates__isnull=True) | GreaterThanOrEqual(Length("reason"), AUDIT_MIN_REASON),
                name="auditoria_motivo_compensacion",
            ),
            models.CheckConstraint(
                condition=Exact(Func(F("changes"), function="jsonb_typeof", output_field=models.CharField()), "array"),
                name="auditoria_cambios_lista",
            ),
            models.CheckConstraint(
                condition=Exact(_jsonb_path_exists(AUDIT_CHANGES_SHAPE_PATH), False),
                name="auditoria_cambios_forma",
            ),
            models.CheckConstraint(
                condition=Exact(_jsonb_path_exists(AUDIT_CHANGES_SECRET_PATH), False),
                name="auditoria_cambios_sin_secretos",
            ),
            models.CheckConstraint(
                condition=LessThanOrEqual(Length(Cast("changes", models.TextField())), AUDIT_MAX_CHANGES_TEXT),
                name="auditoria_cambios_tamano",
            ),
            models.CheckConstraint(
                condition=Q(compensates__isnull=True) | ~Q(compensates=F("id")),
                name="auditoria_compensa_otro",
            ),
            models.CheckConstraint(condition=Q(version=1), name="auditoria_version_fija"),
            # Un reintento de la misma operación no produce otro evento de negocio (ADR-005).
            models.UniqueConstraint(
                fields=["operation", "resource_type", "resource_id", "action"],
                condition=Q(operation__isnull=False),
                name="uniq_auditoria_evento_por_operacion",
            ),
            # Un acto se compensa a lo sumo una vez (REGLAS 3.4; DOC-003 §1.7.17): revertir una
            # reversión compensa a la compensación, no otra vez al original.
            models.UniqueConstraint(
                fields=["compensates"], condition=Q(compensates__isnull=False),
                name="uniq_auditoria_compensacion_unica",
            ),
        ]

    def save(self, *args, **kwargs):
        raise AuditoriaInmutable("save(); usa core.audit.registrar_auditoria")

    def save_base(self, *args, **kwargs):
        raise AuditoriaInmutable("save_base()")

    def delete(self, *args, **kwargs):
        raise AuditoriaInmutable("delete() de un registro")
