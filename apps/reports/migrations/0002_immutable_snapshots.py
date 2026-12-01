from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [('reports', '0001_initial')]
    operations = [migrations.RunSQL(
        """CREATE FUNCTION reports_snapshot_immutable() RETURNS trigger AS $$
        BEGIN RAISE EXCEPTION 'Una instantánea emitida es inmutable'; END;
        $$ LANGUAGE plpgsql;
        CREATE TRIGGER reports_snapshot_immutable BEFORE UPDATE OR DELETE ON reports_indicatorsnapshot
        FOR EACH ROW EXECUTE FUNCTION reports_snapshot_immutable();""",
        'DROP TRIGGER IF EXISTS reports_snapshot_immutable ON reports_indicatorsnapshot; '
        'DROP FUNCTION IF EXISTS reports_snapshot_immutable();',
    )]
