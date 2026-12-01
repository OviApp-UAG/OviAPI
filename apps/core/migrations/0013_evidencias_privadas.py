"""API-020: evidencias privadas y archivos pendientes (ADR-006, DOC-003 §1.7.6 y §1.7.13).

1. Completa ``EvidenceFile`` («Archivo»): huella de entrada y huella almacenada por separado,
   versión del objeto, huella de la carga, confirmación y motivo de rechazo.
2. Ajusta las filas previas a los estados publicados en DOC-002 §1.6.2.F. Ningún servicio
   anterior creaba archivos, así que en una base normal no hay filas que tocar; si existieran:
   ``PENDING`` pasa a ``UPLOADING`` y ``CONFIRMED`` a ``AVAILABLE`` con su huella y la fecha de
   su última modificación como confirmación. Al revertir se restauran esos dos estados; un
   archivo ``REJECTED`` vuelve a ``PENDING`` porque el esquema anterior no tenía rechazo.
3. Crea las restricciones y ``EvidenceLink`` («VinculoEvidencia») con destino tipado único.
4. Crea el disparador ``core_evidencefile_inmutable`` (activo también en modo réplica): la
   identidad de la carga y la clave del objeto no cambian nunca; un archivo disponible o
   rechazado no cambia de estado, tipo, tamaño ni huellas; un archivo disponible no se borra.
   No hay disparador de TRUNCATE: lo usan ``TransactionTestCase`` y ``manage.py flush``.
"""

import django.db.models.deletion
import uuid
from django.conf import settings
from django.db import migrations, models

SQL_DISPARADOR = """
CREATE OR REPLACE FUNCTION core_evidencefile_inmutable() RETURNS trigger AS $$
BEGIN
    IF TG_OP = 'DELETE' THEN
        IF OLD.status = 'AVAILABLE' THEN
            RAISE EXCEPTION 'core_evidencefile_inmutable: una evidencia disponible no se borra'
                USING ERRCODE = '23514', CONSTRAINT = 'evidencefile_disponible_no_se_borra';
        END IF;
        RETURN OLD;
    END IF;
    IF NEW.id IS DISTINCT FROM OLD.id
       OR NEW.object_key IS DISTINCT FROM OLD.object_key
       OR NEW.ranch_id IS DISTINCT FROM OLD.ranch_id
       OR NEW.uploader_id IS DISTINCT FROM OLD.uploader_id
       OR NEW.purpose IS DISTINCT FROM OLD.purpose
       OR NEW.input_sha256 IS DISTINCT FROM OLD.input_sha256
       OR NEW.input_size_bytes IS DISTINCT FROM OLD.input_size_bytes
       OR NEW.upload_fingerprint IS DISTINCT FROM OLD.upload_fingerprint THEN
        RAISE EXCEPTION 'core_evidencefile_inmutable: la identidad y la clave del objeto son inmutables por file_id'
            USING ERRCODE = '23514', CONSTRAINT = 'evidencefile_identidad_inmutable',
                  HINT = 'Otros bytes requieren un file_id nuevo.';
    END IF;
    IF OLD.status <> 'UPLOADING' AND (
           NEW.status IS DISTINCT FROM OLD.status
           OR NEW.content_type IS DISTINCT FROM OLD.content_type
           OR NEW.size_bytes IS DISTINCT FROM OLD.size_bytes
           OR NEW.stored_sha256 IS DISTINCT FROM OLD.stored_sha256
           OR NEW.object_version IS DISTINCT FROM OLD.object_version
           OR NEW.confirmed_at IS DISTINCT FROM OLD.confirmed_at
           OR NEW.rejection_reason IS DISTINCT FROM OLD.rejection_reason) THEN
        RAISE EXCEPTION 'core_evidencefile_inmutable: un archivo disponible o rechazado no se reescribe'
            USING ERRCODE = '23514', CONSTRAINT = 'evidencefile_resuelto_inmutable',
                  HINT = 'Sustituir una evidencia crea otro archivo y otro vínculo.';
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;

CREATE TRIGGER core_evidencefile_inmutable
BEFORE UPDATE OR DELETE ON core_evidencefile
FOR EACH ROW EXECUTE FUNCTION core_evidencefile_inmutable();

-- Activo también con session_replication_role = replica.
ALTER TABLE core_evidencefile ENABLE ALWAYS TRIGGER core_evidencefile_inmutable;
"""

SQL_DISPARADOR_REVERSO = """
DROP TRIGGER IF EXISTS core_evidencefile_inmutable ON core_evidencefile;
DROP FUNCTION IF EXISTS core_evidencefile_inmutable();
"""


def ajustar_filas_previas(apps, schema_editor):
    EvidenceFile = apps.get_model('core', 'EvidenceFile')
    archivos = EvidenceFile.objects.using(schema_editor.connection.alias)
    archivos.update(input_size_bytes=models.F('size_bytes'))
    archivos.filter(status='CONFIRMED').update(
        status='AVAILABLE', stored_sha256=models.F('input_sha256'), confirmed_at=models.F('updated_at'),
    )
    archivos.exclude(status__in=['AVAILABLE', 'REJECTED']).update(status='UPLOADING')


def restaurar_estados_previos(apps, schema_editor):
    EvidenceFile = apps.get_model('core', 'EvidenceFile')
    archivos = EvidenceFile.objects.using(schema_editor.connection.alias)
    archivos.filter(status='AVAILABLE').update(status='CONFIRMED')
    archivos.exclude(status='CONFIRMED').update(status='PENDING')


