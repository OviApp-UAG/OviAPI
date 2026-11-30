from unittest.mock import patch

from django.test import Client, SimpleTestCase, override_settings
from django.urls import path, reverse
from rest_framework.authentication import BasicAuthentication
from rest_framework.exceptions import APIException, ErrorDetail, PermissionDenied, Throttled, ValidationError
from rest_framework.generics import ListAPIView
from rest_framework.permissions import AllowAny, IsAuthenticated
from rest_framework.response import Response
from rest_framework.serializers import IntegerField, Serializer
from rest_framework.views import APIView

from config.urls import urlpatterns as production_urlpatterns
from apps.core.exceptions import (
    AnimalFolioConflict, IdempotencyConflict, ServiceUnavailable, StateConflict, VersionConflict,
)
from apps.core.views import HealthView


class ItemSerializer(Serializer):
    id = IntegerField()


class ItemList(ListAPIView):
    queryset = [{'id': number} for number in range(1, 104)]
    serializer_class = ItemSerializer
    permission_classes = [AllowAny]


class EmptyList(ItemList):
    queryset = []


class BasicProtectedView(APIView):
    authentication_classes = [BasicAuthentication]

    def get(self, request):
        return Response()


class SessionProtectedView(BasicProtectedView):
    authentication_classes = APIView.authentication_classes


class UnmappedConflict(APIException):
    status_code = 409
    default_code = 'ANIMAL_FOLIO_CONFLICT'


class ErrorView(APIView):
    permission_classes = [AllowAny]

    def post(self, request):
        request.data
        raise ValidationError({
            'crias': [{}, {
                'peso': [
                    ErrorDetail('Sensitivo', code='min_value'),
                    ErrorDetail('Sensitivo', code='invalid'),
                ],
                'non_field_errors': ['Sensitivo'],
            }],
            'non_field_errors': [ErrorDetail('Sensitivo', code='required')],
        })

    def get(self, request, kind):
        failures = {
            'internal': RuntimeError('Mensaje interno privado'),
            'state': StateConflict(),
            'version': VersionConflict(),
            'folio': AnimalFolioConflict({'folio': 'Dato privado'}, code='OVERRIDE'),
            'idempotency': IdempotencyConflict({'operation_id': 'Dato privado'}, code='OVERRIDE'),
            'unmapped-conflict': UnmappedConflict('Dato privado'),
            'unavailable': ServiceUnavailable(wait=13),
            'throttled': Throttled(wait=7),
            'forbidden': PermissionDenied(),
        }
        raise failures[kind]


class SuccessView(APIView):
    permission_classes = [AllowAny]

    def get(self, request, kind):
        if kind == 'empty':
            return Response(status=204)
        if kind == 'normalized':
            return Response({'success': True, 'data': ['único'], 'meta': {'request_id': 'old'}})
        return Response(None)


urlpatterns = [
    *production_urlpatterns,
    path('api/test/items/', ItemList.as_view()),
    path('api/test/empty/', EmptyList.as_view()),
    path('api/test/basic/', BasicProtectedView.as_view()),
    path('api/test/session/', SessionProtectedView.as_view()),
    path('api/test/errors/', ErrorView.as_view()),
    path('api/test/errors/<str:kind>/', ErrorView.as_view()),
    path('api/test/success/<str:kind>/', SuccessView.as_view()),
]


class APIAssertions:
    def assert_api_error(self, response, status, code):
        self.assertEqual(response.status_code, status)
        self.assertEqual(response.headers['Content-Type'], 'application/json')
        body = response.json()
        self.assertEqual(set(body), {'success', 'error', 'meta'})
        self.assertIs(body['success'], False)
        self.assertEqual(body['meta'], {'request_id': response.headers['X-Request-ID']})
        self.assertEqual(set(body['error']), {'code', 'message', 'details'})
        self.assertEqual(body['error']['code'], code)
        self.assertTrue(body['error']['message'])
        self.assertIsInstance(body['error']['details'], list)
        return body['error']


