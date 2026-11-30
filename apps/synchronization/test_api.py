from django.test import SimpleTestCase
from django.urls import resolve


class SynchronizationRoutesTests(SimpleTestCase):
    def test_issue_028_routes_are_registered(self):
        self.assertEqual(resolve("/api/v1/sync/authorization/").url_name, "sync-authorization")
        self.assertEqual(resolve("/api/v1/sync/operations/").url_name, "sync-operations")
        self.assertEqual(resolve("/api/v1/sync/operations/00000000-0000-4000-8000-000000000001/").url_name,
                         "sync-operation-receipt")
