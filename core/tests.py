from django.test import SimpleTestCase
from django.urls import reverse


class HealthTests(SimpleTestCase):
    def test_health_is_available_without_authentication_or_database(self):
        response = self.client.get(reverse('core:health'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {'status': 'ok', 'service': 'OviAPI'})

    def test_health_does_not_accept_writes(self):
        response = self.client.post(reverse('core:health'))
        self.assertEqual(response.status_code, 405)
