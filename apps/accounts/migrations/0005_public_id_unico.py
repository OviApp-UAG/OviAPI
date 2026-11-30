# API-005: el identificador público queda obligatorio y único.

import uuid

import apps.accounts.models
from django.db import migrations, models


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0004_asignar_public_id'),
    ]

    operations = [
        migrations.AlterField(
            model_name='user',
            name='public_id',
            field=models.UUIDField(default=uuid.uuid4, editable=False, unique=True),
        ),
        # El administrador genera un nombre técnico opaco cuando no se indica.
        migrations.AlterModelManagers(
            name='user',
            managers=[
                ('objects', apps.accounts.models.OviUserManager()),
            ],
        ),
    ]
