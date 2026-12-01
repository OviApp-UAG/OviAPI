"""API-015: la reserva de SINIIGA no depende del emisor.

Requiere que 0013_verificacion_identificadores (generada con makemigrations) ya exista.
"""

from django.db import migrations

GUARD_SINIIGA_SIN_EMISOR = """
CREATE OR REPLACE FUNCTION core_guard_official_identifier_reservation()
RETURNS trigger AS $$
BEGIN
    IF NEW.tipo IN ('SINIIGA', 'OFFICIAL') AND NEW.status IN ('ACTIVE', 'RETIRED') THEN
        PERFORM pg_advisory_xact_lock(hashtextextended(
            NEW.tipo || chr(31) || NEW.valor || chr(31) || CASE WHEN NEW.tipo = 'SINIIGA' THEN '' ELSE NEW.emisor END, 0));
        IF EXISTS (
            SELECT 1 FROM core_identificadoranimal AS reservation
            WHERE reservation.tipo = NEW.tipo
              AND reservation.valor = NEW.valor
              AND (NEW.tipo = 'SINIIGA' OR reservation.emisor = NEW.emisor)
              AND reservation.status IN ('ACTIVE', 'RETIRED')
              AND reservation.animal_id <> NEW.animal_id
        ) THEN
            RAISE EXCEPTION 'official identifier reserved for another animal'
                USING ERRCODE = '23505', CONSTRAINT = 'official_identifier_reservation_guard';
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

GUARD_ORIGINAL_CON_EMISOR = """
CREATE OR REPLACE FUNCTION core_guard_official_identifier_reservation()
RETURNS trigger AS $$
BEGIN
    IF NEW.tipo IN ('SINIIGA', 'OFFICIAL') AND NEW.status IN ('ACTIVE', 'RETIRED') THEN
        PERFORM pg_advisory_xact_lock(hashtextextended(NEW.tipo || chr(31) || NEW.valor || chr(31) || NEW.emisor, 0));
        IF EXISTS (
            SELECT 1 FROM core_identificadoranimal AS reservation
            WHERE reservation.tipo = NEW.tipo
              AND reservation.valor = NEW.valor
              AND reservation.emisor = NEW.emisor
              AND reservation.status IN ('ACTIVE', 'RETIRED')
              AND reservation.animal_id <> NEW.animal_id
        ) THEN
            RAISE EXCEPTION 'official identifier reserved for another animal'
                USING ERRCODE = '23505', CONSTRAINT = 'official_identifier_reservation_guard';
        END IF;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""


class Migration(migrations.Migration):
    dependencies = [("core", "0013_verificacion_identificadores")]

    operations = [migrations.RunSQL(sql=GUARD_SINIIGA_SIN_EMISOR, reverse_sql=GUARD_ORIGINAL_CON_EMISOR)]
