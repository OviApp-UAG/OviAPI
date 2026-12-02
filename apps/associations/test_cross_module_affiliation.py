"""Regresiones estáticas preparadas para la suite final; no ejecutadas durante revisión."""
from datetime import timedelta
from django.contrib.auth import get_user_model
from django.test import TestCase
from django.utils import timezone
from apps.accounts.access_policy import PermissionCode, evaluate_access
from apps.accounts.sensitive_action_policy import Scope, ScopeKind
from apps.animals.models import Animal
from apps.animals.domain_models import ParentageChangeRequest
from apps.reproduction.reservation_models import BirthReview
from apps.ranches.models import Ranch, Vinculo
from .models import Association, Afiliacion
from .services import requiere_correccion_animal, _remitir_tramites_productivos


class CrossModuleAffiliationTests(TestCase):
    def setUp(self):
        self.now = timezone.now()
        self.owner = get_user_model().objects.create_user(email='cross-owner@example.test')
        self.admin = get_user_model().objects.create_user(email='cross-admin@example.test')
        self.ranch = Ranch.objects.create(name='QA', country='MX', state='Jalisco', municipality='QA',
            locality='QA', descriptive_location='QA', official_owner=self.owner)
        self.association = Association.objects.create(name='QA affiliation')
        Vinculo.objects.create(user=self.admin, scope_type='ASSOCIATION', association=self.association,
            profile='ASSOCIATION_ADMIN', permissions=['affiliation.read_shared'],
            valid_from=self.now - timedelta(days=20))
        self.affiliation = Afiliacion.objects.create(ranch=self.ranch, association=self.association,
            status='WITHDRAWAL_PENDING', shared_sections=['IDENTIFICATION', 'BIRTHS'], terms_version='qa-v1',
            requested_by=self.owner, requested_at=self.now - timedelta(days=15),
            active_from=self.now - timedelta(days=10), withdrawal_requested_at=self.now - timedelta(days=7),
            withdrawal_due_at=self.now - timedelta(minutes=1))

    def test_expired_withdrawal_denies_live_institutional_access_before_command_runs(self):
        decision = evaluate_access(self.admin, Scope(ScopeKind.RANCH, self.ranch.pk),
                                  PermissionCode.AFFILIATION_READ_SHARED, now=self.now)
        self.assertFalse(decision.allowed)
        self.affiliation.refresh_from_db()
        self.assertEqual(self.affiliation.status, 'WITHDRAWAL_PENDING')

    def test_birth_protection_uses_central_registration_instead_of_declared_birth_date(self):
        self.affiliation.status = 'ACTIVE'
        self.affiliation.withdrawal_requested_at = None
        self.affiliation.withdrawal_due_at = None
        self.affiliation.save()
        animal = Animal.objects.create(sex='FEMALE', breed_code='DORPER', color_code='WHITE',
            birth_date=(self.now - timedelta(days=300)).date(), registered_at=self.now - timedelta(days=1))
        self.assertTrue(requiere_correccion_animal(self.ranch.pk, animal))
        animal.registered_at = self.now - timedelta(days=30)
        self.assertFalse(requiere_correccion_animal(self.ranch.pk, animal))

    def test_withdrawal_refers_productive_reviews_without_deleting_capture_payload(self):
        animal = Animal.objects.create(sex='FEMALE', breed_code='DORPER', color_code='WHITE', registered_at=self.now)
        parentage = ParentageChangeRequest.objects.create(ranch=self.ranch, animal=animal,
            resource_version=1, proposed={'padre': {'tipo': 'UNKNOWN'}}, reason='Solicitud por dato faltante')
        review = BirthReview.objects.create(ranch=self.ranch, mother=animal, reason='INSTITUTIONAL_REVIEW',
                                          payload={'crias': [{'folio': 'QA-1'}]})
        registered = self.now - timedelta(days=2)
        ParentageChangeRequest.objects.filter(pk=parentage.pk).update(created_at=registered)
        BirthReview.objects.filter(pk=review.pk).update(created_at=registered)
        _remitir_tramites_productivos(self.affiliation, self.now)
        parentage.refresh_from_db()
        review.refresh_from_db()
        self.assertEqual(parentage.status, 'REFERRED')
        self.assertEqual(review.reason, 'AFFILIATION_ENDED_OWNER_REVIEW')
        self.assertEqual(review.status, 'UNDER_REVIEW')
        self.assertEqual(review.payload['crias'][0]['folio'], 'QA-1')
