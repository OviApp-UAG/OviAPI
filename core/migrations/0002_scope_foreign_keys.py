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
            ],
            state_operations=[],
        ),
    ]
