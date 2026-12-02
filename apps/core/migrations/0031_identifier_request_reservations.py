from django.db import migrations


RESERVATION_GUARD = """
CREATE FUNCTION core_guard_identifier_request_reservation()
RETURNS trigger AS $$
DECLARE
    is_management boolean;
    identifier_kind text;
BEGIN
    IF NEW.tipo NOT IN ('CHIP', 'FOLIO_GENEALOGICO', 'TAG', 'MANAGEMENT')
       OR NEW.status NOT IN ('ACTIVE', 'RETIRED') THEN
        RETURN NEW;
    END IF;
    is_management := NEW.tipo IN ('TAG', 'MANAGEMENT');
    identifier_kind := CASE WHEN is_management THEN 'MANAGEMENT' ELSE NEW.tipo END;
    PERFORM pg_advisory_xact_lock(hashtextextended(
        identifier_kind || chr(31) || NEW.valor || chr(31)
        || CASE WHEN is_management THEN NEW.ranch_id::text ELSE '' END, 0));
    IF EXISTS (
        SELECT 1 FROM core_identificadoranimal AS existing
        WHERE existing.id <> NEW.id AND existing.valor = NEW.valor
          AND existing.status IN ('ACTIVE', 'RETIRED')
          AND ((is_management AND existing.tipo IN ('TAG', 'MANAGEMENT') AND existing.ranch_id = NEW.ranch_id)
               OR (NOT is_management AND existing.tipo = NEW.tipo))
          AND (existing.animal_id <> NEW.animal_id OR (existing.status = 'ACTIVE' AND NEW.status = 'ACTIVE'))
    ) THEN
        RAISE EXCEPTION 'identifier reserved'
            USING ERRCODE = '23505', CONSTRAINT = 'official_identifier_reservation_guard';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER core_identifier_request_reservation_guard
BEFORE INSERT OR UPDATE OF tipo, valor, status, animal_id, ranch_id ON core_identificadoranimal
FOR EACH ROW EXECUTE FUNCTION core_guard_identifier_request_reservation();
"""


class Migration(migrations.Migration):
    dependencies = [('core', '0030_identifier_requests')]

    operations = [migrations.RunSQL(RESERVATION_GUARD, reverse_sql="""
        DROP TRIGGER core_identifier_request_reservation_guard ON core_identificadoranimal;
        DROP FUNCTION core_guard_identifier_request_reservation();
    """)]
