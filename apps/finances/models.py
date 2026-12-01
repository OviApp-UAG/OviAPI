import uuid

from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.base_models import BaseRegistro


class FinancialPeriod(models.Model):
    DRAFT = 'DRAFT'
    OPEN = 'OPEN'
    PREPARED = 'PREPARED'
    CLOSED = 'CLOSED'
    STATUS_CHOICES = ((DRAFT, 'Borrador'), (OPEN, 'Abierto'), (PREPARED, 'Preparado'), (CLOSED, 'Cerrado'))

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT, related_name='financial_periods')
    periodo = models.CharField(max_length=7)
    status = models.CharField(max_length=10, choices=STATUS_CHOICES, default=OPEN)
    version = models.PositiveIntegerField(default=1)
    prepared_at = models.DateTimeField(null=True, blank=True)
    prepared_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                    related_name='prepared_financial_periods')
    preparation_reason = models.CharField(max_length=1000, blank=True, default='')
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                  related_name='closed_financial_periods')
    closure_reason = models.CharField(max_length=1000, blank=True, default='')
    reopened_at = models.DateTimeField(null=True, blank=True)
    reopened_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT,
                                    related_name='reopened_financial_periods')
    reopening_reason = models.CharField(max_length=1000, blank=True, default='')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=('ranch', 'periodo'), name='uniq_fin_period_ranch_month'),
            models.CheckConstraint(condition=Q(version__gte=1), name='fin_period_version_positive'),
        ]
        ordering = ('-periodo',)


class FinancialPeriodClosure(models.Model):
    """Immutable snapshot emitted for each closure revision."""

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    period = models.ForeignKey(FinancialPeriod, on_delete=models.PROTECT, related_name='closures')
    version = models.PositiveIntegerField()
    summary = models.JSONField()
    reason = models.CharField(max_length=1000)
    closed_at = models.DateTimeField()
    closed_by = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT,
                                  related_name='financial_period_closures')

    class Meta:
        app_label = 'core'
        constraints = [models.UniqueConstraint(fields=('period', 'version'), name='uniq_fin_closure_period_version')]
        ordering = ('period_id', 'version')


class FinancialEntry(BaseRegistro):
    INCOME = 'INCOME'
    EXPENSE = 'EXPENSE'
    PENDING = 'PENDING'
    PAID = 'PAID'
    TYPE_CHOICES = ((INCOME, 'Ingreso'), (EXPENSE, 'Egreso'))
    PAYMENT_CHOICES = ((PENDING, 'Pendiente'), (PAID, 'Pagado'))

    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT, related_name='financial_entries')
    period = models.ForeignKey(FinancialPeriod, on_delete=models.PROTECT, related_name='entries')
    operation_id = models.UUIDField(null=True, blank=True)
    fecha_hecho = models.DateField()
    tipo = models.CharField(max_length=8, choices=TYPE_CHOICES)
    categoria_codigo = models.CharField(max_length=40)
    descripcion = models.CharField(max_length=1000)
    importe_mxn = models.DecimalField(max_digits=14, decimal_places=2)
    estado_pago = models.CharField(max_length=8, choices=PAYMENT_CHOICES, default=PENDING)
    fecha_pago = models.DateField(null=True, blank=True)
    contraparte = models.JSONField(null=True, blank=True)
    animal_id = models.UUIDField(null=True, blank=True)
    lote_id = models.UUIDField(null=True, blank=True)
    movement_id = models.UUIDField(null=True, blank=True)
    productive_fact_id = models.UUIDField(null=True, blank=True)
    productive_fact_annulled = models.BooleanField(default=False)
    comprobante_id = models.UUIDField(null=True, blank=True)
    adjusts_entry = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT,
                                      related_name='adjustments')
    is_proposal = models.BooleanField(default=False)
    actor = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='financial_entries')

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=('ranch', 'operation_id'), condition=Q(operation_id__isnull=False),
                                    name='uniq_fin_entry_ranch_operation'),
            models.CheckConstraint(condition=Q(importe_mxn__gt=0), name='fin_entry_amount_positive'),
            models.CheckConstraint(condition=Q(version__gte=1), name='fin_entry_version_positive'),
        ]
        indexes = [models.Index(fields=('ranch', '-fecha_hecho', '-created_at'), name='fin_entry_ranch_date_idx')]

    @property
    def paid_amount_mxn(self):
        from decimal import Decimal
        return self.payments.aggregate(total=models.Sum('importe_mxn'))['total'] or Decimal('0.00')

    @property
    def outstanding_amount_mxn(self):
        return self.importe_mxn - self.paid_amount_mxn


class FinancialPayment(models.Model):
    @property
    def version(self):
        return 1

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entry = models.ForeignKey(FinancialEntry, on_delete=models.PROTECT, related_name='payments')
    period = models.ForeignKey(FinancialPeriod, on_delete=models.PROTECT, related_name='payments')
    operation_id = models.UUIDField(null=True, blank=True)
    fecha_pago = models.DateField()
    importe_mxn = models.DecimalField(max_digits=14, decimal_places=2)
    responsable = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT, related_name='financial_payments')
    comprobante_id = models.UUIDField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=('entry', 'operation_id'), condition=Q(operation_id__isnull=False),
                                    name='uniq_fin_payment_entry_operation'),
            models.CheckConstraint(condition=Q(importe_mxn__gt=0), name='fin_payment_amount_positive'),
        ]
        ordering = ('fecha_pago', 'created_at', 'id')


class FinancialCostAllocation(models.Model):
    """Reparto versionado de un asiento entre animales o lotes."""

    DIRECT = 'DIRECT'
    ANIMAL_DAY = 'ANIMAL_DAY'
    CRITERION_CHOICES = ((DIRECT, 'Directo'), (ANIMAL_DAY, 'Animal-día'))

    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    entry = models.ForeignKey(FinancialEntry, on_delete=models.PROTECT, related_name='cost_allocations')
    criterio = models.CharField(max_length=12, choices=CRITERION_CHOICES)
    criterio_version = models.PositiveIntegerField(default=1)
    animal_id = models.UUIDField(null=True, blank=True)
    lote_id = models.UUIDField(null=True, blank=True)
    animal_dias = models.PositiveIntegerField(null=True, blank=True)
    importe_mxn = models.DecimalField(max_digits=14, decimal_places=2)

    class Meta:
        app_label = 'core'
        ordering = ('animal_id', 'lote_id')
        constraints = [
            models.UniqueConstraint(fields=('entry', 'animal_id'), name='uniq_fin_alloc_entry_animal'),
            models.UniqueConstraint(fields=('entry', 'lote_id'), name='uniq_fin_alloc_entry_lot'),
            models.CheckConstraint(condition=(Q(animal_id__isnull=False, lote_id__isnull=True)
                                              | Q(animal_id__isnull=True, lote_id__isnull=False, criterio='DIRECT',
                                                  animal_dias__isnull=True)), name='fin_alloc_one_target'),
            models.CheckConstraint(condition=Q(criterio_version__gte=1), name='fin_alloc_criterion_version_positive'),
            models.CheckConstraint(condition=Q(importe_mxn__gte=0), name='fin_alloc_amount_nonnegative'),
            models.CheckConstraint(condition=Q(animal_dias__isnull=True) | Q(animal_dias__gte=0),
                                   name='fin_alloc_days_nonnegative'),
        ]