class HealthTests(APIAssertions, SimpleTestCase):
    def test_health_is_public_and_reports_the_negotiated_version(self):
        body = {'status': 'ok', 'service': 'OviAPI'}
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
                expected = body if version is None else {
                    'success': True, 'data': body, 'meta': {'request_id': response['X-Request-ID']},
                }
                self.assertEqual(response.json(), expected)

    def test_options_exposes_the_health_description(self):
        for url in ('/api/health/', '/api/v1/health/'):
            with self.subTest(url=url):
                response = self.client.options(url)
                self.assertEqual(response.status_code, 200)
                body = response.json()
                metadata = body.get('data', body)
                self.assertEqual(
                    metadata['description'],
                    'Estado del proceso. No comprueba disponibilidad de PostgreSQL ni S3.',
                )
                self.assertEqual(set(response['Allow'].split(', ')), {'GET', 'OPTIONS'})

    def test_health_does_not_accept_writes(self):
        for name in ('core:health', 'v1:health'):
            with self.subTest(name=name):
                response = self.client.post(reverse(name))
                self.assert_api_error(response, 405, 'METHOD_NOT_ALLOWED')
                self.assertEqual(set(response['Allow'].split(', ')), {'GET', 'OPTIONS'})


@override_settings(ROOT_URLCONF=__name__)
class PaginationTests(APIAssertions, SimpleTestCase):
    def test_default_and_limits(self):
        cases = (
            ('', 1, 25, 103, 5, 1, 25),
            ('?page_size=1', 1, 1, 103, 103, 1, 1),
            ('?page_size=100', 1, 100, 103, 2, 1, 100),
            ('?page=2&page_size=100', 2, 100, 103, 2, 101, 103),
        )
        for query, page, size, count, pages, first, last in cases:
            with self.subTest(query=query):
                response = self.client.get('/api/test/items/' + query)
                self.assertEqual(response.status_code, 200)
                self.assertEqual(response.json(), {
                    'success': True,
                    'data': [{'id': number} for number in range(first, last + 1)],
                    'meta': {
                        'request_id': response['X-Request-ID'],
                        'pagination': {
                            'page': page, 'page_size': size, 'total_items': count,
                            'total_pages': pages, 'has_next': page < pages, 'has_previous': page > 1,
                        },
                    },
                })

    def test_invalid_parameters(self):
        for query, field in (
            ('page=all', 'page'), ('page=last', 'page'), ('page=0', 'page'),
            ('page=-1', 'page'), ('page=1.5', 'page'), ('page=', 'page'),
            ('page=1&page=1', 'page'), ('page_size=101', 'page_size'),
            ('page_size=0', 'page_size'), ('unexpected=x', 'unexpected'),
        ):
            with self.subTest(query=query):
                response = self.client.get('/api/test/items/?' + query)
                error = self.assert_api_error(response, 400, 'VALIDATION_ERROR')
                self.assertEqual(error['details'][0]['field'], field)

    def test_empty_list_and_out_of_range(self):
        response = self.client.get('/api/test/empty/')
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data'], [])
        self.assertEqual(response.json()['meta']['pagination'], {
            'page': 1, 'page_size': 25, 'total_items': 0, 'total_pages': 1,
            'has_next': False, 'has_previous': False,
        })
        for url in ('/api/test/empty/?page=2', '/api/test/items/?page=6'):
            error = self.assert_api_error(self.client.get(url), 404, 'NOT_FOUND')
            self.assertEqual(error['details'], [])


