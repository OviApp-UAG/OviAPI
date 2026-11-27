# API-005: identidad pública, consentimiento, unicidad solo de contactos
# verificados, desafíos de verificación y límite de registro por origen.

import uuid

import django.db.models.deletion
import django.db.models.functions.text
from django.conf import settings
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0002_user_closed_at_user_email_verified_and_more'),
    ]

    operations = [
        # public_id se agrega sin unicidad; 0004 asigna un UUID distinto a cada
        # cuenta existente y 0005 lo vuelve único y obligatorio.
        migrations.AddField(
            model_name='user',
            name='public_id',
            field=models.UUIDField(editable=False, null=True),
        ),
        migrations.AddField(
            model_name='user',
            name='nombre',
            field=models.CharField(blank=True, default='', max_length=120),
        ),
        migrations.AddField(
            model_name='user',
            name='privacy_notice_version',
            field=models.CharField(blank=True, default='', max_length=32),
        ),
        migrations.AddField(
            model_name='user',
            name='privacy_accepted_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='user',
            name='version',
            field=models.PositiveIntegerField(default=1),
        ),
        migrations.AddField(
            model_name='user',
            name='updated_at',
            field=models.DateTimeField(auto_now=True),
        ),
        # El teléfono declarado deja de ser único globalmente.
        migrations.AlterField(
            model_name='user',
            name='phone',
            field=models.CharField(blank=True, max_length=32, null=True),
        ),
        migrations.AddConstraint(
            model_name='user',
            constraint=models.UniqueConstraint(
                condition=models.Q(('phone_verified', True)),
                fields=('phone',),
                name='uniq_verified_phone',
            ),
        ),
        migrations.AddConstraint(
            model_name='user',
            constraint=models.UniqueConstraint(
                django.db.models.functions.text.Lower('email'),
                condition=models.Q(('email_verified', True)),
                name='uniq_verified_email',
            ),
        ),
        migrations.AddConstraint(
            model_name='user',
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ('phone_verified', False),
                    models.Q(('phone__isnull', False), models.Q(('phone', ''), _negated=True)),
                    _connector='OR',
                ),
                name='verified_phone_not_empty',
            ),
        ),
        migrations.AddConstraint(
            model_name='user',
            constraint=models.CheckConstraint(
                condition=models.Q(('email_verified', False), models.Q(('email', ''), _negated=True), _connector='OR'),
                name='verified_email_not_empty',
            ),
        ),
        migrations.AddConstraint(
            model_name='user',
            constraint=models.CheckConstraint(condition=models.Q(('version__gte', 1)), name='user_version_positive'),
        ),
        migrations.CreateModel(
            name='DesafioVerificacion',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('channel', models.CharField(choices=[('PHONE', 'Teléfono'), ('EMAIL', 'Correo')], max_length=10)),
                ('destination_hash', models.CharField(max_length=64)),
                ('code_hash', models.CharField(max_length=64)),
                ('created_at', models.DateTimeField()),
                ('expires_at', models.DateTimeField()),
                ('attempts', models.PositiveSmallIntegerField(default=0)),
                ('status', models.CharField(
                    choices=[
                        ('PENDING', 'Pendiente'), ('VERIFIED', 'Verificado'),
                        ('SUPERSEDED', 'Sustituido'), ('LOCKED', 'Bloqueado por intentos'),
                    ],
                    default='PENDING',
                    max_length=12,
                )),
                ('verified_at', models.DateTimeField(blank=True, null=True)),
                ('origin_hash', models.CharField(max_length=64)),
                ('user', models.ForeignKey(
                    on_delete=django.db.models.deletion.CASCADE,
                    related_name='desafios_verificacion',
                    to=settings.AUTH_USER_MODEL,
                )),
            ],
            options={
                'indexes': [
                    models.Index(fields=['user', 'created_at'], name='desafio_user_created_idx'),
                    models.Index(fields=['origin_hash', 'created_at'], name='desafio_origin_created_idx'),
                    models.Index(fields=['destination_hash', 'created_at'], name='desafio_dest_created_idx'),
                ],
                'constraints': [
                    models.CheckConstraint(
                        condition=models.Q(('expires_at__gt', models.F('created_at'))),
                        name='desafio_expires_after_created',
                    ),
                    models.CheckConstraint(condition=models.Q(('attempts__lte', 5)), name='desafio_max_attempts'),
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(('code_hash', ''), _negated=True),
                            models.Q(('origin_hash', ''), _negated=True),
                            models.Q(('destination_hash', ''), _negated=True),
                        ),
                        name='desafio_hashes_not_empty',
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(('status', 'PENDING')),
                        fields=('user', 'channel'),
                        name='uniq_pending_desafio_user_channel',
                    ),
                ],
            },
        ),
        migrations.CreateModel(
            name='RegistroOrigen',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('origin_hash', models.CharField(max_length=64)),
                ('created_at', models.DateTimeField()),
            ],
            options={
                'indexes': [models.Index(fields=['origin_hash', 'created_at'], name='registro_origin_created_idx')],
            },
        ),
    ]
