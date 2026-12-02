"""Rutas de archivos de DOC-002 §1.6.12: carga multipart, consulta y acceso temporal."""
import re
from datetime import timedelta

from django.db.models import Exists, OuterRef, Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException, ErrorDetail, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.response import Response

from apps.accounts.serializers import NameField, StrictCharField, StrictSerializer, UUID4Field, instant
from apps.accounts.access_policy import PermissionCode
from apps.associations.policy import es_dueno
from apps.core.domain import DomainAPIView, query_positive_integer, require_access
from apps.core.exceptions import ServiceUnavailable
from apps.core.pagination import StrictPageNumberPagination
from apps.core.responses import request_id_for
from apps.reproduction.models import Parto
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
    replaces_file_id = UUID4Field(required=False)
    base_version = StrictCharField(max_length=10, trim_whitespace=False, required=False)
    motivo = NameField(min_length=10, max_length=1000, required=False)

    def validate_base_version(self, value):
        return query_positive_integer(value)

    def validate(self, values):
        fields = {'replaces_file_id', 'base_version', 'motivo'}
        present = fields.intersection(values)
        if present and present != fields:
            raise ValidationError({field: ['Este campo es obligatorio para sustituir evidencia.']
                                   for field in sorted(fields - present)})
        if values.get('replaces_file_id') == values['file_id']:
            raise ValidationError({'file_id': ['La sustitución requiere un archivo nuevo.']})
        return values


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
        return file_upload_response(request, values, contenido)


def file_upload_response(request, values, content, *, import_destination=None):
    from apps.synchronization.models import Operacion
    try:
        data = services.cargar_evidencia(request.user, values, content, request_id_for(request),
                                        import_destination=import_destination)
    except AlmacenNoDisponible:
        raise ServiceUnavailable(wait=STORAGE_RETRY_SECONDS) from None
    except (services.TipoNoAdmitido, ValidationError) as exc:
        operation = Operacion.objects.filter(author=request.user, operation_id=values['operation_id'],
                                             resource_id=values['file_id'], kind=services.OPERATION_KIND,
                                             status='REJECTED').first()
        if operation is None:
            raise
        from apps.core.exceptions import api_exception_handler
        response = api_exception_handler(exc, {'request': request})
        response.data['meta']['receipt'] = upload_receipt(operation)
        return response
    operation = Operacion.objects.get(author=request.user, operation_id=values['operation_id'])
    return Response({'success': True, 'data': data, 'meta': {'receipt': upload_receipt(operation)}}, status=201)


def upload_receipt(operation):
    return {'operation_id': str(operation.operation_id), 'status': operation.status,
            'received_at': instant(operation.received_at),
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


class BirthEvidenceRemindersView(DomainAPIView):
    def get(self, request, ranch_id):
        from apps.reproduction.births import offspring_without_birth_evidence
        require_access(request.user, ranch_id, PermissionCode.BIRTH_READ, section='BIRTHS')
        now = timezone.now()
        pending = Parto.objects.filter(ranch_id=ranch_id, status='CONFIRMED',
            created_at__lte=now - timedelta(days=1))
        recipient = Q(responsible=request.user) | Q(created_by=request.user)
        if es_dueno(request.user, ranch_id, now):
            recipient |= Q(created_at__lte=now - timedelta(days=7))
        missing = offspring_without_birth_evidence(pending.values('pk')).filter(birth_id=OuterRef('pk'))
        pending = pending.filter(recipient, Exists(missing)).order_by('created_at', 'pk')
        paginator = StrictPageNumberPagination()
        page = paginator.paginate_queryset(pending, request, view=self)
        return paginator.get_paginated_response([
            {'birth_id': str(birth.pk), 'status': 'EVIDENCE_PENDING',
             'reminder_at': instant(birth.created_at + timedelta(days=1)),
             'escalated': birth.created_at <= now - timedelta(days=7)}
            for birth in page
        ])
