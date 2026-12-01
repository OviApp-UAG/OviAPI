import uuid
from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('core', '0012_transferproposal_transferproposalmember'), migrations.swappable_dependency(settings.AUTH_USER_MODEL)]
    operations = [
        migrations.AddField(model_name='vinculo', name='delegated_ranches',
            field=models.ManyToManyField(to='core.ranch', blank=True, related_name='institutional_assignments')),
        migrations.AlterField(model_name='operacion', name='ranch',
            field=models.ForeignKey(to='core.ranch', on_delete=django.db.models.deletion.PROTECT,
                                   related_name='operaciones', null=True, blank=True)),
        migrations.AddField(model_name='operacion', name='association',
            field=models.ForeignKey(to='core.association', on_delete=django.db.models.deletion.PROTECT, null=True, blank=True)),
        migrations.AddConstraint(model_name='operacion', constraint=models.CheckConstraint(
            condition=(models.Q(ranch__isnull=False, association__isnull=True)
                       | models.Q(ranch__isnull=True, association__isnull=False)), name='operation_exact_scope')),
        migrations.CreateModel(name='InstitutionalInvitation', fields=[
            ('id', models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False, serialize=False)),
            ('created_at', models.DateTimeField(auto_now_add=True)),
            ('created_by_type', models.CharField(max_length=6, default='SYSTEM', choices=[('USER', 'Usuario'), ('SYSTEM', 'Sistema')])),
            ('created_by_rule', models.CharField(max_length=100, blank=True, default='')),
            ('version', models.PositiveIntegerField(default=1)),
            ('updated_at', models.DateTimeField(auto_now=True)),
            ('phone', models.CharField(max_length=16)),
            ('profile', models.CharField(max_length=40)),
            ('profile_version', models.CharField(max_length=20, default='1.0')),
            ('permissions', models.JSONField(default=list)),
            ('expires_at', models.DateTimeField()),
            ('status', models.CharField(max_length=10, default='PENDING', choices=[(x, x) for x in ('PENDING', 'ACCEPTED', 'REJECTED', 'CANCELLED', 'EXPIRED')])),
            ('association', models.ForeignKey(to='core.association', on_delete=django.db.models.deletion.PROTECT)),
            ('accepted_link', models.ForeignKey(to='core.vinculo', on_delete=django.db.models.deletion.PROTECT, null=True)),
            ('created_by', models.ForeignKey(to=settings.AUTH_USER_MODEL, on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='%(class)s_created')),
            ('updated_by', models.ForeignKey(to=settings.AUTH_USER_MODEL, on_delete=django.db.models.deletion.PROTECT, null=True, blank=True, related_name='%(class)s_updated')),
            ('invited_by', models.ForeignKey(to=settings.AUTH_USER_MODEL, on_delete=django.db.models.deletion.PROTECT, related_name='institutional_invitations_sent')),
            ('ranches', models.ManyToManyField(to='core.ranch', blank=True)),
        ], options={'indexes': [models.Index(fields=['phone', 'status', 'expires_at'], name='institutional_invitation_inbox')]}),
    ]
