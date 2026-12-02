"""Archivos de evidencia privada y sus vínculos tipados (API-020, ADR-006, DOC-003 §1.7.6).

``EvidenceFile`` es el «Archivo» del modelo de datos: su llave es el ``file_id`` que genera el
cliente antes del primer envío. ``EvidenceLink`` es el «VinculoEvidencia»: une un archivo
disponible con exactamente un destino tipado. Conocer un UUID no concede acceso: cada
consulta y cada enlace temporal se autorizan contra el registro respaldado.
"""
from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.base_models import BaseRegistro

SHA256_REGEX = r'^[0-9a-f]{64}$'
NUTRITION_PROFILE_REVIEW = 'NUTRITION_PROFILE_REVIEW'
NUTRITION_FORMULA_REVIEW = 'NUTRITION_FORMULA_REVIEW'


class EvidenceFile(BaseRegistro):
    """Bytes y metadatos de una evidencia. La clave del objeto es inmutable por ``file_id``.

    Estados (DOC-003 §1.7.16, diagrama «Carga de evidencia»): ``UPLOADING`` mientras la carga
    autorizada no tiene bytes confirmados y vínculo durable; ``AVAILABLE`` cuando ambos existen;
    ``REJECTED`` cuando el tipo, el contenido o la huella no se admiten. Un rechazo es
    terminal: otros bytes exigen otro ``file_id``. El disparador ``core_evidencefile_inmutable``
    (migración 0013) impide cambiar la identidad, la clave o un archivo ya resuelto.
    """

    class Status(models.TextChoices):
        UPLOADING = 'UPLOADING', 'En carga'
        AVAILABLE = 'AVAILABLE', 'Disponible'
        REJECTED = 'REJECTED', 'Rechazado'

    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    uploader = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    purpose = models.CharField(max_length=40)
    status = models.CharField(max_length=20, choices=Status.choices, default=Status.UPLOADING)
    # Tipo real detectado en los bytes; vacío si el contenido se rechazó antes de conocerlo.
    content_type = models.CharField(max_length=80, blank=True, default='')
    # Tamaño del objeto guardado cuando está disponible; antes, el de los bytes recibidos.
    size_bytes = models.PositiveIntegerField()
    input_size_bytes = models.PositiveIntegerField(default=0)
    # Huella de los bytes recibidos y huella del objeto almacenado: difieren porque el
    # servidor reescribe la imagen sin metadatos (ADR-006).
    input_sha256 = models.CharField(max_length=64)
    stored_sha256 = models.CharField(max_length=64, blank=True, default='')
    # Clave interna y versión del objeto en S3. Nunca salen en una respuesta.
    object_key = models.CharField(max_length=1000, unique=True)
    object_version = models.CharField(max_length=1024, blank=True, default='')
    # Huella de la identidad de la carga (archivo, registro, propósito, bytes): un reintento
    # debe coincidir para continuar la misma carga.
    upload_fingerprint = models.CharField(max_length=64, blank=True, default='')
    confirmed_at = models.DateTimeField(null=True, blank=True)
    rejection_reason = models.CharField(max_length=40, blank=True, default='')

    class Meta:
        app_label = 'core'
        constraints = [
            models.CheckConstraint(
                condition=Q(status__in=['UPLOADING', 'AVAILABLE', 'REJECTED']),
                name='evidencefile_estado_valido',
            ),
            models.CheckConstraint(
                condition=Q(input_sha256__regex=SHA256_REGEX)
                & (Q(stored_sha256='') | Q(stored_sha256__regex=SHA256_REGEX)),
                name='evidencefile_huellas_validas',
            ),
            models.CheckConstraint(
                condition=~Q(status='AVAILABLE') | (Q(confirmed_at__isnull=False) & ~Q(stored_sha256='')),
                name='evidencefile_disponible_confirmado',
            ),
            models.CheckConstraint(
                condition=(Q(status='REJECTED') & ~Q(rejection_reason=''))
                | (~Q(status='REJECTED') & Q(rejection_reason='')),
                name='evidencefile_rechazo_coherente',
            ),
            models.CheckConstraint(condition=~Q(object_key=''), name='evidencefile_clave_no_vacia'),
        ]


class EvidenceLink(BaseRegistro):
    """Uso de un archivo como evidencia de exactamente un registro (DOC-003 §1.7.10).

    Un archivo puede respaldar varios registros con varios vínculos; cada vínculo apunta a un
    solo destino con llave foránea real, nunca a un texto modelo+UUID. ``unlinked_at``,
    ``replaces_link`` y ``resolution_id`` conservan la sustitución de §1.7.6. Una sustitución
    directa enlaza la nueva fila a la anterior sin borrar el archivo ni atribuir una resolución.
    """

    file = models.ForeignKey(EvidenceFile, on_delete=models.PROTECT, related_name='links')
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT, related_name='evidence_links')
    purpose = models.CharField(max_length=40)
    animal = models.ForeignKey(
        'core.Animal', on_delete=models.PROTECT, null=True, blank=True, related_name='evidence_links',
    )
    birth = models.ForeignKey(
        'core.Parto', on_delete=models.PROTECT, null=True, blank=True, related_name='evidence_links',
    )
    profile_version = models.ForeignKey(
        'core.NutritionProfileVersion', on_delete=models.PROTECT, null=True, blank=True, related_name='evidence_links',
    )
    formula_version = models.ForeignKey(
        'core.FormulaVersion', on_delete=models.PROTECT, null=True, blank=True, related_name='evidence_links',
    )
    linked_at = models.DateTimeField()
    unlinked_at = models.DateTimeField(null=True, blank=True)
    replaces_link = models.ForeignKey(
        'self', on_delete=models.PROTECT, null=True, blank=True, related_name='replaced_by',
    )
    resolution_id = models.UUIDField(null=True, blank=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.CheckConstraint(
                condition=(Q(profile_version__isnull=True, formula_version__isnull=True)
                           & ~Q(purpose__in=(NUTRITION_PROFILE_REVIEW, NUTRITION_FORMULA_REVIEW))
                           & (Q(animal__isnull=False, birth__isnull=True) | Q(animal__isnull=True, birth__isnull=False)))
                | (Q(animal__isnull=True, birth__isnull=True, profile_version__isnull=False, formula_version__isnull=True,
                     purpose=NUTRITION_PROFILE_REVIEW))
                | (Q(animal__isnull=True, birth__isnull=True, profile_version__isnull=True, formula_version__isnull=False,
                     purpose=NUTRITION_FORMULA_REVIEW)),
                name='evidencelink_un_solo_destino',
            ),
            models.UniqueConstraint(
                fields=['file'], condition=Q(purpose__in=(NUTRITION_PROFILE_REVIEW, NUTRITION_FORMULA_REVIEW)),
                name='uniq_evidencelink_nutricion_archivo',
            ),
            models.UniqueConstraint(
                fields=['file', 'animal'], condition=Q(animal__isnull=False, unlinked_at__isnull=True),
                name='uniq_evidencelink_archivo_animal_activo',
            ),
            models.UniqueConstraint(
                fields=['file', 'birth'], condition=Q(birth__isnull=False, unlinked_at__isnull=True),
                name='uniq_evidencelink_archivo_parto_activo',
            ),
            models.CheckConstraint(
                condition=Q(replaces_link__isnull=True) | ~Q(replaces_link=models.F('id')),
                name='evidencelink_sustituye_otro',
            ),
        ]
