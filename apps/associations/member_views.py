from django.db import transaction
from django.db.models import Prefetch
from django.utils import timezone
from rest_framework.response import Response
from apps.core.pagination import StrictPageNumberPagination
from apps.ranches.views import RanchAPIView
from apps.ranches.serializers import ReasonOperation, VersionedOperation
from .member_inputs import MemberInvitationInput, AssignmentsInput
from .member_models import InstitutionalInvitation
from . import members


def mutation_response(result, status=200):
    data, operation = result
    return Response({'success': True, 'data': data, 'meta': {'receipt': members.receipt(operation)}}, status=status)


class InstitutionalInvitationsView(RanchAPIView):
    @transaction.atomic
    def get(self, request, association_id):
        now = timezone.now()
        members.require_admin(request.user, association_id, now)
        invitations = InstitutionalInvitation.objects.filter(
            association_id=association_id, invited_by=request.user,
        ).prefetch_related(
            Prefetch('ranches', queryset=members.named_assignment_ranches(association_id, now)),
        ).order_by('-created_at', 'pk')
        paginator = StrictPageNumberPagination()
        page = paginator.paginate_queryset(invitations, request, view=self)
        return paginator.get_paginated_response([members.sent_invitation_data(row) for row in page])

    def post(self, request, association_id):
        return mutation_response(members.invite(request.user, association_id, self.input(MemberInvitationInput)), 201)


class InstitutionalInvitationActionView(RanchAPIView):
    action = None
    serializer = VersionedOperation

    def post(self, request, association_id, invitation_id):
        return mutation_response(members.edit_sent_invitation(
            request.user, association_id, invitation_id, self.input(self.serializer), self.action))


class InstitutionalAssignmentsView(RanchAPIView):
    def patch(self, request, association_id, member_id):
        return mutation_response(members.edit_member(request.user, association_id, member_id,
                                                     self.input(AssignmentsInput), 'ASSIGN'))


class InstitutionalRevokeView(RanchAPIView):
    def post(self, request, association_id, member_id):
        return mutation_response(members.edit_member(request.user, association_id, member_id,
                                                     self.input(ReasonOperation), 'REVOKE'))
