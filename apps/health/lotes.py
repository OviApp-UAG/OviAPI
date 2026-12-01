"""Aplicación sanitaria por lote: miembros exactos, exclusiones y una sola unidad de negocio.

API-033 (RF-08, REGLAS 6.1, DOC-002 §1.6.7, ADR-005 «Fotos y lotes»). El lote se confirma
completo o no se confirma: una referencia que no pertenece al rancho en la fecha del hecho
rechaza toda la captura antes de aplicar nada. Cada animal incluido recibe su propia
aplicación en la cartilla; un excluido queda con su motivo y sin aplicación. La lista
guardada no se deriva del corral ni del inventario y ninguna ruta la modifica después.
"""
from django.db.models import Q
from rest_framework.exceptions import NotFound, ValidationError

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import instant
from apps.animals.domain_models import AnimalFact
from apps.animals.models import Animal, EstanciaAnimal
from apps.core.domain import json_data, metadata, ranch_today, require_access, require_responsible
from apps.core.exceptions import StateConflict

from . import services
from .models import HealthApplication, TreatmentBatch, TreatmentBatchMember

KIND = 'TREATMENT_BATCH_CREATE'
CHUNK = 500
INCLUDED, EXCLUDED = TreatmentBatchMember.INCLUDED, TreatmentBatchMember.EXCLUDED


def _stays_on(ranch, identities, day):
    """Estancia de cada animal en este rancho que cubre la fecha del hecho.

    Los animales se bloquean en orden de identidad (el rancho y sus vínculos ya los bloqueó
    ``write_operation``): el mismo orden que usan las demás escrituras por lote.
    """
    list(Animal.objects.select_for_update().filter(pk__in=identities).order_by('pk').values_list('pk', flat=True))
    rows = EstanciaAnimal.objects.filter(ranch=ranch, animal_id__in=identities, entry_date__lte=day).filter(
        Q(exit_date__isnull=True) | Q(exit_date__gte=day),
    ).exclude(status='ANNULLED').order_by('entry_date', 'created_at')
    # Como en ``actor_stay``: si hubiera más de una, vale la de ingreso más reciente.
    return {stay.animal_id: stay for stay in rows}


def _foreign_references(values, stays):
    """Rutas públicas de las referencias que no son miembros del rancho en esa fecha.

    La respuesta es la misma para un animal inexistente, ajeno o fuera de su estancia: un
    UUID válido no acredita pertenencia ni revela dónde está el animal.
    """
    errors = {}
    missing = {index: ['El animal no pertenece al rancho en la fecha del hecho.']
               for index, identity in enumerate(values['animal_ids']) if identity not in stays}
    if missing:
        errors['animal_ids'] = missing
    missing = {index: {'animal_id': ['El animal no pertenece al rancho en la fecha del hecho.']}
               for index, item in enumerate(values.get('excluded_animal_ids', [])) if item['animal_id'] not in stays}
    if missing:
        errors['excluded_animal_ids'] = missing
    return errors


