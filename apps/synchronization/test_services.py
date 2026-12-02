from django.test import SimpleTestCase, TransactionTestCase
from django.db import connection, transaction

from .services import fingerprint_payload


class FingerprintTests(SimpleTestCase):
    def test_canonical_fingerprint_ignores_mapping_order(self):
        self.assertEqual(fingerprint_payload({"a": 1, "b": 2}), fingerprint_payload({"b": 2, "a": 1}))

    def test_content_change_changes_fingerprint(self):
        self.assertNotEqual(fingerprint_payload({"a": 1}), fingerprint_payload({"a": 2}))


class PostgreSQLTransactionCapabilityTests(TransactionTestCase):
    def test_test_database_supports_real_postgresql_transactions(self):
        self.assertEqual(connection.vendor, "postgresql")
        with self.assertRaises(RuntimeError):
            with transaction.atomic():
                with connection.cursor() as cursor:
                    cursor.execute("SELECT 1")
                    self.assertEqual(cursor.fetchone()[0], 1)
                raise RuntimeError("rollback probe")
