from django.core.management import call_command
from django.core.management.base import CommandError
from django.test import TestCase, override_settings

from .models import CriaParto, EstanciaAnimal, FolioEstancia, Medicion, Operacion, Parto


class LoadD4PartoTests(TestCase):
    def test_loader_requires_confirmation(self):
        with self.assertRaises(CommandError):
            call_command("load_d4_parto")

    @override_settings(DEBUG=True)
    def test_loader_creates_one_synthetic_birth_and_is_repeatable_as_same_operation(self):
        call_command("load_d4_parto", confirm=True)
        call_command("load_d4_parto", confirm=True)

        self.assertEqual(Parto.objects.count(), 1)
        self.assertEqual(CriaParto.objects.count(), 2)
        self.assertEqual(EstanciaAnimal.objects.count(), 2)
        self.assertEqual(FolioEstancia.objects.count(), 2)
        self.assertEqual(Medicion.objects.count(), 2)
        self.assertEqual(Operacion.objects.count(), 1)

    @override_settings(DEBUG=False)
    def test_loader_is_blocked_in_production_settings(self):
        with self.assertRaises(CommandError):
            call_command("load_d4_parto", confirm=True)
