from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('core', '0026_import_birth_evidence')]

    operations = [
        migrations.AddField(
            model_name='transferproposal', name='delivery_date',
            field=models.DateField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='transferproposalmember', name='destination_folio',
            field=models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT,
                                    to='core.folioestancia'),
        ),
    ]
