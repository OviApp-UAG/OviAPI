from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from itertools import count
from threading import Barrier
from uuid import uuid4

from django.db import connections, transaction
from django.test import TestCase, TransactionTestCase
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.accounts.sensitive_action_policy import (
    ActingIdentity, ActingSession, ActingSessionState, EvidenceOrigin, Factor, Freshness,
    OperationGrant, ReinforcedEvidence,
)
from apps.commercial.models import Offer
from apps.core.domain import ranch_today
from apps.core.exceptions import StateConflict
from apps.core.test_integrated_domains import seed_animal, seed_owner as seed_integrated_owner
from apps.health.services import external_exit
from apps.ranches.services import lock_ranch
from .models import EstanciaAnimal
from .movement_models import TransferProposal
from .projections import pending_transfers
from .transfers import act, prepare, reserved_animals


_owner_numbers = count(100)


def seed_owner():
    return seed_integrated_owner(phone=f'+1415555{next(_owner_numbers):04d}')


class VerifiedTestContext:
    def __init__(self, actor, factor=Factor.AUTHENTICATOR_TOTP):
        self.identity = ActingIdentity(actor.public_id, uuid4())
        self.factor = factor

    def acting_session(self):
        return ActingSession(self.identity, ActingSessionState.ACTIVE)

    def grant_for(self, identity, operation):
        return OperationGrant(identity, operation)

    def evidence_for(self, identity):
        return ReinforcedEvidence(identity, self.factor, EvidenceOrigin.REAUTHENTICATION, Freshness.CURRENT)


class TransferTests(TestCase):
    def setUp(self):
        self.seller, self.origin = seed_owner()
        self.buyer, self.destination = seed_owner()
        self.animal, self.stay = seed_animal(self.seller, self.origin)
        self.delivery = min(ranch_today(self.origin), ranch_today(self.destination))
        self.versions = [{'animal_id': self.animal.pk, 'version': self.animal.version}]
        self.proposal = self.draft()

    def draft(self):
        result = prepare(self.seller, self.origin.pk, {
            'operation_id': uuid4(), 'animal_ids': [row['animal_id'] for row in self.versions],
            'versiones_origen': self.versions, 'destino_ranch_id': self.destination.pk,
            'fecha_entrega': self.delivery, 'motivo': 'Traslado de prueba',
        }, uuid4())
        return TransferProposal.objects.get(pk=result['id'])

    def confirm(self, context=None, proposal=None):
        return act(self.seller, self.origin.pk, (proposal or self.proposal).pk, 'confirm', {
            'operation_id': uuid4(), 'base_version': 1, 'versiones_origen': self.versions,
            'alertas_reconocidas': [],
        }, uuid4(), context=context)

    def accept(self, *, folio='NEW', actor=None, ranch=None):
        actor = actor or self.buyer
        ranch = ranch or self.destination
        return act(actor, ranch.pk, self.proposal.pk, 'accept', {
            'operation_id': uuid4(), 'base_version': 2, 'versiones_origen': self.versions,
            'alertas_reconocidas': [], 'fecha_entrega': self.delivery,
            'folios_destino': [{'animal_id': self.animal.pk, 'folio': folio}],
        }, uuid4(), context=VerifiedTestContext(actor))

    def test_password_and_missing_context_fail_closed(self):
        for context in (None, VerifiedTestContext(self.seller, Factor.PASSWORD), VerifiedTestContext(self.buyer)):
            with self.assertRaises(PermissionDenied):
                self.confirm(context)
        self.proposal.refresh_from_db()
        self.assertEqual(self.proposal.status, 'DRAFT')

    def test_reservation_blocks_second_proposal_and_external_exit(self):
        competing = self.draft()
        context = VerifiedTestContext(self.seller)
        self.confirm(context)
        with self.assertRaises(StateConflict):
            self.confirm(context, competing)
        with self.assertRaises(StateConflict):
            external_exit(self.seller, self.origin, {
                'animal_ids': [self.animal.pk], 'versiones_origen': self.versions,
                'tipo': 'DONATION', 'motivo': 'Donación', 'fecha_efectiva': self.delivery,
            }, uuid4())
        self.stay.refresh_from_db()
        self.assertEqual(self.stay.status, 'OPEN')

    def test_destination_owner_accepts_and_preserves_identity_and_period(self):
        offer = Offer.objects.create(
            ranch=self.origin, animal=self.animal, stay=self.stay, status='PAUSED',
            description='Oferta sintética', municipality='Zapopan', contact_channel='EMAIL',
            contact_value='qa@example.test',
        )
        self.confirm(VerifiedTestContext(self.seller))
        with self.assertRaises(NotFound):
            self.accept(actor=self.seller, ranch=self.origin)
        result = self.accept()
        self.stay.refresh_from_db()
        self.animal.refresh_from_db()
        self.assertEqual(self.stay.exit_date, self.delivery)
        self.assertEqual(self.stay.folios.get().status, 'RETIRED')
        self.assertEqual(self.animal.version, 2)
        current = EstanciaAnimal.objects.get(animal=self.animal, status='OPEN')
        self.assertEqual(current.ranch_id, self.destination.pk)
        self.assertEqual(current.folios.get().folio, 'NEW')
        self.assertEqual(result['accepted_animal_ids'], [str(self.animal.pk)])
        offer.refresh_from_db()
        self.assertEqual((offer.status, offer.closure_kind), ('CLOSED', 'EXIT'))

    def test_inventory_keeps_reservation_visible_until_instant_of_expiry(self):
        self.confirm(VerifiedTestContext(self.seller))
        TransferProposal.objects.filter(pk=self.proposal.pk).update(expires_at=timezone.now() + timedelta(seconds=1))
        self.assertIn(self.animal.pk, pending_transfers(self.origin.pk, ranch_today(self.origin), self.origin.timezone))

    def test_backdated_transfer_cannot_end_origin_folio_before_its_start(self):
        self.delivery -= timedelta(days=1)
        self.proposal = self.draft()
        self.stay.folios.update(valid_from=timezone.now())
        self.confirm(VerifiedTestContext(self.seller))

        with self.assertRaises(StateConflict):
            self.accept()

        self.stay.refresh_from_db()
        self.assertEqual(self.stay.status, 'OPEN')
        self.assertEqual(self.stay.folios.get().status, 'EFFECTIVE')

    def test_lot_requires_explicit_reduction_and_preserves_unaccepted_stay(self):
        second, second_stay = seed_animal(self.seller, self.origin, 'SECOND')
        self.versions.append({'animal_id': second.pk, 'version': 1})
        self.proposal = self.draft()
        self.confirm(VerifiedTestContext(self.seller))
        with self.assertRaises(ValidationError):
            self.accept()
        data = {
            'operation_id': uuid4(), 'base_version': 2, 'versiones_origen': self.versions,
            'alertas_reconocidas': [], 'fecha_entrega': self.delivery, 'aceptar_lote_reducido': True,
            'folios_destino': [{'animal_id': self.animal.pk, 'folio': 'NEW'}],
        }
        result = act(self.buyer, self.destination.pk, self.proposal.pk, 'accept', data, uuid4(),
                     context=VerifiedTestContext(self.buyer))
        second_stay.refresh_from_db()
        self.assertEqual(second_stay.status, 'OPEN')
        self.assertFalse(reserved_animals([second.pk], timezone.now()))
        self.assertEqual(result['accepted_animal_ids'], [str(self.animal.pk)])

    def test_conflict_rolls_back_and_expired_reservation_releases(self):
        seed_animal(self.buyer, self.destination, 'NEW')
        self.confirm(VerifiedTestContext(self.seller))
        with self.assertRaises(StateConflict):
            self.accept(folio='new')
        self.stay.refresh_from_db()
        self.assertEqual(self.stay.status, 'OPEN')
        TransferProposal.objects.filter(pk=self.proposal.pk).update(expires_at=timezone.now() - timedelta(seconds=1))
        self.assertFalse(reserved_animals([self.animal.pk], timezone.now()))
        with self.assertRaises(StateConflict):
            self.accept(folio='UNUSED')

