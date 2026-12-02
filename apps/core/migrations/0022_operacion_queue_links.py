from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [('core', '0021_alter_operacion_association_alter_operacion_status')]

    operations = [
        migrations.AddField(
            model_name='operacion',
            name='queue_links',
            field=models.JSONField(default=dict, blank=True),
        ),
    ]
