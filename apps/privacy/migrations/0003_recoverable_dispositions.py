from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('privacy', '0002_resolution_scope')]
    operations = [
        migrations.AddField('privacytreatmentrecord', 'recovery_data', models.JSONField(default=dict, editable=False)),
        migrations.AlterField('privacytreatmentrecord', 'privacy_request', models.OneToOneField(
            null=True, on_delete=django.db.models.deletion.PROTECT, related_name='treatment_record',
            to='privacy.privacyrequest')),
    ]
