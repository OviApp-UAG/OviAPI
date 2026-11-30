"""La pareja estancia/animal se conserva también frente a escrituras SQL."""
from django.db import migrations


TABLES = ('animalfact', 'healthapplication', 'reproductiveassessment')
FORWARD = '\n'.join(
    f'ALTER TABLE core_{table} ADD CONSTRAINT {table}_stay_animal_fk '
    'FOREIGN KEY (stay_id, animal_id) REFERENCES core_estanciaanimal (id, animal_id) '
    'DEFERRABLE INITIALLY DEFERRED;'
    for table in TABLES
)
REVERSE = '\n'.join(
    f'ALTER TABLE core_{table} DROP CONSTRAINT IF EXISTS {table}_stay_animal_fk;'
    for table in reversed(TABLES)
)


class Migration(migrations.Migration):
    dependencies = [('core', '0008_animalfact_one_active_missing_resolution_and_more')]
    operations = [migrations.RunSQL(FORWARD, REVERSE)]