class Migration(migrations.Migration):

    dependencies = [
        ('core', '0012_transferproposal_transferproposalmember'),
        migrations.swappable_dependency(settings.AUTH_USER_MODEL),
    ]

    operations = [
        migrations.RenameField(model_name='evidencefile', old_name='sha256', new_name='input_sha256'),
        migrations.AddField(
            model_name='evidencefile', name='input_size_bytes',
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name='evidencefile', name='stored_sha256',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
        migrations.AddField(
            model_name='evidencefile', name='object_version',
            field=models.CharField(blank=True, default='', max_length=1024),
        ),
        migrations.AddField(
            model_name='evidencefile', name='upload_fingerprint',
            field=models.CharField(blank=True, default='', max_length=64),
        ),
        migrations.AddField(
            model_name='evidencefile', name='confirmed_at',
            field=models.DateTimeField(blank=True, null=True),
        ),
        migrations.AddField(
            model_name='evidencefile', name='rejection_reason',
            field=models.CharField(blank=True, default='', max_length=40),
        ),
        migrations.RunPython(ajustar_filas_previas, restaurar_estados_previos),
        migrations.AlterField(
            model_name='evidencefile', name='status',
            field=models.CharField(
                choices=[('UPLOADING', 'En carga'), ('AVAILABLE', 'Disponible'), ('REJECTED', 'Rechazado')],
                default='UPLOADING', max_length=20,
            ),
        ),
        migrations.AlterField(
            model_name='evidencefile', name='content_type',
            field=models.CharField(blank=True, default='', max_length=80),
        ),
        migrations.AlterField(
            model_name='evidencefile', name='object_key',
            field=models.CharField(max_length=1000, unique=True),
        ),
        migrations.AddConstraint(
            model_name='evidencefile',
            constraint=models.CheckConstraint(
                condition=models.Q(('status__in', ['UPLOADING', 'AVAILABLE', 'REJECTED'])),
                name='evidencefile_estado_valido',
            ),
        ),
        migrations.AddConstraint(
            model_name='evidencefile',
            constraint=models.CheckConstraint(
                condition=models.Q(
                    ('input_sha256__regex', '^[0-9a-f]{64}$'),
                    models.Q(('stored_sha256', ''), ('stored_sha256__regex', '^[0-9a-f]{64}$'), _connector='OR'),
                ),
                name='evidencefile_huellas_validas',
            ),
        ),
        migrations.AddConstraint(
            model_name='evidencefile',
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(('status', 'AVAILABLE'), _negated=True),
                    models.Q(('confirmed_at__isnull', False), models.Q(('stored_sha256', ''), _negated=True)),
                    _connector='OR',
                ),
                name='evidencefile_disponible_confirmado',
            ),
        ),
        migrations.AddConstraint(
            model_name='evidencefile',
            constraint=models.CheckConstraint(
                condition=models.Q(
                    models.Q(('status', 'REJECTED'), models.Q(('rejection_reason', ''), _negated=True)),
                    models.Q(models.Q(('status', 'REJECTED'), _negated=True), ('rejection_reason', '')),
                    _connector='OR',
                ),
                name='evidencefile_rechazo_coherente',
            ),
        ),
        migrations.AddConstraint(
            model_name='evidencefile',
            constraint=models.CheckConstraint(
                condition=models.Q(('object_key', ''), _negated=True), name='evidencefile_clave_no_vacia',
            ),
        ),
        migrations.CreateModel(
            name='EvidenceLink',
            fields=[
                ('id', models.UUIDField(default=uuid.uuid4, editable=False, primary_key=True, serialize=False)),
                ('created_at', models.DateTimeField(auto_now_add=True)),
                ('created_by_type', models.CharField(choices=[('USER', 'Usuario'), ('SYSTEM', 'Sistema')], default='SYSTEM', max_length=6)),
                ('created_by_rule', models.CharField(blank=True, default='', max_length=100)),
                ('version', models.PositiveIntegerField(default=1)),
                ('updated_at', models.DateTimeField(auto_now=True)),
                ('purpose', models.CharField(max_length=40)),
                ('linked_at', models.DateTimeField()),
                ('unlinked_at', models.DateTimeField(blank=True, null=True)),
                ('resolution_id', models.UUIDField(blank=True, null=True)),
                ('animal', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='evidence_links', to='core.animal')),
                ('birth', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='evidence_links', to='core.parto')),
                ('created_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(class)s_created', to=settings.AUTH_USER_MODEL)),
                ('file', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='links', to='core.evidencefile')),
                ('ranch', models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name='evidence_links', to='core.ranch')),
                ('replaces_link', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='replaced_by', to='core.evidencelink')),
                ('updated_by', models.ForeignKey(blank=True, null=True, on_delete=django.db.models.deletion.PROTECT, related_name='%(class)s_updated', to=settings.AUTH_USER_MODEL)),
            ],
            options={
                'constraints': [
                    models.CheckConstraint(
                        condition=models.Q(
                            models.Q(('animal__isnull', False), ('birth__isnull', True)),
                            models.Q(('animal__isnull', True), ('birth__isnull', False)),
                            _connector='OR',
                        ),
                        name='evidencelink_un_solo_destino',
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(('animal__isnull', False), ('unlinked_at__isnull', True)),
                        fields=('file', 'animal'), name='uniq_evidencelink_archivo_animal_activo',
                    ),
                    models.UniqueConstraint(
                        condition=models.Q(('birth__isnull', False), ('unlinked_at__isnull', True)),
                        fields=('file', 'birth'), name='uniq_evidencelink_archivo_parto_activo',
                    ),
                    models.CheckConstraint(
                        condition=models.Q(
                            ('replaces_link__isnull', True),
                            models.Q(('replaces_link', models.F('id')), _negated=True),
                            _connector='OR',
                        ),
                        name='evidencelink_sustituye_otro',
                    ),
                ],
            },
        ),
        migrations.RunSQL(sql=SQL_DISPARADOR, reverse_sql=SQL_DISPARADOR_REVERSO),
    ]
