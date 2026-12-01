"""Rutas de archivos de DOC-002 §1.6.12: carga multipart, consulta y acceso temporal."""
import re

from rest_framework import serializers
from rest_framework.exceptions import APIException, ErrorDetail, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from apps.accounts.serializers import StrictCharField, StrictSerializer, UUID4Field
from apps.core.domain import DomainAPIView
from apps.core.exceptions import ServiceUnavailable
from apps.core.responses import request_id_for
from apps.ranches.serializers import OperationId

from . import services
from .backends import AlmacenNoDisponible
from .images import MAX_IMAGE_BYTES
from .documents import MAX_PDF_BYTES

#: Margen para los límites y encabezados del multipart sobre los bytes del archivo. Una
#: petición mayor se rechaza por su ``Content-Length``, sin leer el cuerpo.
MULTIPART_OVERHEAD_BYTES = 64 * 1024
#: Espera sugerida cuando el almacén no responde; la carga queda en curso y se reintenta igual.
STORAGE_RETRY_SECONDS = 30


class CargaDemasiadoGrande(APIException):
    status_code = 413
    default_code = 'PAYLOAD_TOO_LARGE'


class Sha256Field(StrictCharField):
    """Huella en hexadecimal minúsculo de 64 caracteres (DOC-002 §1.6.2.B)."""

    def to_internal_value(self, data):
        value = super().to_internal_value(data)
        if re.fullmatch(r'[0-9a-f]{64}', value) is None:
            raise ValidationError([ErrorDetail('Se requiere una huella SHA-256 en hexadecimal minúsculo.', code='invalid_format')])
        return value


class FileUploadInput(StrictSerializer):
    file_id = UUID4Field()
    operation_id = OperationId()
    resource_id = UUID4Field()
    purpose = serializers.ChoiceField(choices=sorted(services.PROPOSITOS))
    sha256 = Sha256Field(trim_whitespace=False)
    file = serializers.FileField(allow_empty_file=False, max_length=None, use_url=False)


class FileCollectionView(DomainAPIView):
    parser_classes = [MultiPartParser]

    def post(self, request):
        try:
            declarado = int(request.META.get('CONTENT_LENGTH') or 0)
        except ValueError:
            declarado = 0
        if declarado > MAX_PDF_BYTES + MULTIPART_OVERHEAD_BYTES:
            raise CargaDemasiadoGrande()
        repetidos = sorted(name for name in request.data if len(request.data.getlist(name)) != 1)
        if repetidos:
            raise ValidationError({name: [ErrorDetail('Campo repetido.', code='invalid')] for name in repetidos})
        values = dict(self.input(FileUploadInput))
        archivo = values.pop('file')
        # Límite exacto sobre los bytes recibidos del archivo, no sobre el tamaño declarado.
        if archivo.size > MAX_PDF_BYTES:
            raise CargaDemasiadoGrande()
        contenido = archivo.read()
        limit = MAX_PDF_BYTES if contenido.startswith(b'%PDF-') else MAX_IMAGE_BYTES
        if len(contenido) > limit:
            raise CargaDemasiadoGrande()
        try:
            data = services.cargar_evidencia(request.user, values, contenido, request_id_for(request))
        except AlmacenNoDisponible:
            raise ServiceUnavailable(wait=STORAGE_RETRY_SECONDS) from None
        except APIException as exc:
            from apps.synchronization.models import Operacion
            operation = Operacion.objects.filter(author=request.user, operation_id=values['operation_id'],
                                                 kind=services.OPERATION_KIND, status='REJECTED').first()
            if operation is None:
                raise
            from apps.core.exceptions import api_exception_handler
            response = api_exception_handler(exc, {'request': request})
            response.data['meta']['receipt'] = upload_receipt(operation)
            return response
        from apps.synchronization.models import Operacion
        operation = Operacion.objects.get(author=request.user, operation_id=values['operation_id'])
        return Response({'success': True, 'data': data, 'meta': {'receipt': upload_receipt(operation)}}, status=201)


def upload_receipt(operation):
    return {'operation_id': str(operation.operation_id), 'status': operation.status,
            'received_at': operation.received_at.isoformat(),
            'resource_id': str(operation.resource_id) if operation.resource_id else None,
            'resource_version': operation.resource_version}


class FileDetailView(DomainAPIView):
    def get(self, request, file_id):
        return Response(services.consultar_archivo(request.user, file_id))


class FileDownloadView(DomainAPIView):
    def post(self, request, file_id):
        self.input(StrictSerializer)
        try:
            data = services.enlace_descarga(request.user, file_id)
        except AlmacenNoDisponible:
            raise ServiceUnavailable(wait=STORAGE_RETRY_SECONDS) from None
        response = Response(data)
        # El enlace es un permiso temporal para quien lo posea: no se guarda en cachés.
        response['Cache-Control'] = 'no-store'
        return response
