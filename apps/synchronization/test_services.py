from django.test import SimpleTestCase
from .services import fingerprint_payload


class FingerprintTests(SimpleTestCase):
    def test_canonical_fingerprint_ignores_mapping_order(self):
        self.assertEqual(fingerprint_payload({"a": 1, "b": 2}), fingerprint_payload({"b": 2, "a": 1}))

    def test_content_change_changes_fingerprint(self):
        self.assertNotEqual(fingerprint_payload({"a": 1}), fingerprint_payload({"a": 2}))
