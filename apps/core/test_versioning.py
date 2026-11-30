import os
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier
from unittest import skipUnless

from django.db import connection, connections, models, transaction
from django.test import SimpleTestCase, TransactionTestCase, override_settings
from django.urls import path
from rest_framework.permissions import AllowAny
from rest_framework.response import Response
from rest_framework.serializers import CharField, Serializer
from rest_framework.test import APIClient
from rest_framework.views import APIView

from apps.core.tests import APIAssertions
from apps.core.versioning import BaseVersionField, VersionedModel, update_versioned


class VersionedTestRecord(VersionedModel):
    value = models.CharField(max_length=40)

    class Meta:
        app_label = 'api003_test'
        db_table = 'api003_test_versioned_record'


class VersionedEdit(Serializer):
    base_version = BaseVersionField(write_only=True)
    value = CharField(max_length=40, required=False)


class VersionedTestView(APIView):
    permission_classes = [AllowAny]

    def patch(self, request, pk):
        serializer = VersionedEdit(data=request.data)
        serializer.is_valid(raise_exception=True)
        changes = dict(serializer.validated_data)
        base_version = changes.pop('base_version')
        record = update_versioned(
            VersionedTestRecord.objects.all(), pk, base_version=base_version, changes=changes,
        )
        return Response({'value': record.value, 'version': record.version})


urlpatterns = [path('api/test/versioned/<int:pk>/', VersionedTestView.as_view())]


@override_settings(ROOT_URLCONF=__name__)
class BaseVersionTests(APIAssertions, SimpleTestCase):
    def test_missing_or_invalid_base_version_returns_400_before_database_access(self):
        for data, code in (
            ({}, 'REQUIRED'), ({'base_version': None}, 'INVALID_FORMAT'),
            ({'base_version': '1'}, 'INVALID_FORMAT'), ({'base_version': True}, 'INVALID_FORMAT'),
            ({'base_version': 1.0}, 'INVALID_FORMAT'), ({'base_version': 0}, 'OUT_OF_RANGE'),
            ({'base_version': -1}, 'OUT_OF_RANGE'),
        ):
            with self.subTest(data=data):
                response = APIClient().patch('/api/test/versioned/1/', data, format='json')
                error = self.assert_api_error(response, 400, 'VALIDATION_ERROR')
                self.assertEqual(error['details'][0]['field'], 'base_version')
                self.assertEqual(error['details'][0]['code'], code)


RUN_POSTGRES_VERSION_TESTS = os.getenv('OVIAPI_RUN_POSTGRES_VERSION_TESTS') == '1'


@skipUnless(RUN_POSTGRES_VERSION_TESTS, 'Requiere PostgreSQL de pruebas.')
@override_settings(ROOT_URLCONF=__name__)
class PostgreSQLVersionTests(APIAssertions, TransactionTestCase):
    databases = {'default'} if RUN_POSTGRES_VERSION_TESTS else set()

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        if connection.vendor != 'postgresql':
            raise AssertionError('La prueba de concurrencia requiere PostgreSQL.')
        with connection.schema_editor() as schema:
            schema.create_model(VersionedTestRecord)

    @classmethod
    def tearDownClass(cls):
        try:
            with connection.schema_editor() as schema:
                schema.delete_model(VersionedTestRecord)
        finally:
            super().tearDownClass()

    def setUp(self):
        self.record = VersionedTestRecord.objects.create(value='inicial')
        self.url = f'/api/test/versioned/{self.record.pk}/'

    def test_only_one_concurrent_write_commits(self):
        start = Barrier(2, timeout=15)

        def write(value):
            try:
                with transaction.atomic():
                    with connection.cursor() as cursor:
                        cursor.execute("SET LOCAL lock_timeout = '15s'")
                        cursor.execute('SELECT pg_backend_pid()')
                        backend_pid = cursor.fetchone()[0]
                    start.wait()
                    response = APIClient().patch(
                        self.url, {'base_version': 1, 'value': value}, format='json',
                    )
                return backend_pid, value, response
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(write, value) for value in ('primero', 'segundo')]
            outcomes = [future.result(timeout=30) for future in futures]

        self.assertEqual(len({pid for pid, _, _ in outcomes}), 2)
        self.assertCountEqual([result.status_code for _, _, result in outcomes], [200, 409])
        for _, value, response in outcomes:
            if response.status_code == 200:
                self.assertEqual(response.json()['data'], {'value': value, 'version': 2})
                self.record.refresh_from_db()
                self.assertEqual((self.record.value, self.record.version), (value, 2))
            else:
                error = self.assert_api_error(response, 409, 'VERSION_CONFLICT')
                self.assertEqual(error['details'], [])

    def test_no_effective_change_keeps_version(self):
        self.assertEqual(self.record.version, 1)
        response = APIClient().patch(
            self.url, {'base_version': 1, 'value': 'inicial'}, format='json',
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['data']['version'], 1)
        self.record.refresh_from_db()
        self.assertEqual(self.record.version, 1)
