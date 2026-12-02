from django.db.models import Q
from rest_framework import serializers
from rest_framework.response import Response
from rest_framework.exceptions import NotFound

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import StrictSerializer, UUID4Field
from apps.accounts.session_adapters import SessionAuthorizationContext
from apps.core.domain import Command, DomainAPIView, PositiveInteger, StrictDate, require_access
from apps.health.serializers import AlertRecognition
from apps.health.services import alerts
from apps.core.responses import request_id_for
from .movement_models import TransferCorrection, TransferProposal
from .transfer_corrections import correction_data, request_correction, resolve_correction
from .transfers import COMMANDS, act, prepare, transfer_data


class OriginVersion(StrictSerializer):
    animal_id = UUID4Field()
    version = PositiveInteger(min_value=1)


class DestinationFolio(StrictSerializer):
    animal_id = UUID4Field()
    folio = serializers.CharField(max_length=20)


class TransferDraft(Command):
    destino_ranch_id = UUID4Field()
    fecha_entrega = StrictDate()
    motivo = serializers.CharField(min_length=10, max_length=1000)
    animal_ids = serializers.ListField(child=UUID4Field(), allow_empty=False)
    versiones_origen = OriginVersion(many=True, allow_empty=False)


class TransferDecision(Command):
    base_version = PositiveInteger(min_value=1)
    motivo = serializers.CharField(min_length=10, max_length=1000)


class TransferConfirmation(Command):
    base_version = PositiveInteger(min_value=1)
    versiones_origen = OriginVersion(many=True, allow_empty=False)
    alertas_reconocidas = serializers.ListField(child=AlertRecognition(), max_length=100)


class TransferAcceptance(TransferConfirmation):
    fecha_entrega = StrictDate()
    folios_destino = DestinationFolio(many=True, allow_empty=False)
    aceptar_lote_reducido = serializers.BooleanField(default=False)


def visible_proposals(ranch_id):
    return TransferProposal.objects.filter(
        Q(origin_id=ranch_id) | Q(destination_id=ranch_id, proposed_at__isnull=False))


class TransferCollectionView(DomainAPIView):
    filters = {'direction': lambda value: value, 'status': lambda value: value}

    def get(self, request, ranch_id):
        require_access(request.user, ranch_id, PermissionCode.MOVEMENT_READ)
        rows = visible_proposals(ranch_id).order_by('-created_at', '-pk')
        direction = request.query_params.get('direction')
        if direction == 'entrada':
            rows = rows.filter(destination_id=ranch_id)
        elif direction == 'salida':
            rows = rows.filter(origin_id=ranch_id)
        elif direction is not None:
            raise serializers.ValidationError({'direction': 'Usa entrada o salida.'})
        status = request.query_params.get('status')
        result = [transfer_data(proposal) for proposal in rows]
        return self.list_page([row for row in result if status is None or row['status'] == status])

    def post(self, request, ranch_id):
        serializer = TransferDraft(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(prepare(request.user, ranch_id, serializer.validated_data, request_id_for(request)), status=201)


class TransferDetailView(DomainAPIView):
    def get(self, request, ranch_id, proposal_id):
        require_access(request.user, ranch_id, PermissionCode.MOVEMENT_READ)
        proposal = visible_proposals(ranch_id).filter(pk=proposal_id).first()
        if proposal is None:
            raise NotFound()
        result = transfer_data(proposal)
        if proposal.delivery_date and result['status'] in ('DRAFT', 'PENDING_ACCEPTANCE'):
            result['avisos'] = [
                {'animal_id': member.animal_id, 'alerta_id': alert['alerta_id'], 'version': alert['version']}
                for member in proposal.members.select_related('origin_stay').order_by('animal_id')
                for alert in alerts(member.origin_stay, proposal.delivery_date, 'TRANSFERENCIA')
            ]
        return Response(result)


class TransferActionView(DomainAPIView):
    def post(self, request, ranch_id, proposal_id, action):
        if action not in COMMANDS:
            raise NotFound()
        serializer_class = {'confirm': TransferConfirmation, 'accept': TransferAcceptance}.get(action, TransferDecision)
        serializer = serializer_class(data=request.data)
        serializer.is_valid(raise_exception=True)
        return Response(act(request.user, ranch_id, proposal_id, action, serializer.validated_data,
                           request_id_for(request), context=SessionAuthorizationContext(request)))

class FolioChanges(StrictSerializer):
    folios_destino = DestinationFolio(many=True, allow_empty=False)


class MovementCorrectionInput(Command):
    movement_id = UUID4Field()
    movement_version = PositiveInteger(min_value=1)
    proposed_changes = FolioChanges()
    motivo = serializers.CharField(min_length=10, max_length=1000)


class MovementResolutionInput(TransferDecision):
    movement_version = PositiveInteger(min_value=1)
    decision = serializers.ChoiceField(choices=['APPROVE', 'REJECT'])


class MovementCorrectionsView(DomainAPIView):
    def get(self, request, ranch_id):
        require_access(request.user, ranch_id, PermissionCode.MOVEMENT_READ)
        rows = TransferCorrection.objects.filter(
            Q(proposal__origin_id=ranch_id) | Q(proposal__destination_id=ranch_id))
        return self.list_page([{key: value for key, value in correction_data(row).items()
                                if key not in ('motivo', 'decision_reason')} for row in rows])

    def post(self, request, ranch_id):
        return Response(request_correction(request.user, ranch_id, self.input(MovementCorrectionInput),
                                           request_id_for(request)), status=201)


class MovementResolutionView(DomainAPIView):
    def post(self, request, ranch_id, correction_id):
        return Response(resolve_correction(request.user, ranch_id, correction_id, self.input(MovementResolutionInput),
                                           request_id_for(request)))
