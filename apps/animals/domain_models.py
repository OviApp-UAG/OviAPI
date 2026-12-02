"""Datos persistentes de filiación y hechos que alimentan las vistas al corte."""
from django.conf import settings
from django.db import models
from django.db.models import Q, F
from apps.core.base_models import BaseRegistro

FACT_KINDS = ('DEATH', 'MISSING', 'RECOVERED', 'MISSING_CLOSED', 'WEANING', 'ISOLATION', 'REINTEGRATION', 'EXIT')


class AnimalCatalogValue(models.Model):
    kind = models.CharField(max_length=5, choices=[('BREED', 'Raza'), ('COLOR', 'Color')])
    code = models.CharField(max_length=40)
    version = models.CharField(max_length=20)
    label = models.CharField(max_length=120)
    active = models.BooleanField(default=True)

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=['kind', 'code', 'version'], name='animal_catalog_code_version')]


class ExternalAncestor(BaseRegistro):
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    name = models.CharField(max_length=120)
    issuer = models.CharField(max_length=120, blank=True)
    folio = models.CharField(max_length=120, blank=True)
    sex = models.CharField(max_length=20, choices=[(x, x) for x in ('MALE', 'FEMALE', 'UNDETERMINED')])
    evidence = models.ManyToManyField('core.EvidenceFile', blank=True)

    class Meta:
        app_label = 'core'


class Parentage(BaseRegistro):
    animal = models.ForeignKey('core.Animal', on_delete=models.PROTECT, related_name='parentages')
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    role = models.CharField(max_length=6, choices=[('MOTHER', 'Madre'), ('FATHER', 'Padre')])
    kind = models.CharField(max_length=8, choices=[(x, x) for x in ('INTERNAL', 'EXTERNAL', 'PRESUMED', 'UNKNOWN')])
    parent = models.ForeignKey('core.Animal', null=True, blank=True, on_delete=models.PROTECT, related_name='descendant_links')
    external_parent = models.ForeignKey(ExternalAncestor, null=True, blank=True, on_delete=models.PROTECT)
    certainty = models.CharField(max_length=20, default='DECLARED')
    reason = models.CharField(max_length=1000, blank=True)
    active = models.BooleanField(default=True)
    retired_at = models.DateTimeField(null=True, blank=True)
    source_pregnancy = models.ForeignKey('core.Gestacion', null=True, blank=True, on_delete=models.PROTECT)
    evidence = models.ManyToManyField('core.EvidenceFile', blank=True)
    review_required = models.BooleanField(default=False)
    review_reasons = models.JSONField(default=list)

    class Meta:
        app_label = 'core'
        constraints = [
            models.CheckConstraint(condition=Q(role__in=['MOTHER', 'FATHER']), name='parentage_known_role'),
            models.CheckConstraint(condition=Q(certainty__in=['DECLARED', 'DOCUMENTED', 'GENETICALLY_VERIFIED']), name='parentage_known_certainty'),
            models.UniqueConstraint(fields=['animal', 'role'], condition=Q(active=True), name='one_active_parent_per_role'),
            models.CheckConstraint(condition=~Q(animal=F('parent')), name='parentage_no_self_parent'),
            models.CheckConstraint(condition=(
                Q(kind='INTERNAL', parent__isnull=False, external_parent__isnull=True)
                | Q(kind='EXTERNAL', parent__isnull=True, external_parent__isnull=False)
                | (Q(kind='PRESUMED') & (Q(parent__isnull=False, external_parent__isnull=True) | Q(parent__isnull=True, external_parent__isnull=False)))
                | (Q(kind='UNKNOWN', parent__isnull=True, external_parent__isnull=True) & ~Q(reason='') & ~Q(certainty='GENETICALLY_VERIFIED'))
            ), name='parentage_typed_identity'),
        ]


class AnimalFact(BaseRegistro):
    """Hechos tipados; la proyección no deduce muerte, destete o sanidad de la edad."""
    KINDS = FACT_KINDS
    animal = models.ForeignKey('core.Animal', on_delete=models.PROTECT, related_name='facts')
    stay = models.ForeignKey('core.EstanciaAnimal', on_delete=models.PROTECT, related_name='facts')
    kind = models.CharField(max_length=20, choices=[(x, x) for x in KINDS])
    effective_date = models.DateField()
    effective_time = models.DateTimeField(null=True, blank=True)
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    reason = models.CharField(max_length=1000, blank=True)
    exit_reason = models.CharField(max_length=20, blank=True)
    resolves = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT)
    annulled = models.BooleanField(default=False)
    # Anulación por error documentado (REGLAS 7.2): el hecho se conserva marcado, con quien
    # la decidió, cuándo y por qué. Solo las rutas de anulación de muerte la registran.
    annulled_at = models.DateTimeField(null=True, blank=True)
    annulled_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                    related_name='annulled_facts')
    annulment_reason = models.CharField(max_length=1000, blank=True, default='')
    counterparty = models.JSONField(null=True, blank=True)
    amount = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    group_id = models.UUIDField(null=True, blank=True)
    evidence = models.ManyToManyField('core.EvidenceFile', blank=True)

    class Meta:
        app_label = 'core'
        indexes = [models.Index(fields=['stay', 'effective_date'], name='animal_fact_stay_date')]
        constraints = [
            models.CheckConstraint(condition=Q(kind__in=FACT_KINDS), name='animal_fact_known_kind'),
            models.UniqueConstraint(fields=['resolves'], condition=Q(resolves__isnull=False, annulled=False), name='one_active_missing_resolution'),
        ]


class ReproductiveAssessment(BaseRegistro):
    animal = models.ForeignKey('core.Animal', on_delete=models.PROTECT, related_name='assessments')
    stay = models.ForeignKey('core.EstanciaAnimal', on_delete=models.PROTECT)
    effective_date = models.DateField()
    effective_time = models.DateTimeField(null=True, blank=True)
    effective_offset_minutes = models.SmallIntegerField(null=True, blank=True)
    responsible = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    result = models.CharField(max_length=24, choices=[(x, x) for x in ('FIT', 'UNFIT', 'REEVALUATION_REQUIRED', 'NOT_EVALUATED')])
    protocol = models.CharField(max_length=1000)
    observations = models.CharField(max_length=2000)
    annulled = models.BooleanField(default=False)
    evidence = models.ManyToManyField('core.EvidenceFile', blank=True)
    measurements = models.ManyToManyField('core.Medicion', blank=True)
    next_review = models.DateField(null=True, blank=True)

    class Meta:
        app_label = 'core'


class ParentageChangeRequest(BaseRegistro):
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    animal = models.ForeignKey('core.Animal', on_delete=models.PROTECT)
    resource_version = models.PositiveIntegerField()
    proposed = models.JSONField()
    reason = models.CharField(max_length=1000)
    status = models.CharField(max_length=12, default='PENDING')

    class Meta:
        app_label = 'core'
