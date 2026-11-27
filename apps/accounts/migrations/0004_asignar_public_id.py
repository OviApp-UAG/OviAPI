# API-005: asigna un identificador público distinto a cada cuenta existente.

import uuid

from django.db import migrations


def assign_public_ids(apps, schema_editor):
    User = apps.get_model('accounts', 'User')
    for user in User.objects.filter(public_id__isnull=True).only('pk'):
        User.objects.filter(pk=user.pk).update(public_id=uuid.uuid4())


class Migration(migrations.Migration):

    dependencies = [
        ('accounts', '0003_registro_y_verificacion'),
    ]

    operations = [
        migrations.RunPython(assign_public_ids, migrations.RunPython.noop),
    ]
