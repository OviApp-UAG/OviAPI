from rest_framework.response import Response
from apps.ranches.views import RanchAPIView
from apps.ranches.serializers import ReasonOperation
from .member_inputs import MemberInvitationInput, AssignmentsInput
from . import members


def mutation_response(result, status=200):
    data, operation = result
    return Response({'success': True, 'data': data, 'meta': {'receipt': members.receipt(operation)}}, status=status)


class InstitutionalInvitationsView(RanchAPIView):
    def post(self, request, association_id):
        return mutation_response(members.invite(request.user, association_id, self.input(MemberInvitationInput)), 201)


class InstitutionalAssignmentsView(RanchAPIView):
    def patch(self, request, association_id, member_id):
        return mutation_response(members.edit_member(request.user, association_id, member_id,
                                                     self.input(AssignmentsInput), 'ASSIGN'))


class InstitutionalRevokeView(RanchAPIView):
    def post(self, request, association_id, member_id):
        return mutation_response(members.edit_member(request.user, association_id, member_id,
                                                     self.input(ReasonOperation), 'REVOKE'))
