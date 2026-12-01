from django.db import migrations, models


def normalize_counterparties(apps, schema_editor):
    Entry = apps.get_model("core", "FinancialEntry")
    for row in Entry.objects.exclude(contraparte__isnull=True).iterator():
        if isinstance(row.contraparte, str):
            Entry.objects.filter(pk=row.pk).update(contraparte={"nombre": row.contraparte})


class Migration(migrations.Migration):
    dependencies = [("core", "0014_remove_financialentry_fin_proposal_starts_pending")]
    operations = [
        migrations.RunSQL(
            "UPDATE core_financialentry SET contraparte = to_json(contraparte)::text "
            "WHERE contraparte IS NOT NULL",
            migrations.RunSQL.noop,
        ),
        migrations.AlterField(
            model_name="financialentry", name="contraparte",
            field=models.JSONField(null=True, blank=True),
        ),
        migrations.RunPython(normalize_counterparties, migrations.RunPython.noop),
    ]
