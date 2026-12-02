from uuid import UUID

from django.db.models import Exists, OuterRef, Prefetch, Q
from django.utils import timezone
from rest_framework.exceptions import NotAuthenticated, NotFound, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.views import APIView

from apps.accounts.access_policy import PermissionCode, ProfileCode, filter_authorized_ranch_ids
from apps.accounts.parsers import SafeJSONParser
from apps.accounts.revocation_adapters import RanchRevocationContext

from . import serializers as inputs
from . import services as ranches
from apps.associations.models import Afiliacion
from apps.core.pagination import StrictPageNumberPagination
from apps.core.responses import request_id_for
from .models import Ranch, RanchOwnerInvitation, Vinculo


def options(values):
    def validate(value):
        if value not in values:
            raise ValidationError('Valor fuera del catálogo.')
    return validate


class RanchAPIView(APIView):
    permission_classes = [IsAuthenticated]
    parser_classes = [SafeJSONParser]
    ordering = {'created_at': 'created_at'}
    filters = {}

    @property
    def query_param_validators(self):
        return {
            **self.filters,
            'ordering': options({prefix + name for name in self.ordering for prefix in ('', '-')}),
        }

    def initial(self, request, *args, **kwargs):
        super().initial(request, *args, **kwargs)
        if not request.user.is_active or request.user.status != 'ACTIVE':
            raise NotAuthenticated()
        if any(isinstance(value, UUID) and value.version != 4 for value in kwargs.values()):
            raise NotFound()

    def input(self, serializer):
        parsed = serializer(data=self.request.data)
        parsed.is_valid(raise_exception=True)
        return parsed.validated_data

    def page(self, queryset, represent):
        ordering = self.request.query_params.get('ordering', '-created_at')
        field = self.ordering.get(ordering.lstrip('-'), 'created_at')
        if ordering.startswith('-'):
            field = '-' + field
        paginator = StrictPageNumberPagination()
        records = paginator.paginate_queryset(queryset.order_by(field, 'pk'), self.request, view=self)
        return paginator.get_paginated_response([represent(item) for item in records])


class RanchCollectionView(RanchAPIView):
    ordering = {'created_at': 'created_at', 'nombre': 'name'}
    filters = {
        'nombre': inputs.NameField(max_length=120).run_validation,
        'affiliation_status': options(dict(Afiliacion.STATUS_CHOICES)),
    }

    def get(self, request):
        from apps.associations.services import anotar_estado_afiliacion

        now = timezone.now()
        permitted_ids = filter_authorized_ranch_ids(request.user, PermissionCode.RANCH_READ)
        queryset = Ranch.objects.filter(pk__in=permitted_ids).prefetch_related(Prefetch(
            'afiliaciones',
            queryset=Afiliacion.objects.filter(ranches.q_current_affiliation(now)),
            to_attr='current_affiliations',
        ))
        name = request.query_params.get('nombre')
        affiliation = request.query_params.get('affiliation_status')
        if name:
            queryset = queryset.filter(name__icontains=name.strip())
        if affiliation:
            affiliations = anotar_estado_afiliacion(Afiliacion.objects.filter(ranch_id=OuterRef('pk')), now)
            queryset = queryset.filter(Exists(affiliations.filter(estado_efectivo=affiliation)))
        return self.page(queryset, ranches.ranch_data)

    def post(self, request):
        return Response(ranches.create_ranch(
            request.user, self.input(inputs.RanchCreate), request_id_for(request),
        ), status=201)


class RanchDetailView(RanchAPIView):
    def get(self, request, ranch_id):
        ranches.require_ranch_access(request.user, ranch_id, PermissionCode.RANCH_READ)
        ranch = Ranch.objects.select_related('official_owner').filter(pk=ranch_id).first()
        if ranch is None:
            raise NotFound()
        private = ranches.allowed(request.user, ranch_id, PermissionCode.RANCH_MANAGE).allowed
        return Response(ranches.ranch_data(ranch, private=private))

    def patch(self, request, ranch_id):
        ranches.require_ranch_access(request.user, ranch_id, PermissionCode.RANCH_MANAGE, owner=True)
        return Response(ranches.edit_ranch(
            request.user, ranch_id, self.input(inputs.RanchUpdate), request_id_for(request),
        ))


class RanchMembersView(RanchAPIView):
    filters = {
        'profile': options([item.value for item in ProfileCode]),
        'status': options(dict(Vinculo.STATUS_CHOICES)),
    }

    def get(self, request, ranch_id):
        ranches.require_ranch_access(request.user, ranch_id, PermissionCode.VINCULO_READ, owner=True)
        queryset = Vinculo.objects.filter(ranch_id=ranch_id).select_related('user')
        for name in self.filters:
            value = request.query_params.get(name)
            if value:
                queryset = queryset.filter(**{name: value})
        now = timezone.now()
        return self.page(queryset, lambda link: {
            **ranches.member_data(link), 'nombre': ranches.member_display_name(link, now),
        })


