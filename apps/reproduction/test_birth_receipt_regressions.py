"""Regression cases written during the independent review; execution is user-owned."""
from django.test import TestCase
from apps.reproduction.test_parto_atomico import BaseParto, ficha
from apps.reproduction.models import Parto, CriaParto
from apps.synchronization.models import Operacion
from apps.auditing.models import Auditoria


class DurableBirthReceiptTests(BaseParto, TestCase):
    def setUp(self):
        self.preparar()

    def test_known_failure_keeps_only_one_safe_receipt_and_audit(self):
        body = self.cuerpo([ficha('QA-MADRE-001')])
        first = self.enviar(body)
        self.assertEqual(first.status_code, 409, first.content)
        receipt = first.json()['meta']['receipt']
        self.assertEqual(receipt['status'], 'CONFLICT')
        operation = Operacion.objects.get(author=self.duena, operation_id=body['operation_id'])
        self.assertEqual(operation.safe_error['code'], 'ANIMAL_FOLIO_CONFLICT')
        self.assertEqual(Auditoria.objects.filter(operation=operation).count(), 1)
        self.assertFalse(Parto.objects.exists())
        self.assertFalse(CriaParto.objects.exists())
        replay = self.enviar(body)
        self.assertEqual(replay.status_code, 409, replay.content)
        self.assertEqual(replay.json()['meta']['receipt'], receipt)
        self.assertEqual(Operacion.objects.filter(operation_id=body['operation_id']).count(), 1)
        self.assertEqual(Auditoria.objects.filter(operation=operation).count(), 1)

    def test_rejected_identity_cannot_be_reused_for_a_corrected_capture(self):
        body = self.cuerpo([ficha('QA-MADRE-001')])
        self.assertEqual(self.enviar(body).status_code, 409)
        body['crias'][0]['folio'] = 'QA-CRIA-VALIDA'
        replay = self.enviar(body)
        self.assertEqual(replay.status_code, 409, replay.content)
        self.assertEqual(replay.json()['error']['code'], 'IDEMPOTENCY_CONFLICT')
        self.assertFalse(Parto.objects.exists())
