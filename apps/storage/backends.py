"""Almacén privado de evidencias, intercambiable por configuración (API-020, ADR-006).

``EVIDENCE_STORAGE_BACKEND`` elige la clase. Todas cumplen el mismo contrato:

- ``guardar`` nunca sobrescribe: si la clave ya tiene bytes lanza ``ObjetoYaExiste``.
- ``consultar`` devuelve tamaño, huella, huella de entrada y versión del objeto, o ``None``.
- ``enlace_temporal`` firma una lectura de **esa versión** con vigencia acotada.

Las credenciales de AWS solo existen en el servidor (cadena estándar de boto3: variables
de entorno del proceso o, mejor, el rol de la instancia). Este módulo nunca las registra ni
las devuelve. La clave del objeto solo sale del servidor dentro del enlace temporal, cuya
ruta la contiene por construcción; por eso no lleva el rancho ni datos del cliente.
"""
import base64
import binascii
import logging
from dataclasses import dataclass
from functools import lru_cache

from django.conf import settings
from django.utils.module_loading import import_string

logger = logging.getLogger(__name__)

#: Vigencia máxima de un enlace temporal (ADR-006, REGLAS 6.2): 5 minutos.
MAX_URL_TTL_SECONDS = 300


class AlmacenNoDisponible(Exception):
    """El almacén no pudo atender la operación. Es recuperable: la carga queda en curso."""


class ObjetoYaExiste(Exception):
    """La clave ya tiene bytes; no se sobrescriben."""


@dataclass(frozen=True)
class ObjetoAlmacenado:
    size_bytes: int
    sha256: str
    input_sha256: str
    version_id: str


class AlmacenEvidencias:
    def borrar(self, key, version_id):
        raise AlmacenNoDisponible('El almacén no permite mantenimiento.')

    def consultar(self, key):
        raise NotImplementedError

    def guardar(self, key, data, *, content_type, sha256, input_sha256):
        raise NotImplementedError

    def enlace_temporal(self, key, version_id, *, content_type, ttl_seconds):
        raise NotImplementedError


class AlmacenSinConfigurar(AlmacenEvidencias):
    """Predeterminado: sin bucket configurado no se aceptan ni se entregan evidencias (503)."""

    def consultar(self, key):
        raise AlmacenNoDisponible('sin almacén configurado')

    def guardar(self, key, data, *, content_type, sha256, input_sha256):
        raise AlmacenNoDisponible('sin almacén configurado')

    def enlace_temporal(self, key, version_id, *, content_type, ttl_seconds):
        raise AlmacenNoDisponible('sin almacén configurado')


def _b64_a_hex(valor):
    try:
        return binascii.hexlify(base64.b64decode(valor, validate=True)).decode()
    except (binascii.Error, ValueError, TypeError):
        return ''