class MemberPermissionsView(RanchAPIView):
    def patch(self, request, ranch_id, member_id):
        from apps.synchronization.idempotency import minimal_receipt
        from apps.synchronization.views import receipt_response

        operation = ranches.change_member_permissions(
            request.user, ranch_id, member_id, self.input(inputs.MemberPermissionsUpdate), request_id_for(request),
        )
        if operation.status == 'CONFLICT':
            return receipt_response(operation, 409, request)
        receipt = minimal_receipt(operation)
        receipt.update(resource_id=str(operation.resource_id), resource_version=operation.resource_version)
        return Response({'success': True, 'data': operation.response_data, 'meta': {'receipt': receipt}})


class CoOwnerRevokeView(RanchAPIView):
    def post(self, request, ranch_id, member_id):
        return Response(ranches.revoke_member(
            request.user, ranch_id, member_id, self.input(inputs.ReasonOperation), request_id_for(request),
            authorization=RanchRevocationContext(request, link_id=member_id),
        ))


class InvitationListView(RanchAPIView):
    filters = {'status': options(RanchOwnerInvitation.Status.values)}

    def invitation_page(self, queryset):
        now = timezone.now()
        status = self.request.query_params.get('status')
        pending_expired = Q(status=ranches.Status.PENDING, expires_at__lte=now)
        if status == ranches.Status.EXPIRED:
            queryset = queryset.filter(Q(status=status) | pending_expired)
        elif status:
            queryset = queryset.filter(status=status).exclude(pending_expired)
        return self.page(queryset, lambda invitation: ranches.invitation_list_data(invitation, now, self.request.user))


class RanchInvitationsView(InvitationListView):
    def get(self, request, ranch_id):
        profiles = [profile for profile, permission in ranches.INVITE_PERMISSIONS.items()
                    if ranches.allowed(request.user, ranch_id, permission).allowed]
        if not profiles:
            ranches.require_ranch_access(request.user, ranch_id, PermissionCode.VINCULO_INVITE_CO_OWNER, owner=True)
        return self.invitation_page(RanchOwnerInvitation.objects.filter(ranch_id=ranch_id, profile__in=profiles))

    def post(self, request, ranch_id):
        return Response(ranches.invite_owner(
            request.user, ranch_id, self.input(inputs.OwnerInvitationCreate), request_id_for(request),
        ), status=201)


class OwnInvitationsView(InvitationListView):
    def get(self, request):
        from apps.associations.member_models import InstitutionalInvitation
        from apps.associations.members import invitation_data as institutional_data
        from apps.core.pagination import StrictPageNumberPagination
        own = ranches.inbox(request.user).select_related('ranch')
        now = timezone.now()
        recipient = Q(status='ACCEPTED', accepted_link__user=request.user) | Q(status='REJECTED', updated_by=request.user)
        if request.user.phone_verified and request.user.phone:
            recipient |= Q(status='PENDING', expires_at__gt=now, phone=request.user.phone)
        institutional = InstitutionalInvitation.objects.filter(recipient).select_related('association').prefetch_related('ranches')
        records = [(row.created_at, row.pk, ranches.invitation_list_data(row, now, request.user, inbox=True)) for row in own]
        records.extend((row.created_at, row.pk, {**institutional_data(row), 'association_name': row.association.name})
                       for row in institutional)
        status = request.query_params.get('status')
        if status:
            records = [row for row in records if row[2]['status'] == status]
        records.sort(key=lambda row: row[1])
        records.sort(key=lambda row: row[0], reverse=request.query_params.get('ordering', '-created_at').startswith('-'))
        paginator = StrictPageNumberPagination()
        page = paginator.paginate_queryset(records, request, view=self)
        return paginator.get_paginated_response([row[2] for row in page])


class PermissionProfilesView(RanchAPIView):
    def get(self, request):
        if request.query_params:
            raise ValidationError({'query': 'Esta consulta no admite filtros.'})
        return Response([{'code': ranches.PROFILE_PUBLIC.get(code, code), 'version': version,
                          'permissions': sorted(permission.value for permission in profile.max_permissions),
                          'requires_professional_accreditation': profile.requires_professional_accreditation}
                         for version, profiles in ranches.PROFILE_CATALOG.items() for code, profile in profiles.items()])


class InvitationActionView(RanchAPIView):
    action = None
    serializer = inputs.VersionedOperation

    def post(self, request, invitation_id, ranch_id=None):
        if ranch_id is None and self.action in ('ACCEPT', 'REJECT'):
            from apps.associations.member_models import InstitutionalInvitation
            if InstitutionalInvitation.objects.filter(pk=invitation_id).exists():
                from apps.associations.members import change_invitation
                from apps.associations.member_views import mutation_response
                return mutation_response(change_invitation(request.user, invitation_id,
                    self.input(self.serializer), self.action))
        return Response(ranches.change_invitation(
            request.user, invitation_id, self.action, self.input(self.serializer),
            request_id_for(request), ranch_id=ranch_id,
        ))
