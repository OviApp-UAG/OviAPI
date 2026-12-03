import uuid
from datetime import timedelta

from django.conf import settings
from django.contrib.auth.models import AbstractUser, UserManager
from django.db import models
from django.db.models import Q
from django.db.models.functions import Lower


def opaque_username():
    """Nombre técnico interno: Django lo exige, pero no es dato de la persona."""
    return f'u_{uuid.uuid4().hex}'


class OviUserManager(UserManager):
    def _create_user(self, username, email, password, **extra_fields):
        return super()._create_user(username or opaque_username(), email, password, **extra_fields)

    def create_user(self, username=None, email=None, password=None, **extra_fields):
        return super().create_user(username, email, password, **extra_fields)


class User(AbstractUser):
    """Identidad permanente de una persona (RF-01, reglas 2.1 y 2.5).

    La API publica ``public_id``; la llave primaria interna no sale del servidor.
    ``username`` es un valor técnico opaco generado por el servidor: nadie lo
    elige ni inicia sesión con él en el producto.

    Teléfono y correo sin verificar son solo una declaración. La unicidad se
    exige únicamente entre contactos verificados (restricciones condicionales
    abajo). Así el registro nunca revela si un número o correo ya tiene cuenta y
    quien recibe un número reciclado puede registrarlo. Verificar un contacto
    solo afecta a la cuenta que lo verifica: si otra cuenta ya lo tiene
    verificado, lo conserva y la confirmación ordinaria no lo reasigna (el
    cambio de titular de un contacto es un procedimiento aparte, API-007).
    """

    STATUS_CHOICES = (
        ("ACTIVE", "Activa"),
        ("SUSPENDED", "Suspendida"),
        ("CLOSED", "Cerrada"),
    )

    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    nombre = models.CharField(max_length=120, blank=True, default="")
    phone = models.CharField(max_length=32, null=True, blank=True)
    status = models.CharField(max_length=20, choices=STATUS_CHOICES, default="ACTIVE")
    phone_verified = models.BooleanField(default=False)
    phone_verified_at = models.DateTimeField(null=True, blank=True)
    email_verified = models.BooleanField(default=False)
    email_verified_at = models.DateTimeField(null=True, blank=True)
    suspended_at = models.DateTimeField(null=True, blank=True)
    closed_at = models.DateTimeField(null=True, blank=True)
    privacy_notice_version = models.CharField(max_length=32, blank=True, default="")
    privacy_accepted_at = models.DateTimeField(null=True, blank=True)
    version = models.PositiveIntegerField(default=1)
    updated_at = models.DateTimeField(auto_now=True)

    objects = OviUserManager()

    class Meta(AbstractUser.Meta):
        constraints = [
            models.UniqueConstraint(
                fields=["phone"],
                condition=Q(phone_verified=True),
                name="uniq_verified_phone",
            ),
            models.UniqueConstraint(
                Lower("email"),
                condition=Q(email_verified=True),
                name="uniq_verified_email",
            ),
            models.CheckConstraint(
                condition=Q(phone_verified=False) | (Q(phone__isnull=False) & ~Q(phone="")),
                name="verified_phone_not_empty",
            ),
            models.CheckConstraint(
                condition=Q(email_verified=False) | ~Q(email=""),
                name="verified_email_not_empty",
            ),
            models.CheckConstraint(condition=Q(version__gte=1), name="user_version_positive"),
        ]

    @property
    def allows_protected_access(self):
        return self.is_active and self.status == "ACTIVE"

    def save(self, *args, **kwargs):
        if not self.username:
            self.username = opaque_username()
        super().save(*args, **kwargs)


class DesafioVerificacion(models.Model):
    """Desafío de un solo uso para comprobar la posesión de un contacto (regla 2.5).

    Nunca guarda el código ni el contacto en claro: ``code_hash`` es la huella
    HMAC del código ligada al id del desafío y ``destination_hash`` la huella
    HMAC del contacto canónico. Esta última sirve para el límite por destino,
    compartido entre todas las cuentas y orígenes, y para comprobar al
    confirmar que el contacto declarado no cambió.
    """

    CHANNEL_CHOICES = (("PHONE", "Teléfono"), ("EMAIL", "Correo"))
    STATUS_CHOICES = (
        ("PENDING", "Pendiente"),
        ("VERIFIED", "Verificado"),
        ("SUPERSEDED", "Sustituido"),
        ("LOCKED", "Bloqueado por intentos"),
        # Código correcto y gastado, sin marcar el contacto: otra cuenta lo
        # conserva verificado.
        ("WITHHELD", "Posesión probada, verificación retenida"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE, related_name="desafios_verificacion",
    )
    channel = models.CharField(max_length=10, choices=CHANNEL_CHOICES)
    destination_hash = models.CharField(max_length=64)
    code_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    attempts = models.PositiveSmallIntegerField(default=0)
    status = models.CharField(max_length=12, choices=STATUS_CHOICES, default="PENDING")
    verified_at = models.DateTimeField(null=True, blank=True)
    origin_hash = models.CharField(max_length=64)

    class Meta:
        indexes = [
            models.Index(fields=["user", "created_at"], name="desafio_user_created_idx"),
            models.Index(fields=["origin_hash", "created_at"], name="desafio_origin_created_idx"),
            models.Index(fields=["destination_hash", "created_at"], name="desafio_dest_created_idx"),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(expires_at__gt=models.F("created_at")), name="desafio_expires_after_created"),
            models.CheckConstraint(condition=Q(attempts__lte=5), name="desafio_max_attempts"),
            models.CheckConstraint(
                condition=~Q(code_hash="") & ~Q(origin_hash="") & ~Q(destination_hash=""),
                name="desafio_hashes_not_empty",
            ),
            models.UniqueConstraint(
                fields=["user", "channel"],
                condition=Q(status="PENDING"),
                name="uniq_pending_desafio_user_channel",
            ),
        ]


