from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('core', '0038_weaning_alert_acknowledgement')]

    operations = [
        migrations.AddField(
            model_name='healthapplication',
            name='effective_offset_minutes',
            field=models.SmallIntegerField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='treatmentbatch',
            name='effective_hour',
            field=models.CharField(blank=True, default='', max_length=32),
        ),
    ]
