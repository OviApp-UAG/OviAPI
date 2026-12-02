import django.db.models.deletion
from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0025_birth_correction_request")]

    operations = [
        migrations.CreateModel(
            name="ImportBirthEvidence",
            fields=[
                ("unit", models.OneToOneField(
                    on_delete=django.db.models.deletion.PROTECT, primary_key=True, related_name="birth_evidence",
                    serialize=False, to="core.importunit")),
                ("file", models.OneToOneField(
                    on_delete=django.db.models.deletion.PROTECT, related_name="import_birth_evidence", to="core.evidencefile")),
                ("linked_at", models.DateTimeField()),
            ],
        ),
    ]
