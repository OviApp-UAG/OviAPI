from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from unittest.mock import Mock
from uuid import uuid4

from django.test import SimpleTestCase
from django.urls import Resolver404, resolve

from .contact_security import (
    ActingSession,
    AdapterUnavailable,
    AlternativeEvidence,
    AlternativeRecoveryPolicy,
    Challenge,
    ChallengeBinding,
    ChallengeState,
    ContactChangeRequest,
    EvidenceOrigin,
    ProofResult,
    ProofVerifier,
    Purpose,
    Reauthentication,
    RecoveryMethod,
    RecoveryRequest,
    RevocationCapability,
    VerifiedEmailLookup,
)


class ContactSecurityTests(SimpleTestCase):
    """Test the in-memory rules with fictional identities and trusted doubles."""

    def setUp(self):
        self.issued_at = datetime(2026, 1, 1, tzinfo=timezone.utc)
        self.now = self.issued_at + timedelta(minutes=1)
        self.user_id = uuid4()
        self.acting_session = ActingSession(self.user_id, uuid4())
        self.reauthentication = Reauthentication(
            user_id=self.user_id,
            session_id=self.acting_session.session_id,
            origin=EvidenceOrigin.REAUTHENTICATION,
            authenticated_at=self.now,
            independent_factor_verified=True,
        )
        self.destination_id = uuid4()
        self.binding = ChallengeBinding(
            uuid4(), self.user_id, Purpose.RECOVERY, self.destination_id, RecoveryMethod.VERIFIED_EMAIL,
        )
        self.challenge = Challenge(self.binding, self.issued_at)
        self.recovery = RecoveryRequest(self.user_id, RecoveryMethod.VERIFIED_EMAIL, self.challenge)

        self.email_lookup = Mock(spec=VerifiedEmailLookup)
        self.email_lookup.verified_email_destination.return_value = self.destination_id
        self.verifier = Mock(spec=ProofVerifier)
        self.verifier.verifies.return_value = True
        self.revocation = Mock(spec=RevocationCapability)
        self.revocation.can_revoke_account_sessions.return_value = True

    def evaluate_recovery(self, request=None, binding=None, now=None):
        return (request or self.recovery).evaluate(
            binding or self.binding, now or self.now, email_lookup=self.email_lookup,
            verifier=self.verifier, revocation=self.revocation,
        )

    def contact_change(self, kind=Purpose.CHANGE_EMAIL):
        binding = replace(self.binding, purpose=kind, recovery_method=None)
        return ContactChangeRequest(
            self.user_id, kind, self.destination_id, Challenge(binding, self.issued_at),
        )

    def recovery_for_method(self, method):
        binding = replace(self.binding, challenge_id=uuid4(), recovery_method=method)
        return RecoveryRequest(self.user_id, method, Challenge(binding, self.issued_at))

    def test_proof_is_confirmed_only_for_original_identity(self):
        foreign_request = replace(self.recovery, user_id=uuid4())
        self.assertIs(self.evaluate_recovery(request=foreign_request), ProofResult.REJECTED)
        self.verifier.verifies.assert_not_called()

        self.assertIs(self.evaluate_recovery(), ProofResult.PROOF_VERIFIED)
        self.assertEqual(self.recovery.user_id, self.user_id)
        self.email_lookup.verified_email_destination.assert_called_once_with(self.user_id, self.issued_at)
        self.verifier.verifies.assert_called_once_with(self.binding)
        self.revocation.can_revoke_account_sessions.assert_called_once_with(self.user_id)

    def test_sms_alone_cannot_recover_identity_even_with_positive_verifier(self):
        request = self.recovery_for_method(RecoveryMethod.PHONE_SMS)
        policy = Mock(spec=AlternativeRecoveryPolicy)
        policy.evaluate_evidence.return_value = AlternativeEvidence.INDEPENDENT_EVIDENCE_VERIFIED
        self.assertIs(
            request.evaluate(
                request.challenge.binding, self.now, email_lookup=self.email_lookup,
                verifier=self.verifier, alternative_policy=policy, revocation=self.revocation,
            ),
            ProofResult.REJECTED,
        )
        self.verifier.verifies.assert_not_called()
        policy.evaluate_evidence.assert_not_called()

    def test_unverified_or_replaced_email_cannot_recover_identity(self):
        for destination in (None, uuid4()):
            with self.subTest(destination=destination):
                self.email_lookup.verified_email_destination.return_value = destination
                self.assertIs(self.evaluate_recovery(), ProofResult.REJECTED)
        self.verifier.verifies.assert_not_called()

    def test_alternative_needs_explicit_policy_and_sufficient_evidence(self):
        request = self.recovery_for_method(RecoveryMethod.AUTHORIZED_ALTERNATIVE)
        binding = request.challenge.binding
        self.assertIs(self.evaluate_recovery(request=request, binding=binding), ProofResult.REJECTED)
        policy = Mock(spec=AlternativeRecoveryPolicy)
        for result in (AlternativeEvidence.INSUFFICIENT, True):
            policy.evaluate_evidence.return_value = result
            self.assertIs(
                request.evaluate(binding, self.now, alternative_policy=policy, revocation=self.revocation),
                ProofResult.REJECTED,
            )
        self.assertEqual(request.challenge.attempts, 2)
        policy.evaluate_evidence.return_value = AlternativeEvidence.INDEPENDENT_EVIDENCE_VERIFIED
        self.assertIs(
            request.evaluate(binding, self.now, alternative_policy=policy, revocation=self.revocation),
            ProofResult.PROOF_VERIFIED,
        )
        self.verifier.verifies.assert_not_called()

    def test_recovery_method_cannot_be_swapped_in_either_direction(self):
        policy = Mock(spec=AlternativeRecoveryPolicy)
        policy.evaluate_evidence.return_value = AlternativeEvidence.INDEPENDENT_EVIDENCE_VERIFIED
        alternative = self.recovery_for_method(RecoveryMethod.AUTHORIZED_ALTERNATIVE)
        for original, other_method in (
            (self.recovery, RecoveryMethod.AUTHORIZED_ALTERNATIVE),
            (alternative, RecoveryMethod.VERIFIED_EMAIL),
        ):
            with self.subTest(original_method=original.method):
                request = replace(original, method=other_method)
                issued_binding = original.challenge.binding
                altered_binding = replace(issued_binding, recovery_method=other_method)
                for binding in (issued_binding, altered_binding):
                    self.assertIs(
                        request.evaluate(
                            binding, self.now, email_lookup=self.email_lookup, verifier=self.verifier,
                            alternative_policy=policy, revocation=self.revocation,
                        ),
                        ProofResult.REJECTED,
                    )
                self.assertEqual(original.challenge.attempts, 0)
                self.assertIs(original.challenge.state, ChallengeState.PENDING)
        self.email_lookup.verified_email_destination.assert_not_called()
        self.verifier.verifies.assert_not_called()
        policy.evaluate_evidence.assert_not_called()
        self.revocation.can_revoke_account_sessions.assert_not_called()

    def test_wrong_account_purpose_destination_or_challenge_id_is_rejected(self):
        for binding in (
            replace(self.binding, user_id=uuid4()),
            replace(self.binding, purpose=Purpose.CHANGE_EMAIL),
            replace(self.binding, destination_id=uuid4()),
            replace(self.binding, challenge_id=uuid4()),
        ):
            with self.subTest(binding=binding):
                self.assertIs(self.evaluate_recovery(binding=binding), ProofResult.REJECTED)
        self.assertEqual(self.challenge.attempts, 0)
        self.verifier.verifies.assert_not_called()

    def test_expiry_at_ten_minutes_is_terminal(self):
        expiry = self.issued_at + timedelta(minutes=10)
        self.verifier.verifies.return_value = False
        self.assertIs(self.evaluate_recovery(now=expiry - timedelta(microseconds=1)), ProofResult.REJECTED)
        self.assertEqual(self.challenge.attempts, 1)
        self.verifier.verifies.reset_mock()
        self.assertIs(self.evaluate_recovery(now=expiry), ProofResult.REJECTED)
        self.assertIs(self.challenge.state, ChallengeState.EXPIRED)
        self.assertIs(self.evaluate_recovery(now=expiry + timedelta(microseconds=1)), ProofResult.REJECTED)
        self.assertIs(self.evaluate_recovery(), ProofResult.REJECTED)
        self.verifier.verifies.assert_not_called()

    def test_challenge_cannot_be_used_before_issuance(self):
        self.assertIs(
            self.evaluate_recovery(now=self.issued_at - timedelta(seconds=1)),
            ProofResult.REJECTED,
        )
        self.verifier.verifies.assert_not_called()

    def test_confirmation_consumes_challenge_once_even_for_simultaneous_attempts(self):
        with ThreadPoolExecutor(max_workers=2) as executor:
            results = list(executor.map(lambda _: self.evaluate_recovery(), range(2)))
        self.assertCountEqual(results, [ProofResult.PROOF_VERIFIED, ProofResult.REJECTED])
        self.assertIs(self.challenge.state, ChallengeState.CONSUMED)
        self.assertIs(self.evaluate_recovery(), ProofResult.REJECTED)
        self.verifier.verifies.assert_called_once()

    def test_five_failed_attempts_prevent_later_confirmation(self):
        self.verifier.verifies.return_value = False
        for attempt in range(1, 6):
            self.assertIs(self.evaluate_recovery(), ProofResult.REJECTED)
            self.assertEqual(self.challenge.attempts, attempt)
        self.assertIs(self.challenge.state, ChallengeState.REJECTED)
        self.verifier.verifies.return_value = True
        self.assertIs(self.evaluate_recovery(), ProofResult.REJECTED)
        self.assertEqual(self.verifier.verifies.call_count, 5)

    def test_contact_change_requires_recent_session_bound_independent_factor(self):
        request = self.contact_change()
        for evidence in (
            None,
            replace(self.reauthentication, authenticated_at=self.now - timedelta(minutes=5, microseconds=1)),
            replace(self.reauthentication, independent_factor_verified=False),
            replace(self.reauthentication, user_id=uuid4()),
            replace(self.reauthentication, authenticated_at=self.now + timedelta(seconds=1)),
            replace(self.reauthentication, authenticated_at=self.now.replace(tzinfo=None)),
            replace(self.reauthentication, origin=EvidenceOrigin.REFRESH),
            replace(self.reauthentication, origin=EvidenceOrigin.UNKNOWN),
            replace(self.reauthentication, origin=None),
            replace(self.reauthentication, session_id=None),
        ):
            with self.subTest(evidence=evidence):
                self.assertIs(
                    request.evaluate(
                        request.challenge.binding, self.now,
                        acting_session=self.acting_session, reauthentication=evidence,
                        verifier=self.verifier, revocation=self.revocation,
                    ),
                    ProofResult.REJECTED,
                )
        self.verifier.verifies.assert_not_called()

    def test_contact_change_requires_the_acting_session_even_for_the_same_account(self):
        request = self.contact_change()
        for session in (
            None,
            replace(self.acting_session, session_id=None),
            replace(self.acting_session, session_id=str(self.acting_session.session_id)),
            replace(self.acting_session, session_id=uuid4()),
            replace(self.acting_session, user_id=uuid4()),
        ):
            with self.subTest(session=session):
                self.assertIs(
                    request.evaluate(
                        request.challenge.binding, self.now, acting_session=session,
                        reauthentication=self.reauthentication,
                        verifier=self.verifier, revocation=self.revocation,
                    ),
                    ProofResult.REJECTED,
                )
        self.assertIs(request.challenge.state, ChallengeState.PENDING)
        self.assertEqual(request.challenge.attempts, 0)
        self.verifier.verifies.assert_not_called()
        self.revocation.can_revoke_account_sessions.assert_not_called()
        self.assertIs(
            request.evaluate(
                request.challenge.binding, self.now, acting_session=self.acting_session,
                reauthentication=self.reauthentication,
                verifier=self.verifier, revocation=self.revocation,
            ),
            ProofResult.PROOF_VERIFIED,
        )
        self.assertIs(request.challenge.state, ChallengeState.CONSUMED)

    def test_contact_change_still_enforces_binding_expiration_and_attempts(self):
        request = self.contact_change()
        binding = request.challenge.binding

        def evaluate(candidate, now=self.now):
            return request.evaluate(
                candidate, now, acting_session=self.acting_session,
                reauthentication=replace(self.reauthentication, authenticated_at=now),
                verifier=self.verifier, revocation=self.revocation,
            )

        for wrong in (replace(binding, purpose=Purpose.CHANGE_PHONE), replace(binding, destination_id=uuid4())):
            self.assertIs(evaluate(wrong), ProofResult.REJECTED)
        self.assertEqual(request.challenge.attempts, 0)
        self.verifier.verifies.assert_not_called()

        self.verifier.verifies.return_value = False
        for attempt in range(1, 6):
            self.assertIs(evaluate(binding), ProofResult.REJECTED)
            self.assertEqual(request.challenge.attempts, attempt)
        self.assertIs(request.challenge.state, ChallengeState.REJECTED)
        self.verifier.verifies.return_value = True
        self.assertIs(evaluate(binding), ProofResult.REJECTED)
        self.assertEqual(self.verifier.verifies.call_count, 5)

        request = self.contact_change()
        self.assertIs(evaluate(binding, self.issued_at + timedelta(minutes=10)), ProofResult.REJECTED)
        self.assertIs(request.challenge.state, ChallengeState.EXPIRED)
        self.assertEqual(self.verifier.verifies.call_count, 5)

    def test_email_and_phone_changes_check_the_pending_destination(self):
        evidence = replace(self.reauthentication, authenticated_at=self.now - timedelta(minutes=5))
        for kind in (Purpose.CHANGE_EMAIL, Purpose.CHANGE_PHONE):
            with self.subTest(kind=kind):
                request = self.contact_change(kind)
                wrong_destination = replace(request, new_destination_id=uuid4())
                for operation, expected in (
                    (wrong_destination, ProofResult.REJECTED),
                    (request, ProofResult.PROOF_VERIFIED),
                    (request, ProofResult.REJECTED),
                ):
                    self.assertIs(
                        operation.evaluate(
                            request.challenge.binding, self.now,
                            acting_session=self.acting_session, reauthentication=evidence,
                            verifier=self.verifier, revocation=self.revocation,
                        ),
                        expected,
                    )

    def test_missing_or_unavailable_revocation_does_not_confirm_or_consume(self):
        request = self.contact_change()
        self.revocation.can_revoke_account_sessions.return_value = False
        for capability in (None, self.revocation):
            with self.subTest(capability=capability):
                self.assertIs(
                    self.recovery.evaluate(
                        self.binding, self.now, email_lookup=self.email_lookup,
                        verifier=self.verifier, revocation=capability,
                    ),
                    ProofResult.REVOCATION_UNAVAILABLE,
                )
                self.assertIs(
                    request.evaluate(
                        request.challenge.binding, self.now,
                        acting_session=self.acting_session, reauthentication=self.reauthentication,
                        verifier=self.verifier, revocation=capability,
                    ),
                    ProofResult.REVOCATION_UNAVAILABLE,
                )
        for challenge in (self.challenge, request.challenge):
            self.assertIs(challenge.state, ChallengeState.PENDING)
            self.assertEqual(challenge.attempts, 0)
        self.verifier.verifies.assert_not_called()

    def test_operational_failures_are_sanitized_without_consuming_or_charging_attempts(self):
        alternative = self.recovery_for_method(RecoveryMethod.AUTHORIZED_ALTERNATIVE)
        policy = Mock(spec=AlternativeRecoveryPolicy)
        for adapter, request in (
            (self.email_lookup.verified_email_destination, self.recovery),
            (self.verifier.verifies, self.recovery),
            (policy.evaluate_evidence, alternative),
            (self.revocation.can_revoke_account_sessions, self.recovery),
        ):
            with self.subTest(adapter=adapter):
                marker = "fictional-sensitive-destination-code-and-account"
                adapter.reset_mock()
                adapter.side_effect = AdapterUnavailable(marker)
                with self.assertNoLogs():
                    result = request.evaluate(
                        request.challenge.binding, self.now, email_lookup=self.email_lookup,
                        verifier=self.verifier, alternative_policy=policy, revocation=self.revocation,
                    )
                adapter.side_effect = None
                adapter.assert_called_once()
                self.assertIs(result, ProofResult.SERVICE_UNAVAILABLE)
                self.assertNotIn(marker, repr(result))
                self.assertNotIn(marker, repr(vars(request.challenge)))
                self.assertIs(request.challenge.state, ChallengeState.PENDING)
                self.assertEqual(request.challenge.attempts, 0)

        self.assertIs(self.evaluate_recovery(), ProofResult.PROOF_VERIFIED)

    def test_programming_error_propagates_without_charging_an_attempt(self):
        self.verifier.verifies.side_effect = TypeError("fictional adapter programming error")
        with self.assertRaises(TypeError):
            self.evaluate_recovery()
        self.assertIs(self.challenge.state, ChallengeState.PENDING)
        self.assertEqual(self.challenge.attempts, 0)

    def test_proof_material_stays_with_verifier_and_result_contains_no_credentials(self):
        class RejectingProof:
            def __init__(self):
                self.code = "fictional-secret-for-redaction-test"

            def verifies(self, binding):
                return False

        verifier = RejectingProof()
        with self.assertNoLogs():
            result = self.recovery.evaluate(
                self.binding, self.now, email_lookup=self.email_lookup,
                verifier=verifier, revocation=self.revocation,
            )
        self.assertIs(result, ProofResult.REJECTED)
        self.assertNotIn(verifier.code, repr(vars(self.challenge)))
        self.assertNotIn(verifier.code, repr(result))

    def test_no_public_recovery_or_contact_change_routes(self):
        for path in (
            "/api/v1/auth/recovery-requests/",
            f"/api/v1/auth/recovery-requests/{uuid4()}/complete/",
            "/api/v1/auth/contact-changes/",
        ):
            with self.subTest(path=path), self.assertRaises(Resolver404):
                resolve(path)