def create_batch(actor, ranch, values):
    """Crea el lote dentro de ``write_operation``: permiso revalidado y rancho bloqueado."""
    day = values['fecha_efectiva']
    services.require_clinical_validation(actor, ranch, values)
    if day > ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'No declares una aplicación futura como realizada.'})
    product = services.application_product(values)
    responsible = require_responsible(ranch.pk, values['responsable_id'])

    included = values['animal_ids']
    excluded = values.get('excluded_animal_ids', [])
    stays = _stays_on(ranch, [*included, *(item['animal_id'] for item in excluded)], day)
    errors = _foreign_references(values, stays)
    if errors:
        raise ValidationError(errors)
    # Misma regla que la cartilla individual: no se aplica a quien ya había muerto.
    if AnimalFact.objects.filter(animal_id__in=included, kind='DEATH', annulled=False, effective_date__lt=day).exists():
        raise StateConflict()

    common = services.application_fields(actor, values, product, responsible)
    batch = TreatmentBatch.objects.create(**metadata(actor), ranch=ranch, **common)
    applications = [HealthApplication(**metadata(actor), animal_id=identity, stay=stays[identity], **common)
                    for identity in included]
    HealthApplication.objects.bulk_create(applications, batch_size=CHUNK)
    members = [TreatmentBatchMember(**metadata(actor), batch=batch, ranch=ranch, animal_id=row.animal_id, stay=row.stay,
                                    inclusion_status=INCLUDED, application=row) for row in applications]
    members += [TreatmentBatchMember(**metadata(actor), batch=batch, ranch=ranch, animal_id=item['animal_id'],
                                     stay=stays[item['animal_id']], inclusion_status=EXCLUDED, reason=item['motivo'])
                for item in excluded]
    TreatmentBatchMember.objects.bulk_create(members, batch_size=CHUNK)

    data = batch_data(batch)
    audit = {key: data[key] for key in data if key not in ('id', 'version', 'created_at', 'updated_at', 'resultados')}
    # El resultado durable de la operación es la identidad del lote; su contenido no cambia
    # después, así que cada reintento lo vuelve a leer igual sin duplicar el expediente.
    return batch, {'id': str(batch.pk), 'version': batch.version}, {'after': audit, **services.audit_context(actor, batch)}


def batch_data(batch):
    """Lote con sus incluidos, excluidos y el resultado de cada miembro.

    Solo usa lo que quedó guardado con el lote. Una corrección posterior de la aplicación de
    un animal vive en su cartilla y no reescribe lo que el lote registró.
    """
    members = list(batch.members.order_by('animal_id').values('animal_id', 'inclusion_status', 'reason', 'application_id'))
    included = [member for member in members if member['inclusion_status'] == INCLUDED]
    excluded = [member for member in members if member['inclusion_status'] == EXCLUDED]
    return json_data({
        'id': batch.pk, 'version': batch.version,
        'created_at': instant(batch.created_at), 'updated_at': instant(batch.updated_at),
        'tipo': 'TREATMENT_BATCH',
        'fecha_efectiva': batch.effective_date, 'hora_efectiva': instant(batch.effective_time),
        'responsable_id': batch.responsible.public_id,
        'actor_id': batch.created_by.public_id if batch.created_by_id else None,
        'producto_id': batch.product.identity, 'producto_version': batch.product.revision,
        'cantidad': batch.amount, 'unidad': batch.unit, 'via': batch.route, 'motivo': batch.reason,
        'proxima_fecha': batch.next_date,
        'retiro_carne_dias': batch.withdrawal_meat_days, 'retiro_leche_dias': batch.withdrawal_milk_days,
        'animal_ids': [member['animal_id'] for member in included],
        'excluded_animal_ids': [{'animal_id': member['animal_id'], 'motivo': member['reason']} for member in excluded],
        'total_incluidos': len(included), 'total_excluidos': len(excluded),
        'resultados': [{
            'animal_id': member['animal_id'], 'inclusion_status': member['inclusion_status'],
            'resultado': 'APPLIED' if member['inclusion_status'] == INCLUDED else 'NOT_APPLIED',
            'tratamiento_id': member['application_id'], 'motivo': member['reason'] or None,
        } for member in members],
    })


def load_batch(ranch_id, batch_id):
    """El lote dentro del rancho de la ruta; quien llama ya autorizó la acción."""
    batch = TreatmentBatch.objects.select_related('product', 'responsible', 'created_by').filter(
        pk=batch_id, ranch_id=ranch_id).first()
    if batch is None:
        raise NotFound()
    return batch


def get_batch(actor, ranch_id, batch_id):
    """Lectura sin efectos: autoriza la consulta sanitaria y busca el lote dentro de la ruta."""
    require_access(actor, ranch_id, PermissionCode.HEALTH_READ, section='HEALTH')
    return load_batch(ranch_id, batch_id)

