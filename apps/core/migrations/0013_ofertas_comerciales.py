"""API-054: oferta comercial. La oferta, su estancia, su animal y su rancho coinciden también en SQL."""

import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models


# La pareja estancia/animal y estancia/rancho se conserva frente a escrituras directas, como en 0009.
FORWARD = (
    'ALTER TABLE core_offer ADD CONSTRAINT offer_stay_animal_fk '
    'FOREIGN KEY (stay_id, animal_id) REFERENCES core_estanciaanimal (id, animal_id) '
    'DEFERRABLE INITIALLY DEFERRED; '
    'ALTER TABLE core_offer ADD CONSTRAINT offer_stay_ranch_fk '
    'FOREIGN KEY (stay_id, ranch_id) REFERENCES core_estanciaanimal (id, ranch_id) '
    'DEFERRABLE INITIALLY DEFERRED;'
)
REVERSE = (
    'ALTER TABLE core_offer DROP CONSTRAINT IF EXISTS offer_stay_ranch_fk; '
    'ALTER TABLE core_offer DROP CONSTRAINT IF EXISTS offer_stay_animal_fk;'
)


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0012_transferproposal_transferproposalmember'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.CreateModel(
            name='Offer',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('created_by_type', models.CharField(choices=[('USER', 'Usuario'), ('SYSTEM', 'Sistema')], default='SYSTEM', max_length=6)),
                ('created_by_rule', models.CharField(blank=True, default='', max_length=100)),
                ('version', models.PositiveIntegerField(default=1)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('status', models.CharField(default='DRAFT', max_length=20)),
                ('description', models.CharField(max_length=1000)),
                ('price_mxn', models.DecimalField(blank=True, decimal_places=2, max_digits=12, null=True)),
                ('municipality', models.CharField(max_length=120)),
                ('contact_channel', models.CharField(max_length=10)),
                ('contact_value', models.CharField(max_length=254)),
                ('contact_consent_at', models.DateTimeField(blank=True, null=True)),
                ('visibility', models.CharField(default='ASSOCIATION', max_length=20)),
                ('publisher_access_revision', models.PositiveIntegerField(blank=True, null=True)),
                ('public_fields', models.JSONField(default=list)),
                ('public_snapshot', models.JSONField(blank=True, null=True)),
                ('published_at', models.DateTimeField(blank=True, null=True)),
                ('pause_reason', models.CharField(blank=True, default='', max_length=1000)),
                ('reserved_at', models.DateTimeField(blank=True, null=True)),
                ('reservation_note', models.CharField(blank=True, default='', max_length=500)),
                ('closed_at', models.DateTimeField(blank=True, null=True)),
                ('closure_kind', models.CharField(blank=True, default='', max_length=24)),
                ('closure_reason', models.CharField(blank=True, default='', max_length=1000)),
                ('affiliation', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='offers', to='core.afiliacion')),
                ('animal', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='offers', to='core.animal')),
                ('association', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='offers', to='core.association')),
                ('closed_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('contact_consent_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(class)s_created', to=settings.AUTH_USER_MODEL)),
                ('movement', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='offers', to='core.animalfact')),
                ('photos', models.ManyToManyField(blank=True, related_name='offers', to='core.evidencefile')),
                ('published_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='+', to=settings.AUTH_USER_MODEL)),
                ('publisher_link', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='published_offers', to='core.vinculo')),
                ('ranch', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='offers', to='core.ranch')),
                ('stay', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='offers', to='core.estanciaanimal')),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(class)s_updated', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'indexes': [models.Index(fields=['association', 'status'], name='offer_audience_status'), models.Index(fields=['ranch', 'status'], name='offer_ranch_status')],
                'constraints': [models.CheckConstraint(condition=models.Q(('status__in', ('DRAFT', 'PUBLISHED', 'PAUSED', 'RESERVED', 'CLOSED'))), name='offer_known_status'), models.CheckConstraint(condition=models.Q(('visibility__in', ('ASSOCIATION',))), name='offer_known_visibility'), models.CheckConstraint(condition=models.Q(('contact_channel__in', ('PHONE', 'EMAIL'))), name='offer_known_contact_channel'), models.CheckConstraint(condition=models.Q(models.Q(('description', ''), _negated=True), models.Q(('municipality', ''), _negated=True), models.Q(('contact_value', ''), _negated=True)), name='offer_public_text_not_empty'), models.CheckConstraint(condition=models.Q(('price_mxn__isnull', True), ('price_mxn__gt', 0), _connector='OR'), name='offer_price_positive_or_unknown'), models.UniqueConstraint(condition=models.Q(('status', 'CLOSED'), _negated=True), fields=('stay',), name='uniq_open_offer_per_stay'), models.CheckConstraint(condition=models.Q(models.Q(('status__in', ('PUBLISHED', 'RESERVED')), _negated=True), models.Q(('affiliation__isnull', False), ('association__isnull', False), ('contact_consent_at__isnull', False), ('contact_consent_by__isnull', False), ('public_snapshot__isnull', False), ('published_at__isnull', False), ('published_by__isnull', False), ('publisher_access_revision__isnull', False), ('publisher_link__isnull', False)), _connector='OR'), name='offer_listed_requires_confirmation'), models.CheckConstraint(condition=models.Q(models.Q(('status', 'CLOSED'), ('closed_at__isnull', False), ('closure_kind__in', ('SALE', 'COMMERCIAL', 'DEATH', 'SLAUGHTER', 'EXIT', 'PERMISSION_WITHDRAWN'))), models.Q(models.Q(('status', 'CLOSED'), _negated=True), ('closed_at__isnull', True), ('closure_kind', '')), _connector='OR'), name='offer_closure_consistent'), models.CheckConstraint(condition=models.Q(models.Q(('closure_kind', 'SALE'), ('movement__isnull', False)), models.Q(models.Q(('closure_kind', 'SALE'), _negated=True), ('movement__isnull', True)), _connector='OR'), name='offer_sale_requires_movement')],
            },
        ),
        migrations.RunSQL(FORWARD, REVERSE),
    ]
