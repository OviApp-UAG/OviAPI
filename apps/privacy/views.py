from rest_framework.exceptions import PermissionDenied, ValidationError
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response
from rest_framework.serializers import ChoiceField
from rest_framework.views import APIView

from apps.accounts.authentication import OviJWTAuthentication
from apps.accounts.parsers import SafeJSONParser
from apps.core.pagination import StrictPageNumberPagination
from apps.core.responses import request_id_for

from apps.accounts.models import User

from .models import PrivacyRequest
from .serializers import CreatePrivacyRequestSerializer, ResolvePrivacyRequestSerializer
from .services import can_govern, create_request, receipt, request_data, resolve_request, visible_request


class PrivacyAPIView(APIView):
    authentication_classes = [OviJWTAuthentication]
    permission_classes = [IsAuthenticated]
    parser_classes = [SafeJSONParser]
    query_param_validators = {'scope': ChoiceField(choices=('own',)).run_validation}

    def own_scope(self, request):
        values = request.query_params.getlist('scope')
        if not values:
            return False
        if values != ['own']:
            raise ValidationError({'scope': 'El ámbito debe ser own.'})
        return True


class PrivacyRequestCollectionView(PrivacyAPIView):
    def get(self, request):
        if set(request.query_params) - {'page', 'page_size', 'scope'}:
            raise ValidationError({'query': 'Parámetro desconocido.'})
        rows = PrivacyRequest.objects.all().order_by('-created_at', '-id')
        if self.own_scope(request) or not can_govern(request.user):
            rows = rows.filter(requester=request.user)
        paginator = StrictPageNumberPagination()
        page = paginator.paginate_queryset(rows, request, view=self)
        return paginator.get_paginated_response([request_data(row) for row in page])

    def post(self, request):
        own_scope = self.own_scope(request)
        serializer = CreatePrivacyRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        values = serializer.validated_data
        subject = request.user
        if 'subject_id' in values:
            if own_scope or not can_govern(request.user) or not values.get('verification_reference'):
                raise PermissionDenied()
            from rest_framework.exceptions import NotFound
            subject = User.objects.filter(public_id=values['subject_id']).first()
            if subject is None:
                raise NotFound()
        data, receipt_data, created = create_request(
            requester=subject, actor=request.user, values=values,
            request_id=request_id_for(request),
        )
        return Response({
            'success': True, 'data': data,
            'meta': {'request_id': request_id_for(request), 'receipt': receipt_data},
        }, status=201 if created else 200)


class PrivacyRequestDetailView(PrivacyAPIView):
    def get(self, request, request_id):
        row = visible_request(user=request.user, request_id=request_id, owner_only=self.own_scope(request))
        return Response(request_data(row))


class PrivacyRequestResolveView(PrivacyAPIView):
    def post(self, request, request_id):
        if not can_govern(request.user):
            raise PermissionDenied()
        serializer = ResolvePrivacyRequestSerializer(data=request.data)
        serializer.is_valid(raise_exception=True)
        data, receipt_data, _created = resolve_request(
            row_id=request_id, actor=request.user, values=serializer.validated_data,
            request_id=request_id_for(request),
        )
        return Response({
            'success': True, 'data': data,
            'meta': {'request_id': request_id_for(request), 'receipt': receipt_data},
        })
