from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError
from rest_framework.response import Response

from apps.accounts.access_policy import PermissionCode as P
from apps.accounts.credentials import ProfessionalAccreditation
from apps.accounts.serializers import NameField, StrictCharField
from apps.core.domain import Command, DomainAPIView, UUID4Field, actor_stay, metadata, require_access, write_operation
from apps.core.exceptions import StateConflict, VersionConflict
from apps.core.responses import request_id_for
from apps.core.versioning import BaseVersionField
from apps.ranches.models import Vinculo
from apps.ranches.services import require_ranch_access
from apps.reproduction.services import IdentifierConflictError, create_identifier
from apps.storage.services import evidence_by_animal

from .identifier_request_models import IdentifierRequest
from .models import IdentificadorAnimal


class IdentifierRequestInput(Command):
    tipo = serializers.ChoiceField(choices=['MANEJO', 'MANAGEMENT', 'TAG', 'SINIIGA', 'CHIP', 'FOLIO_GENEALOGICO'])
    accion = serializers.ChoiceField(choices=['ALTA', 'RECTIFICACION', 'REPOSICION'])
    valor_nuevo = StrictCharField(max_length=64)
    emisor = StrictCharField(max_length=120, required=False, allow_blank=True)
    motivo = NameField(min_length=10, max_length=1000)
    evidence_ids = serializers.ListField(child=UUID4Field(), required=False, max_length=20)
    sin_evidencia_motivo = NameField(min_length=10, max_length=1000, required=False)

    def validate(self, values):
        if values['tipo'] in {'MANEJO', 'TAG'}:
            values['tipo'] = 'MANAGEMENT'
        if values['tipo'] in {'MANAGEMENT', 'SINIIGA'} and len(values['valor_nuevo']) > 32:
            raise ValidationError({'valor_nuevo': 'Admite hasta 32 caracteres.'})
        if values['tipo'] in {'SINIIGA', 'FOLIO_GENEALOGICO'}:
            if not values.get('emisor'):
                raise ValidationError({'emisor': 'Indica quien emitió el identificador.'})
            if not values.get('evidence_ids') and not values.get('sin_evidencia_motivo'):
                raise ValidationError({'evidence_ids': 'Adjunta evidencia o explica su ausencia.'})
        return values


class IdentifierResolutionInput(Command):
    base_version = BaseVersionField()
    decision = serializers.ChoiceField(choices=['APPROVE', 'REJECT'])
    motivo = NameField(min_length=10, max_length=1000)


def request_data(row):
    return {'id': str(row.pk), 'version': row.version, 'animal_id': str(row.stay.animal_id),
            'tipo': row.kind, 'accion': row.action, 'status': row.status,
            'identificador_id': str(row.issued_id) if row.issued_id else None}


def identifier_types(kind):
    return ('TAG', 'MANAGEMENT') if kind == 'MANAGEMENT' else (kind,)


def current_identifier(stay, kind):
    current = list(IdentificadorAnimal.objects.filter(ranch_id=stay.ranch_id, animal_id=stay.animal_id,
        tipo__in=identifier_types(kind), status='ACTIVE').order_by('pk')[:2])
    if len(current) > 1:
        raise StateConflict('Revisa los identificadores activos de esta ficha antes de continuar.')
    return current[0] if current else None


def ensure_available(stay, kind, value):
    rows = IdentificadorAnimal.objects.filter(tipo__in=identifier_types(kind), valor=value).exclude(status='ANNULLED')
    if kind == 'MANAGEMENT':
        rows = rows.filter(ranch_id=stay.ranch_id)
    if rows.exclude(animal_id=stay.animal_id).exists() or rows.filter(status='ACTIVE').exists():
        raise StateConflict('El identificador ya está asignado o reservado.')


def ensure_open_stay(actor, ranch_id, animal_id, permission):
    stay = actor_stay(actor, ranch_id, animal_id, permission, lock=True, section='IDENTIFICATION')
    if stay.status != 'OPEN' or stay.animal.registry_status == 'ANNULLED':
        raise StateConflict()
    return stay


def create_request(actor, ranch, animal_id, values):
    require_ranch_access(actor, ranch.pk, P.RANCH_MANAGE, owner=True)
    stay = ensure_open_stay(actor, ranch.pk, animal_id, P.RANCH_MANAGE)
    kind = values['tipo']
    previous = current_identifier(stay, kind)
    if (previous is None) != (values['accion'] == 'ALTA'):
        raise StateConflict('La acción debe corresponder a los identificadores activos de la ficha.')
    if IdentifierRequest.objects.filter(stay=stay, kind=kind, status='PENDING').exists():
        raise StateConflict('Ya existe un trámite pendiente de ese tipo.')
    ensure_available(stay, kind, values['valor_nuevo'])
    evidence = evidence_by_animal(ranch.pk, values.get('evidence_ids', []), ('ANIMAL', 'PURCHASE'), [stay.animal_id])
    row = IdentifierRequest.objects.create(**metadata(actor), stay=stay, previous=previous, kind=kind,
        action=values['accion'], proposed_value=values['valor_nuevo'], issuer=values.get('emisor', ''),
        reason=values['motivo'], missing_evidence_reason=values.get('sin_evidencia_motivo', ''))
    row.evidence.set(evidence.get(stay.animal_id, []))
    return row, request_data(row)


