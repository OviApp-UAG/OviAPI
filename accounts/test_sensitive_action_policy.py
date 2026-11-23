from dataclasses import replace
from unittest.mock import Mock, call, create_autospec
from uuid import uuid4

from django.test import SimpleTestCase

from .sensitive_action_policy import (
    ActingIdentity,
    ActingSession,
    ActingSessionState,
    EvidenceOrigin,
    Factor,
    Freshness,
    OperationGrant,
    PolicyDecision,
    ReinforcedEvidence,
    Scope,
    ScopeKind,
    SensitiveAction,
    SensitiveOperation,
    TrustedAuthorizationContext,
    evaluate_sensitive_operation,
)


class SensitiveActionPolicyTests(SimpleTestCase):
    def setUp(self):
        self.identity = ActingIdentity(uuid4(), uuid4())
        self.session = ActingSession(self.identity, ActingSessionState.ACTIVE)
        self.operation = SensitiveOperation(
            SensitiveAction.AUTHORIZE_TRANSFER, Scope(ScopeKind.RANCH, uuid4()), uuid4(),
        )
        self.grant = OperationGrant(self.identity, self.operation)
        self.evidence = ReinforcedEvidence(
            self.identity, Factor.AUTHENTICATOR_TOTP, EvidenceOrigin.REAUTHENTICATION, Freshness.CURRENT,
        )
        self.context = create_autospec(TrustedAuthorizationContext, instance=True, spec_set=True)
        self.context.acting_session.return_value = self.session
        self.context.grant_for.return_value = self.grant
        self.context.evidence_for.return_value = self.evidence

    def evaluate(self, operation=None):
        return evaluate_sensitive_operation(operation or self.operation, context=self.context)

    def test_known_categories_yield_only_a_decision_and_read_context(self):
        for action in SensitiveAction:
            with self.subTest(action=action):
                scope = self.operation.scope
                target_id = self.operation.target_id
                if action in (SensitiveAction.CHANGE_CONTACT, SensitiveAction.CHANGE_CREDENTIAL):
                    scope = Scope(ScopeKind.ACCOUNT, self.identity.account_id)
                    target_id = self.identity.account_id
                operation = replace(self.operation, action=action, scope=scope, target_id=target_id)
                grant = OperationGrant(self.identity, operation)
                self.context.grant_for.return_value = grant
                self.context.reset_mock()
                with self.assertNoLogs():
                    self.assertIs(self.evaluate(operation), PolicyDecision.INTERNAL_CHECK_PASSED)
                self.assertEqual(self.context.mock_calls, [
                    call.acting_session(),
                    call.grant_for(self.identity, operation),
                    call.evidence_for(self.identity),
                ])
                self.assertEqual(self.context.grant_for.return_value, grant)
                self.assertEqual(self.context.acting_session.return_value, self.session)
                self.assertEqual(self.context.evidence_for.return_value, self.evidence)

    def test_neither_policy_decision_can_be_used_as_a_boolean(self):
        positive = self.evaluate()
        self.assertIs(positive, PolicyDecision.INTERNAL_CHECK_PASSED)
        for decision in (PolicyDecision.DENIED, positive):
            with self.subTest(decision=decision), self.assertRaises(TypeError):
                bool(decision)

    def test_explicit_comparison_keeps_denial_from_triggering_fictional_transition(self):
        transition = Mock()
        self.context.grant_for.return_value = None
        decision = self.evaluate()
        self.assertIs(decision, PolicyDecision.DENIED)
        if decision is PolicyDecision.INTERNAL_CHECK_PASSED:
            transition()
        transition.assert_not_called()

    def test_unknown_action_is_denied_before_reading_context(self):
        operation = replace(self.operation, action="unknown")
        self.assertIs(self.evaluate(operation), PolicyDecision.DENIED)
        self.assertEqual(self.context.mock_calls, [])

    def test_missing_trusted_component_denies_by_default(self):
        self.assertIs(evaluate_sensitive_operation(self.operation), PolicyDecision.DENIED)

    def test_missing_or_unusable_session_denies_before_reading_grant(self):
        for session in (
            None,
            replace(self.session, state=ActingSessionState.REVOKED),
            replace(self.session, state=ActingSessionState.ACCOUNT_UNAVAILABLE),
            replace(self.session, state=ActingSessionState.SESSION_UNAVAILABLE),
            replace(self.session, identity=replace(self.identity, session_id=None)),
            replace(self.session, identity=replace(self.identity, account_id=None)),
        ):
            with self.subTest(session=session):
                self.context.acting_session.return_value = session
                self.assertIs(self.evaluate(), PolicyDecision.DENIED)
        self.context.grant_for.assert_not_called()
        self.context.evidence_for.assert_not_called()

    def test_missing_or_invalid_mfa_evidence_is_denied(self):
        for evidence in (
            None,
            replace(self.evidence, independent_factor=Factor.SMS),
            replace(self.evidence, independent_factor=True),
            replace(self.evidence, independent_factor="unknown"),
            replace(self.evidence, identity=replace(self.identity, account_id=uuid4())),
            replace(self.evidence, identity=replace(self.identity, session_id=uuid4())),
            replace(self.evidence, origin=EvidenceOrigin.REFRESH),
            replace(self.evidence, origin=EvidenceOrigin.UNKNOWN),
        ):
            with self.subTest(evidence=evidence):
                self.context.evidence_for.return_value = evidence
                self.assertIs(self.evaluate(), PolicyDecision.DENIED)

    def test_policy_consumes_shared_validator_freshness_decisions(self):
        for label, freshness, expected in (
            ("current evidence", Freshness.CURRENT, PolicyDecision.INTERNAL_CHECK_PASSED),
            ("expired evidence", Freshness.EXPIRED, PolicyDecision.DENIED),
            ("no validated timestamp", Freshness.UNKNOWN, PolicyDecision.DENIED),
        ):
            with self.subTest(label=label):
                self.context.evidence_for.return_value = replace(self.evidence, freshness=freshness)
                self.assertIs(self.evaluate(), expected)

    def test_grant_must_match_scope_target_action_account_and_session(self):
        for grant in (
            None,
            replace(self.grant, operation=replace(self.operation, scope=Scope(ScopeKind.RANCH, uuid4()))),
            replace(self.grant, operation=replace(self.operation, target_id=uuid4())),
            replace(self.grant, operation=replace(self.operation, action=SensitiveAction.CHANGE_OWNER)),
            replace(self.grant, identity=replace(self.identity, account_id=uuid4())),
            replace(self.grant, identity=replace(self.identity, session_id=uuid4())),
        ):
            with self.subTest(grant=grant):
                self.context.grant_for.return_value = grant
                self.assertIs(self.evaluate(), PolicyDecision.DENIED)
        self.context.evidence_for.assert_not_called()

    def test_account_changes_reject_foreign_scope_or_target_even_with_matching_grant(self):
        own_scope = Scope(ScopeKind.ACCOUNT, self.identity.account_id)
        foreign_account = uuid4()
        for action in (SensitiveAction.CHANGE_CONTACT, SensitiveAction.CHANGE_CREDENTIAL):
            for scope, target_id in (
                (Scope(ScopeKind.ACCOUNT, foreign_account), self.identity.account_id),
                (own_scope, foreign_account),
            ):
                with self.subTest(action=action, scope=scope, target_id=target_id):
                    operation = SensitiveOperation(action, scope, target_id)
                    self.context.grant_for.return_value = OperationGrant(self.identity, operation)
                    self.assertIs(self.evaluate(operation), PolicyDecision.DENIED)
        self.context.grant_for.assert_not_called()

    def test_simulated_denial_of_ownership_grant_takes_precedence_over_mfa(self):
        self.context.grant_for.return_value = None
        operation = replace(self.operation, action=SensitiveAction.CHANGE_OWNER, target_id=self.identity.account_id)
        self.assertIs(self.evaluate(operation), PolicyDecision.DENIED)
        self.context.grant_for.assert_called_once_with(self.identity, operation)
