"""API-027: primer envío, coincidencia y resolución de los posibles duplicados de parto."""

import django.db.models.deletion
from django.conf import settings
from django.core.exceptions import ValidationError
from django.db import migrations, models


def marcar_revisiones_previas(apps, schema_editor):
    """Completa las revisiones que ya existían con lo que API-027 guarda al recibir la captura.

    Hasta ahora una captura afiliada sin gestación o fuera del mes quedaba con el motivo
    institucional aunque también repitiera un parto, y ninguna guardaba cuál era el primero.
    No cambia motivo, estado ni versión: solo anota la necesidad institucional y, si existe,
    el primer parto recibido de la misma madre (por gestación; si no, por fecha efectiva).
    """
    BirthReview = apps.get_model('core', 'BirthReview')
    Parto = apps.get_model('core', 'Parto')
    using = schema_editor.connection.alias
    BirthReview.objects.using(using).filter(reason='INSTITUTIONAL_REVIEW').update(institutional_review=True)
    pending = BirthReview.objects.using(using).filter(
        status='UNDER_REVIEW', first_birth__isnull=True, first_review__isnull=True,
    ).order_by('created_at', 'pk')
    for review in pending:
        payload = review.payload if isinstance(review.payload, dict) else {}
        births = Parto.objects.using(using).filter(
            ranch_id=review.ranch_id, mother_id=review.mother_id, created_at__lt=review.created_at,
        ).exclude(status='ANNULLED').order_by('created_at', 'pk')
        first, basis = None, ''
        try:
            if payload.get('gestacion_id'):
                first, basis = births.filter(pregnancy_id=payload['gestacion_id']).first(), 'PREGNANCY'
            if first is None and payload.get('fecha_efectiva'):
                first, basis = births.filter(effective_date=payload['fecha_efectiva']).first(), 'MOTHER_DATE'
        except (ValueError, TypeError, ValidationError):
            continue  # Una captura vieja con datos ilegibles se queda como estaba.
        if first is not None:
            BirthReview.objects.using(using).filter(pk=review.pk).update(first_birth=first, match_basis=basis)


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0012_transferproposal_transferproposalmember'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='birthreview',
            name='admitted_birth',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='admitted_reviews', to='core.parto'),
        ),
        migrations.AddField(
            model_name='birthreview',
            name='decision',
            field=models.CharField(blank=True, default='', max_length=20),
        ),
        migrations.AddField(
            model_name='birthreview',
            name='first_birth',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='duplicate_reviews', to='core.parto'),
        ),
        migrations.AddField(
            model_name='birthreview',
            name='first_review',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='later_reviews', to='core.birthreview'),
        ),
        migrations.AddField(
            model_name='birthreview',
            name='first_version_reviewed',
            field=models.PositiveIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='birthreview',
            name='institutional_review',
            field=models.BooleanField(default=False),
        ),
        migrations.AddField(
            model_name='birthreview',
            name='match_basis',
            field=models.CharField(blank=True, default='', max_length=12),
        ),
        migrations.AddField(
            model_name='birthreview',
            name='resolution_reason',
            field=models.CharField(blank=True, default='', max_length=1000),
        ),
        migrations.AddField(
            model_name='birthreview',
            name='resolved_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='birthreview',
            name='resolved_by',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='birth_reviews_resolved', to=settings.AUTH_USER_MODEL),
        ),
        migrations.AddIndex(
            model_name='birthreview',
            index=models.Index(fields=['ranch', 'mother', 'status'], name='birth_review_ranch_mother'),
        ),
        migrations.AddConstraint(
            model_name='birthreview',
            constraint=models.CheckConstraint(condition=models.Q(('status__in', ['UNDER_REVIEW', 'CONFIRMED', 'REJECTED'])), name='birth_review_known_status'),
        ),
        migrations.AddConstraint(
            model_name='birthreview',
            constraint=models.CheckConstraint(condition=models.Q(('decision__in', ['', 'LINK_DUPLICATE', 'ADMIT_DISTINCT'])), name='birth_review_known_decision'),
        ),
        migrations.AddConstraint(
            model_name='birthreview',
            constraint=models.CheckConstraint(condition=models.Q(('match_basis__in', ['', 'PREGNANCY', 'MOTHER_DATE'])), name='birth_review_known_match'),
        ),
        migrations.AddConstraint(
            model_name='birthreview',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('first_birth__isnull', True), ('first_review__isnull', True), ('match_basis', '')), models.Q(('first_birth__isnull', False), ('first_review__isnull', True), models.Q(('match_basis', ''), _negated=True)), models.Q(('first_birth__isnull', True), ('first_review__isnull', False), models.Q(('match_basis', ''), _negated=True)), _connector='OR'), name='birth_review_single_first'),
        ),
        migrations.AddConstraint(
            model_name='birthreview',
            constraint=models.CheckConstraint(condition=models.Q(('first_review', models.F('id')), _negated=True), name='birth_review_not_its_own_first'),
        ),
        migrations.AddConstraint(
            model_name='birthreview',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('decision', ''), ('first_version_reviewed__isnull', True), ('resolution_reason', ''), ('resolved_at__isnull', True), ('resolved_by__isnull', True)), models.Q(models.Q(('decision', ''), _negated=True), ('first_version_reviewed__isnull', False), ('resolved_at__isnull', False), ('resolved_by__isnull', False), models.Q(('resolution_reason', ''), _negated=True), models.Q(('first_birth__isnull', False), ('first_review__isnull', False), _connector='OR')), _connector='OR'), name='birth_review_resolution_complete'),
        ),
        migrations.AddConstraint(
            model_name='birthreview',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('decision', 'LINK_DUPLICATE'), _negated=True), models.Q(('admitted_birth__isnull', True), ('status', 'REJECTED')), _connector='OR'), name='birth_review_linked_is_not_admitted'),
        ),
        migrations.AddConstraint(
            model_name='birthreview',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('admitted_birth__isnull', False), ('status', 'CONFIRMED')), models.Q(models.Q(('status', 'CONFIRMED'), _negated=True), ('admitted_birth__isnull', True)), _connector='OR'), name='birth_review_confirmed_has_birth'),
        ),
        migrations.AddConstraint(
            model_name='birthreview',
            constraint=models.CheckConstraint(condition=models.Q(models.Q(('decision', 'ADMIT_DISTINCT'), ('status', 'UNDER_REVIEW'), _negated=True), ('institutional_review', True), _connector='OR'), name='birth_review_distinct_pending_institutional'),
        ),
        migrations.AddConstraint(
            model_name='birthreview',
            constraint=models.UniqueConstraint(condition=models.Q(('admitted_birth__isnull', False)), fields=('admitted_birth',), name='one_review_per_admitted_birth'),
        ),
        # Al final: los datos se tocan cuando el esquema ya no cambia en esta transacción.
        migrations.RunPython(marcar_revisiones_previas, migrations.RunPython.noop),
    ]
