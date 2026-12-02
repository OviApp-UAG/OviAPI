from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0026_import_birth_evidence")]

    operations = [
        migrations.AddField(
            model_name="operacion",
            name="capture_contrastada_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="operacion",
            name="capture_window_start_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="operacion",
            name="capture_window_end_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="operacion",
            name="accepted_at",
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name="operacion",
            name="temporal_review_reason",
            field=models.CharField(blank=True, default="", max_length=40),
        ),
    ]
