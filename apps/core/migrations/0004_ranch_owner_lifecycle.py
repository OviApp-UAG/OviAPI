import hashlib
import json
import unicodedata
import uuid

import django.db.models.deletion
from django.conf import settings
from django.db import migrations, models


def backfill_ranch_match_keys(apps, schema_editor):
    Ranch = apps.get_model('core', 'Ranch')
    queryset = Ranch.objects.using(schema_editor.connection.alias)

    def key(*parts):
        canonical = [' '.join(unicodedata.normalize('NFKC', value).casefold().split()) for value in parts]
        return hashlib.sha256(json.dumps(canonical, ensure_ascii=False).encode()).hexdigest()

    batch = []
    for ranch in queryset.only('id', 'name', 'country', 'state', 'municipality', 'locality', 'upp').iterator():
        ranch.location_match_key = key(ranch.name, ranch.country, ranch.state, ranch.municipality, ranch.locality)
        ranch.upp_match_key = key(ranch.upp) if ranch.upp.strip() else ''
        batch.append(ranch)
        if len(batch) == 500:
            queryset.bulk_update(batch, ['location_match_key', 'upp_match_key'])
            batch.clear()
    if batch:
        queryset.bulk_update(batch, ['location_match_key', 'upp_match_key'])


class Migration(migrations.Migration):
    dependencies = [
        ('core', '0003_auditoria_inmutable'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.AddField(
            model_name='operacion', name='response_data', field=models.JSONField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='operacion', name='device_id', field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AddConstraint(
            model_name='operacion',
            constraint=models.CheckConstraint(
                condition=models.Q(device_id__isnull=False) | models.Q(response_data__isnull=False),
                name='operation_device_or_online_result',
            ),
        ),
        migrations.AlterField(
            model_name='ranch', name='descriptive_location', field=models.CharField(max_length=1000),
        ),
        migrations.AlterField(model_name='ranch', name='locality', field=models.CharField(max_length=120)),
        migrations.AlterField(model_name='ranch', name='municipality', field=models.CharField(max_length=120)),
        migrations.AlterField(model_name='ranch', name='state', field=models.CharField(max_length=120)),
        migrations.AddField(
            model_name='ranch', name='location_match_key',
            field=models.CharField(db_index=True, default='', editable=False, max_length=64),
        ),
        migrations.AddField(
            model_name='ranch', name='upp_match_key',
            field=models.CharField(db_index=True, default='', editable=False, max_length=64),
        ),
        migrations.RunPython(backfill_ranch_match_keys, migrations.RunPython.noop),
        migrations.CreateModel(
            name='RanchOwnerInvitation',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('created_by_type', models.CharField(choices=[('USER', 'Usuario'), ('SYSTEM', 'Sistema')], default='SYSTEM', max_length=6)),
                ('created_by_rule', models.CharField(blank=True, default='', max_length=100)),
                ('version', models.PositiveIntegerField(default=1)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('phone', models.CharField(max_length=16)),
                ('permissions', models.JSONField(default=list)),
                ('status', models.CharField(choices=[
                    ('PENDING', 'Pendiente'), ('ACCEPTED', 'Aceptada'), ('REJECTED', 'Rechazada'),
                    ('CANCELLED', 'Cancelada'), ('EXPIRED', 'Caducada'),
                ], default='PENDING', max_length=10)),
                ('expires_at', models.DateTimeField()),
                ('accepted_at', models.DateTimeField(null=True)),
                ('cancelled_at', models.DateTimeField(null=True)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                                related_name='%(class)s_created', to=settings.AUTH_USER_MODEL)),
                ('invited_by', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                                related_name='sent_ranch_owner_invitations', to=settings.AUTH_USER_MODEL)),
                ('ranch', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                           related_name='owner_invitations', to='core.ranch')),
                ('recipient', models.ForeignKey(null=True, on_delete=django.db.models.deletion.PROTECT,
                                               related_name='ranch_owner_invitations', to=settings.AUTH_USER_MODEL)),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                                related_name='%(class)s_updated', to=settings.AUTH_USER_MODEL)),
            ],
            options={'indexes': [
                models.Index(fields=['ranch', 'phone', 'status', 'expires_at'], name='owner_invite_ranch_phone'),
                models.Index(fields=['phone', 'status', 'expires_at'], name='owner_invite_inbox'),
            ]},
        ),
    ]
