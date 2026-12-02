"""Consolidation requests and immutable canonical aliases, without rewriting history."""
import uuid
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


def common_fields():
    return [
        ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
        ('created_at', models.DateTimeField(auto_now_add=True)),
        ('created_by_type', models.CharField(choices=[('USER', 'Usuario'), ('SYSTEM', 'Sistema')], default='SYSTEM', max_length=6)),
        ('created_by_rule', models.CharField(blank=True, default='', max_length=100)),
        ('version', models.PositiveIntegerField(default=1)),
        ('updated_at', models.DateTimeField(auto_now=True)),
        ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
            related_name='%(class)s_created', to=settings.AUTH_USER_MODEL)),
        ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
            related_name='%(class)s_updated', to=settings.AUTH_USER_MODEL)),
    ]


class Migration(migrations.Migration):
    dependencies = [('core', '0013_revision_duplicados_parto'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.CreateModel(name='AnimalConsolidationRequest', fields=common_fields() + [
            ('canonical_version', models.PositiveIntegerField()),
            ('duplicate_version', models.PositiveIntegerField()),
            ('reason', models.CharField(max_length=1000)),
            ('evidence_ids', models.JSONField(default=list)),
            ('no_evidence_reason', models.CharField(blank=True, max_length=1000)),
            ('status', models.CharField(default='PENDING', max_length=12)),
            ('decision_reason', models.CharField(blank=True, max_length=1000)),
            ('resolved_at', models.DateTimeField(blank=True, null=True)),
            ('ranch', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='core.ranch')),
            ('canonical', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='canonical_requests', to='core.animal')),
            ('duplicate', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='duplicate_requests', to='core.animal')),
            ('resolved_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                related_name='consolidations_resolved', to=settings.AUTH_USER_MODEL)),
        ], options={'constraints': [
            models.CheckConstraint(condition=~models.Q(canonical=models.F('duplicate')), name='consolidation_distinct_rows'),
            models.CheckConstraint(condition=models.Q(status__in=['PENDING', 'APPROVED', 'REJECTED', 'CANCELLED']), name='consolidation_known_status'),
        ]}),
        migrations.CreateModel(name='AnimalIdentityAlias', fields=common_fields() + [
            ('ranch', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, to='core.ranch')),
            ('duplicate', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name='identity_alias', to='core.animal')),
            ('canonical', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='identity_aliases', to='core.animal')),
            ('resolution', models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, to='core.animalconsolidationrequest')),
        ], options={'constraints': [
            models.CheckConstraint(condition=~models.Q(canonical=models.F('duplicate')), name='alias_not_itself'),
        ]}),
        migrations.RunSQL(
            sql="""CREATE FUNCTION core_identity_alias_guard() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN RAISE EXCEPTION 'Canonical identity history is immutable' USING ERRCODE = '42501'; END $$;
            CREATE TRIGGER core_identity_alias_immutable BEFORE UPDATE OR DELETE ON core_animalidentityalias
            FOR EACH ROW EXECUTE FUNCTION core_identity_alias_guard();
            ALTER TABLE core_animalidentityalias ENABLE ALWAYS TRIGGER core_identity_alias_immutable;""",
            reverse_sql="""DROP TRIGGER IF EXISTS core_identity_alias_immutable ON core_animalidentityalias;
            DROP FUNCTION IF EXISTS core_identity_alias_guard();"""),
    ]
