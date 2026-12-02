from django.conf import settings
from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [('privacy', '0001_initial')]
    operations = [
        migrations.AddField('privacyrequest', 'resolution_data', models.JSONField(default=dict)),
        migrations.AddField('privacyrequest', 'submitted_by', models.ForeignKey(
            settings.AUTH_USER_MODEL, null=True, blank=True,
            on_delete=django.db.models.deletion.PROTECT, related_name='submitted_privacy_requests')),
        migrations.AddField('privacyrequest', 'verification_reference', models.CharField(max_length=500, blank=True, default='')),
        migrations.RunSQL(
            """CREATE FUNCTION privacy_treatment_immutable() RETURNS trigger AS $$
            BEGIN
                IF TG_OP = 'DELETE' THEN RAISE EXCEPTION 'La disposición es inmutable'; END IF;
                IF (to_jsonb(NEW) - 'reapplied_count' - 'last_reapplied_at') IS DISTINCT FROM
                   (to_jsonb(OLD) - 'reapplied_count' - 'last_reapplied_at') THEN
                    RAISE EXCEPTION 'La disposición es inmutable';
                END IF;
                RETURN NEW;
            END; $$ LANGUAGE plpgsql;
            CREATE TRIGGER privacy_treatment_immutable BEFORE UPDATE OR DELETE
            ON privacy_privacytreatmentrecord FOR EACH ROW EXECUTE FUNCTION privacy_treatment_immutable();""",
            'DROP TRIGGER IF EXISTS privacy_treatment_immutable ON privacy_privacytreatmentrecord; '
            'DROP FUNCTION IF EXISTS privacy_treatment_immutable();',
        ),
    ]
