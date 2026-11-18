from unittest.mock import patch

from django.test import Client, SimpleTestCase, override_settings
from django.urls import path, reverse
from rest_framework.authentication import BasicAuthentication
from rest_framework.exceptions import ValidationError
from rest_framework.generics import ListAPIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.serializers import IntegerField, Serializer
from rest_framework.views import APIView

from config.urls import urlpatterns as production_urlpatterns
from core.views import HealthView


class ItemSerializer(Serializer):
    id = IntegerField()


class ItemList(ListAPIView):
    queryset = [{'id': number} for number in range(1, 24)]
    serializer_class = ItemSerializer
    permission_classes = [AllowAny]


class BasicProtectedView(APIView):
    authentication_classes = [BasicAuthentication]
    permission_classes = [IsAuthenticated]

    def get(self, request):
        return Response()


class SessionProtectedView(BasicProtectedView):
    authentication_classes = APIView.authentication_classes


class ErrorView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        raise ValidationError({'id': ['Valor inválido.']})

    def get(self, request):
        raise RuntimeError('Mensaje interno privado')


urlpatterns = [
    *production_urlpatterns,
    path('api/test/items/', ItemList.as_view()),
    path('api/test/basic/', BasicProtectedView.as_view()),
    path('api/test/session/', SessionProtectedView.as_view()),
    path('api/test/errors/', ErrorView.as_view()),
]


class HealthTests(SimpleTestCase):
    def test_health_is_public_and_reports_the_negotiated_version(self):
        for name, url, version in (
            ('core:health', '/api/health/', None),
            ('v1:health', '/api/v1/health/', 'v1'),
        ):
            with self.subTest(url=url):
                self.assertEqual(reverse(name), url)
                with patch.object(HealthView, 'get', autospec=True, side_effect=HealthView.get) as get:
                    response = self.client.get(url)
                    self.assertEqual(get.call_args.args[1].version, version)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {'status': 'ok', 'service': 'OviAPI'})

    def test_options_exposes_the_health_description(self):
        for url in ('/api/health/', '/api/v1/health/'):
            with self.subTest(url=url):
                response = self.client.options(url)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(
                    response.json()['description'],
                    'Estado del proceso. No comprueba disponibilidad de PostgreSQL ni S3.',
                )
                self.assertEqual(set(response.headers['Allow'].split(', ')), {'GET', 'OPTIONS'})

    def test_health_does_not_accept_writes(self):
        for name in ('core:health', 'v1:health'):
            with self.subTest(name=name):
                response = self.client.post(reverse(name))
                self.assertEqual(response.status_code, 405)
                self.assertEqual(response.json()['code'], 'method_not_allowed')
                self.assertIn('GET', response.headers['Allow'])
                self.assertNotIn('POST', response.headers['Allow'])


@override_settings(ROOT_URLCONF=__name__)
class PaginationTests(SimpleTestCase):
    def test_default_and_requested_pages(self):
        url = '/api/test/items/'
        for query, first_id, last_id, next_page, previous_page in (
            ('', 1, 10, '?page=2', ''),
            ('?page=2', 11, 20, '?page=3', ''),
            ('?page=3', 21, 23, '', '?page=2'),
        ):
            with self.subTest(query=query):
                response = self.client.get(url + query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {
                    'count': 23,
                    'next': 'http://testserver' + url + next_page if next_page else None,
                    'previous': 'http://testserver' + url + previous_page if query else None,
                    'results': [{'id': number} for number in range(first_id, last_id + 1)],
                })

    def test_invalid_and_out_of_range_pages(self):
        for page in ('invalid', '0', '4'):
            with self.subTest(page=page):
                response = self.client.get('/api/test/items/', {'page': page})
                self.assertEqual(response.status_code, 404)
                self.assertEqual(response.json()['code'], 'not_found')


@override_settings(ROOT_URLCONF=__name__)
class APIErrorTests(SimpleTestCase):
    def assert_api_error(self, response, status, code, details=None):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.headers['Content-Type'], 'application/json')
        self.assertEqual(set(response.json()), {'code', 'message', 'details'})
        self.assertEqual(response.json()['code'], code)
        self.assertTrue(response.json()['message'])
        self.assertEqual(response.json()['details'], details)

    def test_validation_error_preserves_field_details(self):
        response = self.client.post('/api/test/errors/')
        self.assert_api_error(response, 400, 'bad_request', {'id': ['Valor inválido.']})

    def test_401_preserves_authentication_challenge(self):
        response = self.client.get('/api/test/basic/')
        self.assert_api_error(response, 401, 'not_authenticated')
        self.assertEqual(response.headers['WWW-Authenticate'], 'Basic realm="api"')

    def test_session_authentication_returns_403(self):
        response = self.client.get('/api/test/session/')
        self.assert_api_error(response, 403, 'permission_denied')

    @override_settings(DEBUG=True)
    def test_unknown_api_routes_get_json_in_debug_mode(self):
        for url in ('/api/v1/missing/', '/api/v2/health/'):
            with self.subTest(url=url):
                self.assert_api_error(self.client.get(url), 404, 'not_found')

    def test_404_outside_api_uses_django_response(self):
        response = self.client.get('/missing/')
        self.assertEqual(response.status_code, 404)
        self.assertTrue(response.headers['Content-Type'].startswith('text/html'))

    def test_internal_error_does_not_expose_trace_or_message(self):
        for debug in (True, False):
            with self.subTest(debug=debug), override_settings(DEBUG=debug):
                with self.assertLogs('django.request', level='ERROR'):
                    response = Client(raise_request_exception=False).get('/api/test/errors/')
                self.assert_api_error(response, 500, 'server_error')
                self.assertEqual(response.json()['message'], 'Ocurrió un error interno.')
                self.assertNotContains(response, 'Mensaje interno privado', status_code=500)
                self.assertNotContains(response, 'Traceback', status_code=500)
