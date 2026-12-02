from django.conf import settings
from django.db import models
from django.db.models import Q
from apps.core.base_models import BaseRegistro


class BirthReservation(BaseRegistro):
    mother = models.ForeignKey('core.Animal', on_delete=models.PROTECT, related_name='birth_reservations')
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    holder = models.ForeignKey(settings.AUTH_USER_MODEL, on_delete=models.PROTECT)
    device_id = models.UUIDField()
    heartbeat_at = models.DateTimeField()
    expires_at = models.DateTimeField()
    status = models.CharField(max_length=10, default='ACTIVE', choices=[(x, x) for x in ('ACTIVE', 'RELEASED', 'EXPIRED', 'CONSUMED')])

    class Meta:
        app_label = 'core'
        constraints = [
            models.UniqueConstraint(fields=['mother'], condition=Q(status='ACTIVE'), name='one_active_birth_reservation'),
            models.CheckConstraint(condition=Q(status__in=['ACTIVE', 'RELEASED', 'EXPIRED', 'CONSUMED']), name='birth_reservation_known_status'),
            models.CheckConstraint(condition=Q(expires_at__gt=models.F('heartbeat_at')), name='birth_reservation_expiry_after_beat'),
        ]


class BirthReview(BaseRegistro):
    """Captura de parto conservada para revisión, sin crías en el inventario.

    ``status`` dice cómo quedó la captura y es el estado de su acuse (ADR-005): ``UNDER_REVIEW``
    mientras nadie la admite, ``CONFIRMED`` cuando se admitió y ya existe su parto, y
    ``REJECTED`` cuando se confirmó que repetía un parto ya recibido.

    API-027 (REGLAS 3.5): ``first_birth`` o ``first_review`` apuntan al primer envío recibido
    del mismo parto; con cualquiera de los dos, la captura es un posible duplicado y la decide
    la autoridad de 3.5. La resolución queda en la misma fila y no se reabre.
    """
    DECISIONS = ('LINK_DUPLICATE', 'ADMIT_DISTINCT')
    MATCH_BASES = ('PREGNANCY', 'MOTHER_DATE')

    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT)
    mother = models.ForeignKey('core.Animal', on_delete=models.PROTECT)
    status = models.CharField(max_length=20, default='UNDER_REVIEW')
    reason = models.CharField(max_length=80)
    payload = models.JSONField()
    captured_at = models.DateTimeField(null=True, blank=True)
    # Primer envío recibido con el que coincide y por qué dato coincidió.
    first_birth = models.ForeignKey('core.Parto', null=True, blank=True, on_delete=models.PROTECT, related_name='duplicate_reviews')
    first_review = models.ForeignKey('self', null=True, blank=True, on_delete=models.PROTECT, related_name='later_reviews')
    match_basis = models.CharField(max_length=12, blank=True, default='')
    # La captura también necesita la revisión institucional de 3.2/3.3 (rancho afiliado).
    institutional_review = models.BooleanField(default=False)
    # Resolución del posible duplicado (DOC-003 §1.7.6, «Resolucion»).
    decision = models.CharField(max_length=20, blank=True, default='')
    resolution_reason = models.CharField(max_length=1000, blank=True, default='')
    resolved_by = models.ForeignKey(settings.AUTH_USER_MODEL, null=True, blank=True, on_delete=models.PROTECT, related_name='birth_reviews_resolved')
    resolved_at = models.DateTimeField(null=True, blank=True)
    first_version_reviewed = models.PositiveIntegerField(null=True, blank=True)
    admitted_birth = models.ForeignKey('core.Parto', null=True, blank=True, on_delete=models.PROTECT, related_name='admitted_reviews')

    class Meta:
        app_label = 'core'
        indexes = [models.Index(fields=['ranch', 'mother', 'status'], name='birth_review_ranch_mother')]
        constraints = [
            models.CheckConstraint(condition=Q(status__in=['UNDER_REVIEW', 'CONFIRMED', 'REJECTED']), name='birth_review_known_status'),
            models.CheckConstraint(condition=Q(decision__in=['', 'LINK_DUPLICATE', 'ADMIT_DISTINCT']), name='birth_review_known_decision'),
            models.CheckConstraint(condition=Q(match_basis__in=['', 'PREGNANCY', 'MOTHER_DATE']), name='birth_review_known_match'),
            # Un solo primer envío, y la base de la coincidencia solo cuando lo hay.
            models.CheckConstraint(condition=(
                Q(first_birth__isnull=True, first_review__isnull=True, match_basis='')
                | (Q(first_birth__isnull=False, first_review__isnull=True) & ~Q(match_basis=''))
                | (Q(first_birth__isnull=True, first_review__isnull=False) & ~Q(match_basis=''))
            ), name='birth_review_single_first'),
            models.CheckConstraint(condition=~Q(first_review=models.F('id')), name='birth_review_not_its_own_first'),
            # Sin decisión no hay responsable ni fecha; con decisión están los dos, el motivo y
            # la versión del primer envío que se revisó, y solo sobre un posible duplicado.
            models.CheckConstraint(condition=(
                Q(decision='', resolved_by__isnull=True, resolved_at__isnull=True,
                  first_version_reviewed__isnull=True, resolution_reason='')
                | (~Q(decision='') & Q(resolved_by__isnull=False, resolved_at__isnull=False,
                                       first_version_reviewed__isnull=False)
                   & ~Q(resolution_reason='')
                   & (Q(first_birth__isnull=False) | Q(first_review__isnull=False)))
            ), name='birth_review_resolution_complete'),
            # Enlazada como duplicado: no se admite ni tiene parto propio.
            models.CheckConstraint(
                condition=~Q(decision='LINK_DUPLICATE') | Q(status='REJECTED', admitted_birth__isnull=True),
                name='birth_review_linked_is_not_admitted',
            ),
            # Confirmada quiere decir que su parto existe; sin parto no está confirmada.
            models.CheckConstraint(condition=(
                Q(status='CONFIRMED', admitted_birth__isnull=False)
                | (~Q(status='CONFIRMED') & Q(admitted_birth__isnull=True))
            ), name='birth_review_confirmed_has_birth'),
            # Admitida como distinta y todavía en revisión: solo si además le falta la institucional.
            models.CheckConstraint(
                condition=~Q(decision='ADMIT_DISTINCT', status='UNDER_REVIEW') | Q(institutional_review=True),
                name='birth_review_distinct_pending_institutional',
            ),
            models.UniqueConstraint(fields=['admitted_birth'], condition=Q(admitted_birth__isnull=False), name='one_review_per_admitted_birth'),
        ]
