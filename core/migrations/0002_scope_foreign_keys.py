from django.db import migrations


class Migration(migrations.Migration):
    dependencies = [("core", "0001_initial")]

    operations = [
        migrations.SeparateDatabaseAndState(
            database_operations=[
                migrations.RunSQL(
                    sql=(
                        "ALTER TABLE core_folioestancia "
                        "ADD CONSTRAINT folio_estancia_scope_fk "
                        "FOREIGN KEY (estancia_id, ranch_id) "
                        "REFERENCES core_estanciaanimal (id, ranch_id) "
                        "DEFERRABLE INITIALLY IMMEDIATE;"
                    ),
                    reverse_sql="ALTER TABLE core_folioestancia DROP CONSTRAINT folio_estancia_scope_fk;",
                ),
                migrations.RunSQL(
                    sql=(
                        "ALTER TABLE core_medicion "
                        "ADD CONSTRAINT medicion_stay_animal_fk "
                        "FOREIGN KEY (stay_id, animal_id) "
                        "REFERENCES core_estanciaanimal (id, animal_id) "
                        "DEFERRABLE INITIALLY IMMEDIATE;"
                    ),
                    reverse_sql="ALTER TABLE core_medicion DROP CONSTRAINT medicion_stay_animal_fk;",
                ),
                migrations.RunSQL(
                    sql=(
                        "ALTER TABLE core_parto "
                        "ADD CONSTRAINT birth_pregnancy_scope_fk "
                        "FOREIGN KEY (pregnancy_id, mother_id, ranch_id) "
                        "REFERENCES core_gestacion (id, mother_id, ranch_id) "
                        "DEFERRABLE INITIALLY IMMEDIATE;"
                    ),
                    reverse_sql="ALTER TABLE core_parto DROP CONSTRAINT birth_pregnancy_scope_fk;",
                ),
                migrations.RunSQL(
                    sql="""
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
                    CREATE TRIGGER core_identificadoranimal_reservation_guard
                    BEFORE INSERT OR UPDATE OF tipo, valor, emisor, status, animal_id
                    ON core_identificadoranimal
                    FOR EACH ROW EXECUTE FUNCTION core_guard_official_identifier_reservation();
                    """,
                    reverse_sql="""
                    DROP TRIGGER IF EXISTS core_identificadoranimal_reservation_guard ON core_identificadoranimal;
                    DROP FUNCTION IF EXISTS core_guard_official_identifier_reservation();
                    """,
                ),
            ],
            state_operations=[],
        ),
    ]
