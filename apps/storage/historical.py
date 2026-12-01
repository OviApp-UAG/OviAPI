"""Receive only the bytes named in a formerly authorized, admitted capture."""
from functools import partial

from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotAuthenticated, NotFound, ValidationError
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.access_policy import PermissionCode
from apps.accounts.authentication import OviJWTAuthentication
from apps.accounts.serializers import StrictSerializer, UUID4Field
from apps.animals.models import Animal, EstanciaAnimal
from apps.core.exceptions import GlobalSuspensionRequiresSupport, ServiceUnavailable, StateConflict
from apps.core.responses import request_id_for
from apps.ranches.services import lock_ranch
from apps.reproduction.models import Parto
from apps.synchronization.idempotency import receipt_status
from apps.synchronization.models import Operacion
from apps.synchronization.restricted import authorization_is_restricted, minimal_restricted_receipt, require_active_account

from .backends import AlmacenNoDisponible
from .images import MAX_IMAGE_BYTES, sha256_hex
from .models import EvidenceFile, EvidenceLink
from .services import Destino, OPERATION_KIND, cargar_evidencia
from .views import CargaDemasiadoGrande, MULTIPART_OVERHEAD_BYTES, STORAGE_RETRY_SECONDS


PURPOSE_BY_KIND = {'BIRTH_CREATE': 'BIRTH', 'BIRTH_REVIEW': 'BIRTH', 'ANIMAL_PURCHASE': 'PURCHASE'}


class HistoricalEvidenceInput(StrictSerializer):
    operation_id = UUID4Field()
    file_id = UUID4Field()
    file = serializers.FileField(allow_empty_file=False, use_url=False)


def _authorized_capture(request, operation_id, file_id, *, bloquear=False):
    session = request.auth
    captures = Operacion.objects.filter(author=request.user, operation_id=operation_id,
        device_id=session.device_id, offline_authorization__user=request.user,
        offline_authorization__device_id=session.device_id, kind__in=PURPOSE_BY_KIND)
    if bloquear:
        ranch_id = captures.values_list('ranch_id', flat=True).first()
        if ranch_id is None:
            raise NotFound()
        lock_ranch(ranch_id)
        current = get_user_model().objects.select_for_update(no_key=True).filter(pk=request.user.pk).first()
        if current is None or not current.is_active or current.status != 'ACTIVE':
            raise GlobalSuspensionRequiresSupport()
        captures = captures.select_for_update(of=('self',))
    else:
        require_active_account(request)
    sessions = type(session).objects.filter(pk=session.pk, user=request.user, status='ACTIVE',
                                           absolute_expires_at__gt=timezone.now())
    if bloquear:
        sessions = sessions.select_for_update()
    if sessions.only('pk').first() is None:
        raise NotAuthenticated()
    capture = captures.select_related('offline_authorization').first()
    if capture is None or not authorization_is_restricted(capture.offline_authorization, capture.ranch_id):
        raise NotFound()
    if capture.kind == 'ANIMAL_PURCHASE':
        permission, section = PermissionCode.ANIMAL_CAPTURE, 'INVENTORY'
    else:
        permission, section = PermissionCode.BIRTH_ATTACH_EVIDENCE, 'BIRTHS'
    grant = capture.offline_authorization
    scope = str(capture.ranch_id)
    if (permission.value not in grant.effective_permissions.get(scope, ())
            or section not in grant.context_snapshot.get(scope, {}).get('sections', ())):
        raise NotFound()
    declared = next((item for item in capture.declared_evidence if item['file_id'] == str(file_id)), None)
    if declared is None:
        raise NotFound()
    if receipt_status(capture) not in ('CONFIRMED', 'EVIDENCE_PENDING'):
        raise StateConflict()
    return capture, declared['sha256']


def _resolve_destination(request, file_id, expected_hash, actor, proposito, operation_id, *, bloquear):
    capture, declared_hash = _authorized_capture(request, operation_id, file_id, bloquear=bloquear)
    purposes = ('PURCHASE', 'ANIMAL') if capture.kind == 'ANIMAL_PURCHASE' else ('BIRTH',)
    if (actor.pk != capture.author_id or declared_hash != expected_hash
            or proposito.codigo not in purposes):
        raise NotFound()
    birth_id, animal_id = _target_reference(capture)
    if proposito.codigo == 'BIRTH':
        births = Parto.objects.filter(pk=birth_id, ranch_id=capture.ranch_id)
        birth = (births.select_for_update() if bloquear else births).first()
        if birth is None:
            raise StateConflict()
        return Destino(capture.ranch_id, birth=birth)
    animals = Animal.objects.filter(pk=animal_id)
    animal = (animals.select_for_update() if bloquear else animals).first()
    if animal is None or not EstanciaAnimal.objects.filter(animal=animal, ranch_id=capture.ranch_id).exists():
        raise StateConflict()
    return Destino(capture.ranch_id, animal=animal)


