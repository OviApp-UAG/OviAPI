from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.views import APIView


class HealthView(APIView):
    """Estado del proceso. No comprueba disponibilidad de PostgreSQL ni S3."""

    http_method_names = ['get', 'options']
    authentication_classes = []
    permission_classes = [AllowAny]

    def get(self, request):
        return Response({'status': 'ok', 'service': 'OviAPI'})
