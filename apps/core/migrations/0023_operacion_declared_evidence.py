from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('core', '0022_operacion_queue_links')]

    operations = [
        migrations.AddField(
            model_name='operacion', name='declared_evidence',
            field=models.JSONField(default=list, blank=True),
        ),
        migrations.AddField(
            model_name='operacion', name='reviewed_capture_at',
            field=models.DateTimeField(null=True, blank=True),
        ),
    ]