class TransferConcurrencyTests(TransactionTestCase):
    def test_competing_confirmation_and_exit_commit_only_one(self):
        seller, origin = seed_owner()
        buyer, destination = seed_owner()
        animal, stay = seed_animal(seller, origin)
        versions = [{'animal_id': animal.pk, 'version': 1}]
        delivery = min(ranch_today(origin), ranch_today(destination))
        proposal = prepare(seller, origin.pk, {
            'operation_id': uuid4(), 'animal_ids': [animal.pk], 'versiones_origen': versions,
            'destino_ranch_id': destination.pk, 'fecha_entrega': delivery, 'motivo': 'Traslado concurrencia',
        }, uuid4())
        gate = Barrier(2)

        def confirm():
            return act(seller, origin.pk, proposal['id'], 'confirm', {
                'operation_id': uuid4(), 'base_version': 1, 'versiones_origen': versions, 'alertas_reconocidas': [],
            }, uuid4(), context=VerifiedTestContext(seller))

        def exit_ranch():
            with transaction.atomic():
                ranch = lock_ranch(origin.pk)
                return external_exit(seller, ranch, {
                    'animal_ids': [animal.pk], 'versiones_origen': versions, 'tipo': 'DONATION',
                    'motivo': 'Donación por prueba', 'fecha_efectiva': delivery, 'responsable_id': seller.public_id,
                }, uuid4())

        def execute(callback):
            try:
                gate.wait(timeout=10)
                callback()
                return True
            except StateConflict:
                return False
            finally:
                connections.close_all()

        with ThreadPoolExecutor(max_workers=2) as workers:
            confirmed, exited = workers.map(execute, (confirm, exit_ranch))
        self.assertNotEqual(confirmed, exited)
        stay.refresh_from_db()
        self.assertEqual(stay.status, 'OPEN' if confirmed else 'CLOSED')
