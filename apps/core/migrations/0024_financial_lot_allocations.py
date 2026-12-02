from django.db import migrations, models
from django.db.models import Q


class Migration(migrations.Migration):
    dependencies = [('core', '0023_operacion_declared_evidence')]

    operations = [
        migrations.AddField(
            model_name='financialcostallocation', name='lote_id', field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AlterField(
            model_name='financialcostallocation', name='animal_id', field=models.UUIDField(blank=True, null=True),
        ),
        migrations.AlterModelOptions(name='financialcostallocation', options={'ordering': ('animal_id', 'lote_id')}),
        migrations.AddConstraint(
            model_name='financialcostallocation',
            constraint=models.UniqueConstraint(fields=('entry', 'lote_id'), name='uniq_fin_alloc_entry_lot'),
        ),
        migrations.AddConstraint(
            model_name='financialcostallocation',
            constraint=models.CheckConstraint(condition=(Q(animal_id__isnull=False, lote_id__isnull=True)
                | Q(animal_id__isnull=True, lote_id__isnull=False, criterio='DIRECT', animal_dias__isnull=True)),
                name='fin_alloc_one_target'),
        ),
    ]
