import uuid
from django.conf import settings
from django.db import models
from django.db.models import F, Q
from apps.core.base_models import BaseRegistro


class NutritionVersion(BaseRegistro):
    identity = models.UUIDField(default=uuid.uuid4)
    revision = models.PositiveIntegerField(default=1)
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    active = models.BooleanField(default=True)

    class Meta:
        abstract = True


class ProfessionallyReviewedVersion(NutritionVersion):
    class Status(models.TextChoices):
        DRAFT = 'DRAFT', 'Borrador'
        VALIDATED = 'VALIDATED', 'Validado'
        REVOKED = 'REVOKED', 'Revocado'

    validated_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True,
                                     related_name='+')
    validated_at = models.DateTimeField(null=True, blank=True)
    status = models.CharField(max_length=12, choices=Status.choices, default=Status.DRAFT)

    class Meta:
        abstract = True


class IngredientVersion(NutritionVersion):
    purchase_unit = models.CharField(max_length=30)
    kg_per_unit = models.DecimalField(max_digits=14, decimal_places=6)
    price = models.DecimalField(max_digits=13, decimal_places=6, null=True, blank=True)
    dry_fraction = models.DecimalField(max_digits=7, decimal_places=6, null=True, blank=True)
    analysis = models.JSONField(null=True, blank=True)
    source = models.CharField(max_length=1000)
    source_date = models.DateField()

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=['identity', 'revision'], name='ingredient_identity_revision'),
            models.CheckConstraint(condition=Q(kg_per_unit__gt=0), name='ingredient_positive_kg'),
            models.CheckConstraint(condition=Q(price__isnull=True) | Q(price__gte=0), name='ingredient_nonnegative_price'),
            models.CheckConstraint(condition=Q(dry_fraction__isnull=True) | Q(dry_fraction__gte=0, dry_fraction__lte=1), name='ingredient_dry_fraction_range'),
        ]


class NutritionProfileVersion(ProfessionallyReviewedVersion):
    species = models.CharField(max_length=40)
    category = models.CharField(max_length=40)
    physiological_state = models.CharField(max_length=80)
    criteria = models.JSONField(default=dict, blank=True)
    source = models.CharField(max_length=1000)
    valid_from = models.DateField()
    valid_until = models.DateField(null=True, blank=True)
    min_weight_kg = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    max_weight_kg = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    limits = models.JSONField(default=list)
    restrictions = models.JSONField(default=list)

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['identity', 'revision'], name='nutrition_profile_identity_revision')]


class FormulaVersion(ProfessionallyReviewedVersion):
    base = models.CharField(max_length=3, default='TCO')
    profile = models.ForeignKey(NutritionProfileVersion, null=True, blank=True, on_delete=models.PROTECT)
    daily_kg = models.DecimalField(max_digits=12, decimal_places=6, null=True, blank=True)
    valid_from = models.DateField(null=True, blank=True)
    valid_until = models.DateField(null=True, blank=True)

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['identity', 'revision'], name='formula_identity_revision')]


class FormulaComponent(models.Model):
    formula = models.ForeignKey(FormulaVersion, on_delete=models.PROTECT, related_name='components')
    ingredient = models.ForeignKey(IngredientVersion, on_delete=models.PROTECT)
    fraction = models.DecimalField(max_digits=7, decimal_places=6)

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=['formula', 'ingredient'], name='formula_ingredient_unique'),
            models.CheckConstraint(condition=Q(fraction__gt=0, fraction__lte=1), name='formula_fraction_range'),
        ]


class FormulaEvaluation(BaseRegistro):
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    formula = models.ForeignKey(FormulaVersion, on_delete=models.PROTECT)
    profile = models.ForeignKey(NutritionProfileVersion, on_delete=models.PROTECT)
    result = models.JSONField()
    evaluated_on = models.DateField()

    class Meta:
        app_label = 'core'


class DietAssignment(BaseRegistro):
    class Status(models.TextChoices):
        ACTIVE = 'ACTIVE', 'Activa'
        PENDING_REEVALUATION = 'PENDING_REEVALUATION', 'Pendiente de reevaluación'
        ENDED = 'ENDED', 'Terminada'

    stay = models.ForeignKey('core.EstanciaAnimal', on_delete=models.PROTECT, related_name='diet_assignments')
    formula = models.ForeignKey(FormulaVersion, on_delete=models.PROTECT, related_name='diet_assignments')
    daily_kg = models.DecimalField(max_digits=12, decimal_places=6)
    start_date = models.DateField()
    end_date = models.DateField(null=True, blank=True)
    reason = models.CharField(max_length=1000)
    supersedes = models.OneToOneField('self', on_delete=models.PROTECT, related_name='superseded_by', null=True, blank=True)
    condition_at_assignment = models.JSONField(default=list, blank=True)

    class Meta:
        app_label = 'core'
        indexes = [models.Index(fields=['stay', 'start_date'], name='diet_assignment_stay_start_idx')]
        constraints = [
            models.CheckConstraint(condition=Q(daily_kg__gt=0), name='diet_assignment_positive_kg'),
            models.CheckConstraint(condition=Q(end_date__isnull=True) | Q(end_date__gte=F('start_date')),
                                   name='diet_assignment_date_order'),
        ]
