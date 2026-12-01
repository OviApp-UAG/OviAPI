from django.db import migrations, models


class Migration(migrations.Migration):
    dependencies = [("core", "0013_importsimulation_importtemplateorigin_importunit_and_more")]
    operations = [migrations.AddField(model_name="importappliedidentity", name="content_fingerprint",
        field=models.CharField(max_length=64, default="")),
        migrations.AddField(model_name="importsimulation", name="original_content", field=models.BinaryField(null=True)),
        migrations.AddField(model_name="importsimulation", name="file_expires_at", field=models.DateTimeField(null=True)),
        migrations.AddField(model_name="importsimulation", name="issued_context", field=models.JSONField(default=dict))]
