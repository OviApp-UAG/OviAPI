import uuid

from django.conf import settings
from django.db import models
from django.db.models import F, Func, Q, Value
from django.db.models.functions import Cast, Length, Now
from django.db.models.lookups import Exact, GreaterThanOrEqual, LessThanOrEqual

from apps.core.base_models import BaseRegistro
from apps.synchronization.models import Operacion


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
# ni anidado (dentro de un objeto solo se admite el marcador {"redacted": "SENSITIVE"}). El criterio completo vive en apps.auditing.services.es_campo_sensible.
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

    La única alta es ``apps.auditing.services.registrar_auditoria``, que inserta por su propia vía.
    Las variantes asíncronas (``acreate``, ``aupdate``…) llaman a estas y también fallan.
    """

    def create(self, **kwargs):
        raise AuditoriaInmutable("create(); usa apps.auditing.services.registrar_auditoria")

    def get_or_create(self, *args, **kwargs):
        raise AuditoriaInmutable("get_or_create(); usa apps.auditing.services.registrar_auditoria")

    def update_or_create(self, *args, **kwargs):
        raise AuditoriaInmutable("update_or_create()")

    def bulk_create(self, objs, *args, **kwargs):
        raise AuditoriaInmutable("bulk_create(); usa apps.auditing.services.registrar_auditoria")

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

    Se escribe únicamente con ``apps.auditing.services.registrar_auditoria``, dentro del mismo bloque
    atómico que el hecho. Las restricciones de la base (abajo) y los disparadores de
    ``core.0003_auditoria_inmutable`` la protegen aunque se use SQL directo.

    ``resolution_id`` es una referencia lógica sin llave foránea: el modelo de
    resoluciones (RF-07/RF-19) aún no existe. Cuando exista, una migración propia podrá
    agregar la llave sin reescribir filas.

    La acción solo se restringe por su forma, no con una lista cerrada en la base: cada
    módulo publica acciones nuevas en ``apps.auditing.services.ACCIONES`` sin una migración por acción.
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
        app_label = 'core'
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
        raise AuditoriaInmutable("save(); usa apps.auditing.services.registrar_auditoria")

    def save_base(self, *args, **kwargs):
        raise AuditoriaInmutable("save_base()")

    def delete(self, *args, **kwargs):
        raise AuditoriaInmutable("delete() de un registro")


class RetentionSuppressionInmutable(Exception):
    pass


class RetentionSuppressionQuerySet(models.QuerySet):
    def update(self, **kwargs):
        raise RetentionSuppressionInmutable("La bitácora de supresiones es inmutable.")

    def delete(self):
        raise RetentionSuppressionInmutable("La bitácora de supresiones no admite borrado.")


class RetentionSuppression(models.Model):
    """Tombstone durable para que una restauración no recupere datos purgados."""

    CATEGORY_CHOICES = tuple((value, value.title()) for value in ("SECURITY", "EVIDENCE", "TEMPORARY"))
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    model_label = models.CharField(max_length=100)
    object_id = models.CharField(max_length=100)
    category = models.CharField(max_length=12, choices=CATEGORY_CHOICES)
    policy_key = models.CharField(max_length=100)
    suppressed_at = models.DateTimeField(db_default=Now())
    reason = models.CharField(max_length=200, default="retention_expired")
    objects = RetentionSuppressionQuerySet.as_manager()

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=["model_label", "object_id", "category"], name="uniq_retention_tombstone")]
        indexes = [models.Index(fields=["suppressed_at", "category"], name="retention_suppressed_idx")]

    def save(self, *args, **kwargs):
        if not self._state.adding:
            raise RetentionSuppressionInmutable("La bitácora de supresiones es inmutable.")
        return super().save(*args, **kwargs)

    def delete(self, *args, **kwargs):
        raise RetentionSuppressionInmutable("La bitácora de supresiones no admite borrado.")


class TemporaryArtifact(models.Model):
    """Referencia a paquetes/archivos temporales con vencimiento explícito."""

    KIND_CHOICES = tuple((value, value.title()) for value in ("IMPORT", "EXPORT", "OFFLINE_PACKAGE", "UPLOAD"))
    STATUS_CHOICES = tuple((value, value.title()) for value in ("ACTIVE", "EXPIRED"))
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    kind = models.CharField(max_length=20, choices=KIND_CHOICES)
    object_key = models.CharField(max_length=1000)
    expires_at = models.DateTimeField(db_index=True)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="ACTIVE")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'core'