def request_for_resolution(actor, ranch_id, identifier_request_id, *, lock=False):
    if not lock:
        try:
            require_ranch_access(actor, ranch_id, P.RANCH_MANAGE, owner=True)
        except (NotFound, PermissionDenied):
            require_access(actor, ranch_id, P.CORRECTION_RESOLVE, professional=True, section='IDENTIFICATION')
    rows = IdentifierRequest.objects.select_related('stay').filter(stay__ranch_id=ranch_id)
    if lock:
        rows = rows.select_for_update(of=('self',))
    row = rows.filter(pk=identifier_request_id).first()
    if row is None:
        raise NotFound()
    if row.kind == 'MANAGEMENT':
        require_ranch_access(actor, ranch_id, P.RANCH_MANAGE, owner=True)
        return row, P.RANCH_MANAGE
    if row.created_by_id == actor.pk:
        raise PermissionDenied()
    if lock:
        list(Vinculo.objects.select_for_update().filter(user=actor, scope_type='ASSOCIATION')
             .order_by('pk').values_list('pk', flat=True))
        list(ProfessionalAccreditation.objects.select_for_update().filter(user=actor, ranch_id=ranch_id)
             .order_by('pk').values_list('pk', flat=True))
    require_access(actor, ranch_id, P.CORRECTION_RESOLVE, professional=True, section='IDENTIFICATION')
    return row, P.CORRECTION_RESOLVE


def resolve_request(actor, ranch, identifier_request_id, values):
    row, permission = request_for_resolution(actor, ranch.pk, identifier_request_id, lock=True)
    if row.version != values['base_version']:
        raise VersionConflict()
    if row.status != 'PENDING':
        raise StateConflict()
    stay = ensure_open_stay(actor, ranch.pk, row.stay.animal_id, permission)
    if stay.pk != row.stay_id:
        raise StateConflict()
    before = request_data(row)
    now = timezone.now()
    if values['decision'] == 'APPROVE':
        previous = current_identifier(stay, row.kind)
        if (previous.pk if previous else None) != row.previous_id:
            raise StateConflict('El identificador vigente cambió durante el trámite.')
        ensure_available(stay, row.kind, row.proposed_value)
        if previous is not None:
            previous.status = 'RETIRED'
            previous.retired_at = now
            previous.version += 1
            previous.updated_by = actor
            previous.save(update_fields=['status', 'retired_at', 'version', 'updated_by', 'updated_at'])
        try:
            issued = create_identifier(author=actor, animal=stay.animal, ranch=ranch, tipo=row.kind,
                valor=row.proposed_value, emisor=row.issuer, valid_from=now)
        except IdentifierConflictError as exc:
            raise StateConflict('El identificador ya está asignado o reservado.') from exc
        if row.kind != 'MANAGEMENT':
            issued.verification_status = 'VERIFIED'
            issued.verified_at = now
            issued.verified_by = actor
            issued.save(update_fields=['verification_status', 'verified_at', 'verified_by', 'updated_at'])
        row.issued = issued
    row.status = 'APPROVED' if row.issued_id else 'REJECTED'
    row.resolution_reason = values['motivo']
    row.resolved_at = now
    row.updated_by = actor
    row.version += 1
    row.save(update_fields=['status', 'resolution_reason', 'resolved_at', 'updated_by', 'version', 'issued', 'updated_at'])
    return row, request_data(row), {'action': 'RESOLVE', 'before': before}


class IdentifierRequestsView(DomainAPIView):
    def post(self, request, ranch_id, animal_id):
        values = self.input(IdentifierRequestInput)
        require_ranch_access(request.user, ranch_id, P.RANCH_MANAGE, owner=True)
        return Response(write_operation(request.user, ranch_id, P.RANCH_MANAGE, values,
            'IDENTIFIER_REQUEST_CREATE', str(animal_id), request_id_for(request),
            lambda ranch: create_request(request.user, ranch, animal_id, values), section='IDENTIFICATION'), status=201)


class IdentifierResolveView(DomainAPIView):
    def post(self, request, ranch_id, identifier_request_id):
        values = self.input(IdentifierResolutionInput)
        _, permission = request_for_resolution(request.user, ranch_id, identifier_request_id)
        return Response(write_operation(request.user, ranch_id, permission, values,
            'IDENTIFIER_REQUEST_RESOLVE', str(identifier_request_id), request_id_for(request),
            lambda ranch: resolve_request(request.user, ranch, identifier_request_id, values), section='IDENTIFICATION'))
