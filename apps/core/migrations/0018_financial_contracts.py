from django.db import migrations, models


def normalize_counterparties(apps, schema_editor):
    Entry = apps.get_model("core", "FinancialEntry")
    for row in Entry.objects.exclude(contraparte__isnull=True).iterator():
        if isinstance(row.contraparte, str):
            Entry.objects.filter(pk=row.pk).update(contraparte={"nombre": row.contraparte})


class Migration(migrations.Migration):
    dependencies = [("core", "0017_financialentry_productive_fact_annulled_and_more")]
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
        migrations.RunSQL(
            """CREATE FUNCTION core_financial_closure_immutable() RETURNS trigger AS $$
            BEGIN RAISE EXCEPTION 'Un cierre emitido es inmutable'; END;
            $$ LANGUAGE plpgsql;
            CREATE TRIGGER core_financial_closure_immutable
            BEFORE UPDATE OR DELETE ON core_financialperiodclosure
            FOR EACH ROW EXECUTE FUNCTION core_financial_closure_immutable();""",
            "DROP TRIGGER IF EXISTS core_financial_closure_immutable ON core_financialperiodclosure; "
            "DROP FUNCTION IF EXISTS core_financial_closure_immutable();",
        ),
    ]