class AlmacenS3(AlmacenEvidencias):
    def borrar(self, key, version_id):
        if not version_id:
            raise AlmacenNoDisponible('Falta versión para eliminar el objeto huérfano.')
        try:
            self.client.delete_object(Bucket=self.bucket, Key=key, VersionId=version_id)
        except Exception as exc:
            raise AlmacenNoDisponible('No se pudo eliminar el objeto huérfano.') from exc

    """Bucket S3 privado con versionado. Requiere ``EVIDENCE_S3_BUCKET``.

    - El objeto se escribe con ``If-None-Match: *``: S3 rechaza la escritura si la clave ya
      existe, así que dos envíos simultáneos no pueden sobrescribirse.
    - Se envía ``ChecksumSHA256``: S3 verifica los bytes al recibirlos y conserva la huella,
      que ``consultar`` lee después sin descargar el objeto.
    - El bucket debe tener versionado activo: sin ``VersionId`` no se puede fijar la versión
      en el enlace temporal y la carga no se confirma.
    - Permisos que necesita el rol: ``s3:PutObject``, ``s3:GetObject`` y
      ``s3:GetObjectVersion``. No necesita listar el bucket: solo se consulta una clave
      después de que la escritura condicional informó que ya existe.
    - El bloqueo de acceso público y la política del bucket son configuración de AWS, fuera
      de este código (ver README, «API-020», «Configuración»).
    """

    def __init__(self, client=None, bucket=None):
        self.bucket = bucket or settings.EVIDENCE_S3_BUCKET
        if not self.bucket:
            logger.error('Evidencias: AlmacenS3 sin EVIDENCE_S3_BUCKET; las rutas de archivos responden 503.')
            raise AlmacenNoDisponible('falta EVIDENCE_S3_BUCKET')
        if client is None and not settings.EVIDENCE_S3_REGION:
            # Sin región, la firma SigV4 se haría para otra región y el enlace no serviría.
            logger.error('Evidencias: AlmacenS3 sin EVIDENCE_S3_REGION; las rutas de archivos responden 503.')
            raise AlmacenNoDisponible('falta EVIDENCE_S3_REGION')
        self.client = client or _cliente_s3(
            settings.EVIDENCE_S3_REGION, settings.EVIDENCE_S3_ENDPOINT_URL,
        )

    @staticmethod
    def _codigo(exc):
        return str(getattr(exc, 'response', {}).get('Error', {}).get('Code', ''))

    def consultar(self, key):
        from botocore.exceptions import BotoCoreError, ClientError
        try:
            cabecera = self.client.head_object(Bucket=self.bucket, Key=key, ChecksumMode='ENABLED')
        except ClientError as exc:
            if self._codigo(exc) in ('404', 'NoSuchKey', 'NotFound'):
                return None
            logger.error('Evidencias: S3 rechazó la consulta de un objeto (%s).', self._codigo(exc))
            raise AlmacenNoDisponible('consulta rechazada') from exc
        except BotoCoreError as exc:
            logger.error('Evidencias: S3 no respondió a la consulta (%s).', type(exc).__name__)
            raise AlmacenNoDisponible('sin respuesta') from exc
        return ObjetoAlmacenado(
            size_bytes=int(cabecera.get('ContentLength', 0)),
            sha256=_b64_a_hex(cabecera.get('ChecksumSHA256', '')),
            input_sha256=cabecera.get('Metadata', {}).get('input-sha256', ''),
            version_id=_version(cabecera.get('VersionId')),
        )

    def guardar(self, key, data, *, content_type, sha256, input_sha256):
        from botocore.exceptions import BotoCoreError, ClientError
        try:
            respuesta = self.client.put_object(
                Bucket=self.bucket, Key=key, Body=data, ContentType=content_type,
                # Caché privada, sin almacenamiento compartido (ADR-006, «Consulta y acceso»).
                CacheControl='private',
                Metadata={'input-sha256': input_sha256},
                ChecksumSHA256=base64.b64encode(bytes.fromhex(sha256)).decode(),
                IfNoneMatch='*',
            )
        except ClientError as exc:
            if self._codigo(exc) in ('PreconditionFailed', 'ConditionalRequestConflict', '412'):
                raise ObjetoYaExiste() from exc
            logger.error('Evidencias: S3 rechazó la escritura de un objeto (%s).', self._codigo(exc))
            raise AlmacenNoDisponible('escritura rechazada') from exc
        except BotoCoreError as exc:
            logger.error('Evidencias: S3 no respondió a la escritura (%s).', type(exc).__name__)
            raise AlmacenNoDisponible('sin respuesta') from exc
        return ObjetoAlmacenado(
            size_bytes=len(data), sha256=sha256, input_sha256=input_sha256,
            version_id=_version(respuesta.get('VersionId')),
        )

    def enlace_temporal(self, key, version_id, *, content_type, ttl_seconds):
        from botocore.exceptions import BotoCoreError, ClientError
        if not version_id:
            raise AlmacenNoDisponible('objeto sin versión fijada')
        ttl = max(1, min(int(ttl_seconds), MAX_URL_TTL_SECONDS))
        try:
            return self.client.generate_presigned_url(
                'get_object',
                Params={
                    'Bucket': self.bucket, 'Key': key, 'VersionId': version_id,
                    'ResponseContentType': content_type,
                    'ResponseCacheControl': 'private',
                    **({'ResponseContentDisposition': 'attachment; filename="evidencia.pdf"'}
                       if content_type == 'application/pdf' else {}),
                },
                ExpiresIn=ttl, HttpMethod='GET',
            )
        except (BotoCoreError, ClientError) as exc:
            logger.error('Evidencias: no se pudo firmar un enlace temporal (%s).', type(exc).__name__)
            raise AlmacenNoDisponible('firma no disponible') from exc


def _version(valor):
    """S3 responde «null» (o nada) cuando el bucket no tiene versionado: no hay versión que fijar."""
    return '' if valor in (None, '', 'null') else str(valor)


@lru_cache(maxsize=4)
def _cliente_s3(region, endpoint_url):
    import boto3
    from botocore.config import Config

    return boto3.client(
        's3', region_name=region or None, endpoint_url=endpoint_url or None,
        config=Config(
            signature_version='s3v4', connect_timeout=5, read_timeout=30,
            retries={'max_attempts': 2, 'mode': 'standard'},
        ),
    )


def almacen():
    """Instancia del almacén configurado. Un error de configuración se trata como no disponible."""
    try:
        return import_string(settings.EVIDENCE_STORAGE_BACKEND)()
    except AlmacenNoDisponible:
        raise
    except Exception as exc:
        logger.error('Evidencias: no se pudo preparar el almacén configurado (%s).', type(exc).__name__)
        raise AlmacenNoDisponible('almacén mal configurado') from exc
