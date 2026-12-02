"""Dictamen profesional por revisión exacta y documentos privados conservados."""

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.base_models import BaseRegistro


class NutritionReview(BaseRegistro):
    profile = models.OneToOneField('core.NutritionProfileVersion', null=True, blank=True,
                                   related_name='nutrition_review', on_delete=models.PROTECT)
    formula = models.OneToOneField('core.FormulaVersion', null=True, blank=True,
                                   related_name='nutrition_review', on_delete=models.PROTECT)
    evaluation = models.ForeignKey('core.FormulaEvaluation', null=True, blank=True, on_delete=models.PROTECT)
    accreditation = models.ForeignKey('accounts.ProfessionalAccreditation', on_delete=models.PROTECT,
                                      related_name='+')
    reason = models.CharField(max_length=1000)
    content_sha256 = models.CharField(max_length=64)
    evidence_snapshot = models.JSONField()
    revoked_at = models.DateTimeField(null=True, blank=True)
    revoked_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True,
                                   on_delete=models.PROTECT, related_name='+')
    revocation_accreditation = models.ForeignKey('accounts.ProfessionalAccreditation', null=True, blank=True,
                                                 on_delete=models.PROTECT, related_name='+')
    revocation_reason = models.CharField(max_length=1000, blank=True, default='')

    class Meta:
        app_label = 'core'
        constraints = [
            models.CheckConstraint(
                condition=Q(profile__isnull=False, formula__isnull=True, evaluation__isnull=True)
                | Q(profile__isnull=True, formula__isnull=False, evaluation__isnull=False),
                name='nutrition_review_exact_target',
            ),
            models.CheckConstraint(
                condition=Q(revoked_at__isnull=True, revoked_by__isnull=True,
                            revocation_accreditation__isnull=True, revocation_reason='')
                | (Q(revoked_at__isnull=False, revoked_by__isnull=False, revocation_accreditation__isnull=False)
                   & ~Q(revocation_reason='')),
                name='nutrition_review_complete_revocation',
            ),
            models.CheckConstraint(condition=Q(content_sha256__regex='^[0-9a-f]{64}$'),
                                   name='nutrition_review_content_digest'),
        ]


class NutritionReviewEvidence(models.Model):
    review = models.ForeignKey(NutritionReview, related_name='documents', on_delete=models.PROTECT)
    link = models.ForeignKey('core.EvidenceLink', on_delete=models.PROTECT)

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['review', 'link'], name='nutrition_review_unique_evidence')]