@override_settings(ROOT_URLCONF=__name__)
class APIErrorTests(APIAssertions, SimpleTestCase):
    def test_conflicts_use_distinct_codes_and_safe_catalog_details(self):
        cases = (
            ('version', 'VERSION_CONFLICT', 'El registro cambió. Revisa su versión actual.', []),
            ('state', 'STATE_CONFLICT', 'El estado actual impide la operación.', []),
            (
                'folio', 'ANIMAL_FOLIO_CONFLICT', 'El folio ya está registrado en este rancho.',
                [{'field': 'folio', 'code': 'ALREADY_EXISTS', 'message': 'Elige otro folio.'}],
            ),
            (
                'idempotency', 'IDEMPOTENCY_CONFLICT', 'Esta operación ya fue recibida con otro contenido.',
                [],
            ),
        )
        for kind, code, message, details in cases:
            with self.subTest(kind=kind):
                response = self.client.get(f'/api/test/errors/{kind}/', HTTP_X_REQUEST_ID='Dato privado')
                self.assertEqual(self.assert_api_error(response, 409, code), {
                    'code': code, 'message': message, 'details': details,
                })
                self.assertNotEqual(response.headers['X-Request-ID'], 'Dato privado')

    def test_unmapped_conflict_does_not_infer_a_business_code_or_expose_detail(self):
        response = self.client.get('/api/test/errors/unmapped-conflict/')
        self.assertEqual(self.assert_api_error(response, 409, 'CONFLICT'), {
            'code': 'CONFLICT',
            'message': 'La solicitud no se pudo completar por un conflicto.',
            'details': [],
        })
        self.assertTrue(response.headers['X-Request-ID'])
        self.assertNotContains(response, 'Dato privado', status_code=409)

    def test_nested_validation_preserves_paths_and_replaces_raw_messages(self):
        response = self.client.post('/api/test/errors/', {}, content_type='application/json')
        error = self.assert_api_error(response, 400, 'VALIDATION_ERROR')
        self.assertCountEqual(
            [(detail['field'], detail['code']) for detail in error['details']],
            [('crias[1].peso', 'OUT_OF_RANGE'), ('crias[1].peso', 'INVALID_VALUE'),
             ('crias[1]', 'INVALID_VALUE'), (None, 'REQUIRED')],
        )
        for detail in error['details']:
            self.assertEqual(set(detail), {'field', 'code', 'message'})
        self.assertNotContains(response, 'Sensitivo', status_code=400)

    def test_malformed_json_has_distinct_code(self):
        response = self.client.post('/api/test/errors/', '{"privado":', content_type='application/json')
        self.assertEqual(self.assert_api_error(response, 400, 'INVALID_REQUEST')['details'], [])

    def test_authentication_and_permission_preserve_status(self):
        response = self.client.get('/api/test/basic/')
        self.assert_api_error(response, 401, 'AUTHENTICATION_REQUIRED')
        self.assertEqual(response['WWW-Authenticate'], 'Basic realm="api"')
        response = self.client.get('/api/test/session/')
        self.assert_api_error(response, 401, 'AUTHENTICATION_REQUIRED')
        self.assertEqual(response['WWW-Authenticate'], 'Bearer')
        self.assert_api_error(self.client.get('/api/test/errors/forbidden/'), 403, 'PERMISSION_DENIED')

    def test_conflict_unavailability_and_retry_headers(self):
        for kind, status, code, wait in (
            ('state', 409, 'STATE_CONFLICT', None),
            ('unavailable', 503, 'SERVICE_UNAVAILABLE', '13'),
            ('throttled', 429, 'RATE_LIMITED', '7'),
        ):
            with self.subTest(kind=kind):
                response = self.client.get(f'/api/test/errors/{kind}/')
                self.assert_api_error(response, status, code)
                self.assertEqual(response.headers.get('Retry-After'), wait)

    def test_success_id_is_generated_and_no_double_wrapping(self):
        first = self.client.get('/api/test/success/normalized/', HTTP_X_REQUEST_ID='untrusted')
        self.assertEqual(first.json(), {
            'success': True, 'data': ['único'], 'meta': {'request_id': first['X-Request-ID']},
        })
        self.assertNotEqual(first['X-Request-ID'], 'untrusted')
        second = self.client.get('/api/test/success/null/')
        self.assertIsNone(second.json()['data'])
        self.assertNotEqual(second['X-Request-ID'], first['X-Request-ID'])
        empty = self.client.get('/api/test/success/empty/')
        self.assertEqual(empty.status_code, 204)
        self.assertEqual(empty.content, b'')
        self.assertTrue(empty['X-Request-ID'])

    @override_settings(DEBUG=True)
    def test_unknown_api_routes_get_json(self):
        for url in ('/api/v1/missing/', '/api/v2/health/'):
            self.assert_api_error(self.client.get(url), 404, 'NOT_FOUND')

    def test_404_outside_api_uses_django_response(self):
        response = self.client.get('/missing/')
        self.assertEqual(response.status_code, 404)
        self.assertTrue(response['Content-Type'].startswith('text/html'))
        self.assertNotIn('X-Request-ID', response)

    def test_internal_error_does_not_expose_trace_or_message(self):
        for debug in (True, False):
            with self.subTest(debug=debug), override_settings(DEBUG=debug):
                with self.assertLogs('apps.core.exceptions', level='ERROR') as logs:
                    response = Client(raise_request_exception=False).get('/api/test/errors/internal/')
                error = self.assert_api_error(response, 500, 'INTERNAL_ERROR')
                self.assertEqual(error['details'], [])
                self.assertIn(response['X-Request-ID'], logs.output[0])
                self.assertNotContains(response, 'Mensaje interno privado', status_code=500)
                self.assertNotContains(response, 'Traceback', status_code=500)