def _target_reference(capture):
    if capture.kind == 'ANIMAL_PURCHASE':
        return None, capture.resource_id
    birth_id = capture.resource_id
    if capture.kind == 'BIRTH_REVIEW':
        from apps.reproduction.reservation_models import BirthReview
        birth_id = BirthReview.objects.filter(pk=birth_id, ranch_id=capture.ranch_id, status='CONFIRMED'
            ).values_list('admitted_birth_id', flat=True).first()
    if birth_id is None:
        raise StateConflict()
    return birth_id, None


def _previous_upload(request, operation_id, file_id, expected_hash, capture):
    """A lost online receipt can be recovered when it already applied this same photo."""
    receipts = Operacion.objects.filter(author=request.user, operation_id=operation_id, kind=OPERATION_KIND,
        status='CONFIRMED', ranch_id=capture.ranch_id, resource_id=file_id)
    if not receipts.exists():
        return None
    with transaction.atomic():
        admitted, declared_hash = _authorized_capture(request, capture.operation_id, file_id, bloquear=True)
        birth_id, animal_id = _target_reference(admitted)
        receipt = receipts.select_for_update().first()
        if (receipt is None or declared_hash != expected_hash or not EvidenceLink.objects.filter(
            file_id=file_id, ranch_id=admitted.ranch_id, file__ranch_id=admitted.ranch_id,
            file__uploader=request.user, file__input_sha256=expected_hash, file__status='AVAILABLE',
            birth_id=birth_id, animal_id=animal_id,
        ).exists()):
            return None
        if not (receipt.response_data or {}).get('_historical_evidence'):
            receipt.offline_authorization_id = admitted.offline_authorization_id
            receipt.device_id = request.auth.device_id
            receipt.response_data = {**(receipt.response_data or {}), '_historical_evidence': True}
            receipt.save(update_fields=['offline_authorization', 'device_id', 'response_data'])
        return receipt


class HistoricalEvidenceView(APIView):
    authentication_classes = (OviJWTAuthentication,)
    permission_classes = (IsAuthenticated,)
    parser_classes = (MultiPartParser,)

    def post(self, request, operation_id):
        require_active_account(request)
        try:
            length = int(request.META.get('CONTENT_LENGTH') or 0)
        except ValueError:
            length = 0
        if length > MAX_IMAGE_BYTES + MULTIPART_OVERHEAD_BYTES:
            raise CargaDemasiadoGrande()
        if any(len(request.data.getlist(key)) != 1 for key in request.data):
            raise ValidationError('No se admiten campos repetidos.')
        incoming = HistoricalEvidenceInput(data=request.data)
        incoming.is_valid(raise_exception=True)
        values = dict(incoming.validated_data)
        upload = values.pop('file')
        if operation_id == values['operation_id']:
            raise ValidationError({'operation_id': 'La carga requiere una operación distinta de la captura.'})
        capture, expected_hash = _authorized_capture(request, operation_id, values['file_id'])
        content = upload.read(MAX_IMAGE_BYTES + 1)
        if len(content) > MAX_IMAGE_BYTES:
            raise CargaDemasiadoGrande()
        if sha256_hex(content) != expected_hash:
            raise ValidationError({'file': 'Los bytes no coinciden con la huella declarada.'})
        purpose = PURPOSE_BY_KIND[capture.kind]
        if purpose == 'PURCHASE' and EvidenceFile.objects.filter(pk=values['file_id'], ranch_id=capture.ranch_id,
                uploader=request.user, purpose='ANIMAL', input_sha256=expected_hash, status='UPLOADING').exists():
            purpose = 'ANIMAL'
        values.update(resource_id=operation_id, purpose=purpose, sha256=expected_hash,
                      historical_capture_id=capture.pk, historical_authorization_id=capture.offline_authorization_id,
                      historical_device_id=request.auth.device_id)
        destination = partial(_resolve_destination, request, values['file_id'], expected_hash)
        operation = _previous_upload(request, values['operation_id'], values['file_id'], expected_hash, capture)
        if operation is None:
            try:
                cargar_evidencia(request.user, values, content, request_id_for(request), historical_destination=destination)
            except AlmacenNoDisponible:
                raise ServiceUnavailable(wait=STORAGE_RETRY_SECONDS) from None
            operation = Operacion.objects.get(author=request.user, operation_id=values['operation_id'], kind=OPERATION_KIND)
        receipt = minimal_restricted_receipt(operation)
        response = Response({'success': True, 'data': receipt, 'meta': {'receipt': receipt}}, status=201)
        response['Cache-Control'] = 'no-store'
        return response
