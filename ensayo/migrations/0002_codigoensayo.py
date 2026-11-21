# Buzón de la entrega de códigos de ensayo (API-005). Solo con config.settings_ensayo.

from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('ensayo', '0001_initial'),
    ]

    operations = [
        migrations.CreateModel(
            name='CodigoEnsayo',
            fields=[
                ('id', models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name='ID')),
                ('canal', models.CharField(max_length=10)),
                ('destino', models.CharField(max_length=254)),
                ('codigo', models.CharField(max_length=6)),
                ('pid', models.PositiveIntegerField()),
                ('creado', models.DateTimeField(auto_now_add=True)),
            ],
            options={
                'indexes': [models.Index(fields=['canal', 'destino', 'id'], name='codigo_ensayo_destino_idx')],
            },
        ),
    ]
