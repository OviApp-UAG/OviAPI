import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0024_financial_lot_allocations'),
    ]

    operations = [
        migrations.CreateModel(
            name='BirthCorrectionRequest',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(class)s_created', to=settings.AUTH_USER_MODEL)),
                ('created_by_type', models.CharField(choices=[('USER', 'Usuario'), ('SYSTEM', 'Sistema')], default='SYSTEM', max_length=6)),
                ('created_by_rule', models.CharField(blank=True, default='', max_length=100)),
                ('version', models.PositiveIntegerField(default=1)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(class)s_updated', to=settings.AUTH_USER_MODEL)),
                ('birth', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='correction_requests', to='core.parto')),
                ('affiliation', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='birth_corrections', to='core.afiliacion')),
                ('resource_version', models.PositiveIntegerField()),
                ('proposed_changes', models.JSONField()),
                ('evidence_ids', models.JSONField(default=list)),
                ('reason', models.CharField(max_length=1000)),
                ('no_evidence_reason', models.CharField(blank=True, max_length=1000)),
                ('previous_request', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, to='core.birthcorrectionrequest')),
                ('status', models.CharField(default='PENDING', max_length=12)),
                ('resolved_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='birth_corrections_resolved', to=settings.AUTH_USER_MODEL)),
                ('resolved_at', models.DateTimeField(blank=True, null=True)),
                ('decision_reason', models.CharField(blank=True, max_length=1000)),
            ],
            options={
                'indexes': [models.Index(fields=['affiliation', 'status', 'created_at'], name='birth_correct_worklist')],
                'constraints': [models.CheckConstraint(condition=models.Q(models.Q(('resolved_at__isnull', True), ('resolved_by__isnull', True), ('status', 'PENDING')), models.Q(('resolved_at__isnull', False), ('status__in', ('CANCELLED', 'APPROVED', 'REJECTED'))), _connector='OR'), name='birth_correct_resolution_state')],
            },
        ),
    ]