class RegistroOrigen(models.Model):
    """Alta de cuenta contada por origen para el límite de frecuencia del registro.

    Guarda solo la huella HMAC del origen, nunca la dirección IP en claro.
    """

    origin_hash = models.CharField(max_length=64)
    created_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["origin_hash", "created_at"], name="registro_origin_created_idx")]


class SesionDispositivo(models.Model):
    CLIENT_TYPES = (("WEB", "Web"), ("MOBILE", "Móvil"))
    STATUS_CHOICES = (("ACTIVE", "Activa"), ("REVOKED", "Revocada"), ("EXPIRED", "Vencida"))
    ABSOLUTE_TTL = timedelta(days=30)

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name="device_sessions")
    device_id = models.UUIDField()
    device_name = models.CharField(max_length=120, blank=True, default="")
    client_type = models.CharField(max_length=10, choices=CLIENT_TYPES)
    started_at = models.DateTimeField()
    absolute_expires_at = models.DateTimeField()
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default="ACTIVE")
    revoked_at = models.DateTimeField(null=True, blank=True)
    revocation_reason = models.CharField(max_length=64, blank=True, default="")
    last_user_activity_at = models.DateTimeField()
    reauthenticated_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        indexes = [models.Index(fields=["user", "status"], name="sesion_user_status_idx")]
        constraints = [
            models.CheckConstraint(
                condition=models.Q(absolute_expires_at__gt=models.F("started_at")),
                name="session_expiry_after_start",
            ),
        ]

    def save(self, *args, expires_no_later_than=None, **kwargs):
        if self._state.adding:
            self.absolute_expires_at = self.started_at + self.ABSOLUTE_TTL
            if expires_no_later_than is not None:
                self.absolute_expires_at = min(self.absolute_expires_at, expires_no_later_than)
        else:
            original = type(self).objects.only("started_at", "absolute_expires_at").get(pk=self.pk)
            if (self.started_at, self.absolute_expires_at) != (original.started_at, original.absolute_expires_at):
                raise ValueError("El inicio y vencimiento absoluto de una sesión son inmutables.")
        super().save(*args, **kwargs)


class TokenRenovacion(models.Model):
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    session = models.ForeignKey(SesionDispositivo, on_delete=models.CASCADE, related_name="refresh_tokens")
    jti = models.CharField(max_length=64, unique=True)
    issued_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    consumed_at = models.DateTimeField(null=True, blank=True)
    revoked_at = models.DateTimeField(null=True, blank=True)

    def save(self, *args, **kwargs):
        if self.expires_at > self.session.absolute_expires_at:
            raise ValueError("Un token de renovación no puede sobrevivir a su sesión.")
        super().save(*args, **kwargs)


class RegistroSeguridadSesion(models.Model):
    EVENT_CHOICES = (
        ("LOGIN_SUCCESS", "Inicio correcto"),
        ("LOGIN_FAILURE", "Inicio fallido"),
        ("REFRESH_ROTATED", "Renovación rotada"),
        ("REFRESH_REUSE_DETECTED", "Reutilización detectada"),
        ("SESSION_REVOKED", "Sesión revocada"),
        ("REAUTHENTICATED", "Reautenticación correcta"),
    )

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="session_security_events",
    )
    session = models.ForeignKey(
        SesionDispositivo, null=True, blank=True, on_delete=models.SET_NULL,
        related_name="security_events",
    )
    event = models.CharField(max_length=32, choices=EVENT_CHOICES)
    origin_fingerprint = models.CharField(max_length=64)
    created_at = models.DateTimeField()

    class Meta:
        indexes = [models.Index(fields=["user", "created_at"], name="session_event_user_time_idx")]


from .credentials import ProfessionalAccreditation
