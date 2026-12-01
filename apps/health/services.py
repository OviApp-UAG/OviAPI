"""Aplicaciones reales, avisos derivados y reconocimiento atómico con el movimiento."""
from datetime import date
from uuid import uuid4
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError, NotFound
from apps.accounts.access_policy import PermissionCode
from apps.core.domain import actor_stay, require_access, metadata, json_data, ranch_today, require_responsible, evidence_for
from apps.core.domain import effective_time
from apps.core.exceptions import StateConflict, VersionConflict
from apps.accounts.serializers import instant
from apps.synchronization.models import Operacion
from apps.synchronization.services import fingerprint_payload
from apps.animals.domain_models import AnimalFact
from .models import HealthProduct, HealthApplication, WithdrawalAlert, WithdrawalAcknowledgement
from .retiro_sanitario import Aplicacion, withdrawal_status, movement_alerts


def applications(stay, cut):
    return [Aplicacion(str(row.pk), str(row.animal_id), str(row.product.identity), row.product.revision,
                       row.effective_date, row.withdrawal_meat_days, row.withdrawal_milk_days, row.annulled)
            for row in HealthApplication.objects.filter(stay=stay, effective_date__lte=cut).select_related('product')]


def withdrawal(stay, cut):
    return withdrawal_status(applications(stay, cut), cut)


def alerts(stay, cut, movement='VENTA'):
    """Caché de una proyección: GET no cambia tratamientos ni registra aceptación."""
    result = []
    versions = list(HealthApplication.objects.filter(stay=stay, effective_date__lte=cut).order_by('pk').values_list('id', 'version'))
    for calculated in movement_alerts(str(stay.animal_id), applications(stay, cut), movement, cut):
        fingerprint = fingerprint_payload({'calculation': calculated, 'application_versions': versions})
        row, _ = WithdrawalAlert.objects.get_or_create(
            animal_id=stay.animal_id, ranch_id=stay.ranch_id, destination=calculated['destino'], fingerprint=fingerprint,
            defaults={'data': json_data(calculated), 'created_by_type': 'SYSTEM', 'created_by_rule': 'withdrawal_projection'},
        )
        result.append({**row.data, 'alerta_id': str(row.pk), 'version': row.version})
    return result


WITHDRAWAL_FIELDS = ('retiro_carne_dias', 'retiro_leche_dias')


def declares_withdrawal(values):
    """Solo un retiro con valor es una validación; ausente o ``null`` es «no verificado»."""
    return any(values.get(name) is not None for name in WITHDRAWAL_FIELDS)


def require_clinical_validation(actor, ranch, values):
    """El retiro es validación profesional (REGLAS 6.1): la firma quien transcribe.

    Nombrar a un veterinario como responsable de la aplicación no le da al capturista la
    facultad de registrar el retiro en su nombre.
    """
    if declares_withdrawal(values):
        require_access(actor, ranch.pk, PermissionCode.HEALTH_VALIDATE_CLINICAL, professional=True, section='HEALTH')


def application_product(values):
    """Versión exacta del producto, compatible con la unidad y la vía capturadas."""
    product = HealthProduct.objects.filter(identity=values['producto_id'], revision=values['producto_version'], active=True).first()
    if product is None:
        raise ValidationError({'producto_id': 'Producto/versión no disponible.'})
    latest = HealthProduct.objects.filter(identity=product.identity).order_by('-revision').first()
    if not latest.active and values['fecha_efectiva'] >= latest.created_at.date():
        raise ValidationError({'producto_id': 'El producto está desactivado para nuevas aplicaciones.'})
    if values['unidad'] != product.unit:
        raise ValidationError({'unidad': 'La unidad no corresponde a la versión del producto; no se convierte la dosis implícitamente.'})
    if product.details.get('via') and values['via'] != product.details['via']:
        raise ValidationError({'via': 'La vía no corresponde a la versión del producto.'})
    return product


def application_fields(actor, values, product, responsible):
    """Campos comunes de una aplicación individual y de un lote, tal como se capturaron."""
    return {
        'product': product, 'effective_date': values['fecha_efectiva'], 'responsible': responsible,
        'effective_time': effective_time(values['fecha_efectiva'], values.get('hora_efectiva')),
        'amount': values['cantidad'], 'unit': values['unidad'], 'route': values['via'], 'reason': values['motivo'],
        'next_date': values.get('proxima_fecha'),
        'withdrawal_meat_days': values.get('retiro_carne_dias'), 'withdrawal_milk_days': values.get('retiro_leche_dias'),
        'withdrawal_verified_by': actor if declares_withdrawal(values) else None,
    }


def audit_context(actor, row):
    """Datos del hecho para la auditoría: el responsable se anota cuando no es quien transcribe."""
    return {'responsable': row.responsible if row.responsible_id != actor.pk else None,
            'fecha_efectiva': row.effective_date, 'hora_efectiva': row.effective_time}


def receipt_for(actor, operation_id):
    """Acuse de ADR-005: la base común de la operación ya confirmada, sin el expediente."""
    operation = Operacion.objects.get(author=actor, operation_id=operation_id)
    return {
        'operation_id': str(operation.operation_id), 'status': operation.status,
        'received_at': instant(operation.received_at),
        'resource_id': str(operation.resource_id) if operation.resource_id else None,
        'resource_version': operation.resource_version,
    }


def create_treatment(actor, ranch, animal_id, values):
    stay = actor_stay(actor, ranch.pk, animal_id, PermissionCode.HEALTH_CAPTURE, on=values['fecha_efectiva'], lock=True, section='HEALTH')
    if values['fecha_efectiva'] > ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'No declares una aplicación futura como realizada.'})
    if stay.animal.facts.filter(kind='DEATH', annulled=False, effective_date__lt=values['fecha_efectiva']).exists():
        raise StateConflict()
    require_clinical_validation(actor, ranch, values)
    product = application_product(values)
    responsible = require_responsible(ranch.pk, values['responsable_id'])
    row = HealthApplication.objects.create(
        **metadata(actor), animal_id=animal_id, stay=stay, **application_fields(actor, values, product, responsible),
    )
    data = treatment_data(row, batch_id=None)
    return row, data, {'after': audited(data), **audit_context(actor, row)}


def batch_of(row):
    try:
        return row.batch_member.batch_id
    except ObjectDoesNotExist:
        return None


def audited(data):
    """Lo que entra a la auditoría: el hecho, sin las marcas de tiempo del registro."""
    return {key: value for key, value in json_data(data).items() if key not in ('created_at', 'updated_at')}


_UNSET = object()


def treatment_data(row, batch_id=_UNSET):
    """Evento/Sanidad de DOC-002 §1.6.2.F: ``actor_id`` transcribió y ``responsable_id`` aplicó."""
    if batch_id is _UNSET:
        batch_id = batch_of(row)
    return {'id': str(row.pk), 'version': row.version,
            'created_at': instant(row.created_at), 'updated_at': instant(row.updated_at),
            'tipo': 'TREATMENT', 'animal_id': str(row.animal_id),
            'lote_id': str(batch_id) if batch_id else None,
            'fecha_efectiva': row.effective_date,
            'hora_efectiva': row.effective_time,
            'producto_id': str(row.product.identity), 'producto_version': row.product.revision,
            'cantidad': row.amount, 'unidad': row.unit, 'via': row.route, 'motivo': row.reason,
            'retiro_carne_dias': row.withdrawal_meat_days, 'retiro_leche_dias': row.withdrawal_milk_days,
            'responsable_id': str(row.responsible.public_id),
            'actor_id': str(row.created_by.public_id) if row.created_by_id else None,
            'proxima_fecha': row.next_date}


def correct_treatment(actor, ranch, animal_id, treatment_id, values):
    from apps.ranches.models import Vinculo
    stay = actor_stay(actor, ranch.pk, animal_id, PermissionCode.HEALTH_CAPTURE, lock=True, section='HEALTH')
    row = HealthApplication.objects.select_for_update().filter(pk=treatment_id, animal_id=animal_id, stay__ranch=ranch).first()
    if row is None:
        raise NotFound()
    if row.version != values['base_version']:
        raise VersionConflict()
    now = timezone.now()
    owner = Vinculo.objects.filter(user=actor, ranch=ranch, profile='OWNER', status='ACTIVE', valid_from__lte=now).filter(
        Q(valid_until__isnull=True) | Q(valid_until__gt=now)).exists()
    clinical = set(values) - {'operation_id', 'base_version', 'motivo', 'fecha_efectiva', 'hora_efectiva', 'responsable_id'}
    if not owner or clinical:
        require_access(actor, ranch.pk, PermissionCode.HEALTH_VALIDATE_CLINICAL, professional=True, section='HEALTH')
    before = json_data(treatment_data(row))
    if 'fecha_efectiva' in values and values['fecha_efectiva'] != row.effective_date and row.effective_time and 'hora_efectiva' not in values:
        raise ValidationError({'hora_efectiva': 'Confirma la hora o declara que es desconocida al cambiar la fecha.'})
    field_names = {'fecha_efectiva': 'effective_date', 'cantidad': 'amount', 'unidad': 'unit', 'via': 'route',
                   'proxima_fecha': 'next_date', 'retiro_carne_dias': 'withdrawal_meat_days', 'retiro_leche_dias': 'withdrawal_milk_days'}
    for public, internal in field_names.items():
        if public in values:
            setattr(row, internal, values[public])
    if 'hora_efectiva' in values:
        row.effective_time = effective_time(row.effective_date, values['hora_efectiva'])
    if 'responsable_id' in values:
        row.responsible = require_responsible(ranch.pk, values['responsable_id'])
    if 'producto_id' in values:
        row.product = HealthProduct.objects.filter(identity=values['producto_id'], revision=values['producto_version']).first()
        if row.product is None:
            raise ValidationError({'producto_id': 'Producto/versión no disponible.'})
    if (row.effective_date > ranch_today(ranch) or row.effective_date < row.stay.entry_date
            or (row.stay.exit_date and row.effective_date > row.stay.exit_date)):
        raise ValidationError({'fecha_efectiva': 'La fecha no corresponde a la estancia.'})
    if row.next_date and row.next_date < row.effective_date:
        raise ValidationError({'proxima_fecha': 'La siguiente aplicación no puede anteceder a esta.'})
    if row.unit != row.product.unit or (row.product.details.get('via') and row.route != row.product.details['via']):
        raise ValidationError({'unidad': 'Unidad/vía incompatible con el producto.'})
    if 'retiro_carne_dias' in values or 'retiro_leche_dias' in values:
        # Quitar un retiro también es un cambio clínico, pero sin ningún valor no hay qué verificar.
        declared = row.withdrawal_meat_days is not None or row.withdrawal_milk_days is not None
        row.withdrawal_verified_by = actor if declared else None
    if json_data(treatment_data(row)) == before:
        return row, treatment_data(row), {'skip': True}
    row.version += 1
    row.updated_by = actor
    row.save()
    after = treatment_data(row)
    return row, after, {'action': 'CORRECT', 'before': audited(before), 'after': audited(after), **audit_context(actor, row)}


def resolve_missing(actor, ranch, animal_id, report_id, values):
    stay = actor_stay(actor, ranch.pk, animal_id, PermissionCode.ANIMAL_EDIT_DIRECT, on=values['fecha_efectiva'], lock=True)
    report = AnimalFact.objects.select_for_update().filter(pk=report_id, animal_id=animal_id, stay__ranch=ranch, kind='MISSING', annulled=False).first()
    if report is None:
        raise NotFound()
    if report.version != values['base_version']:
        raise VersionConflict()
    if AnimalFact.objects.filter(resolves=report, annulled=False).exists():
        raise StateConflict()
    if not report.effective_date <= values['fecha_efectiva'] <= ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'La resolución debe seguir al reporte y no ser futura.'})
    row = AnimalFact.objects.create(**metadata(actor), animal_id=animal_id, stay=stay,
        kind='RECOVERED' if values['decision'] == 'RECOVERED' else 'MISSING_CLOSED', resolves=report,
        effective_time=effective_time(values['fecha_efectiva'], values.get('hora_efectiva')),
        effective_date=values['fecha_efectiva'], responsible=require_responsible(ranch.pk, values['responsable_id']), reason=values['motivo'])
    return row, {'id': str(row.pk), 'version': row.version, 'decision': values['decision'], 'fecha_efectiva': row.effective_date, 'report_id': str(report.pk)}


def acknowledge_movement(actor, stay, movement, kind, values):
    expected = alerts(stay, movement.effective_date, kind)
    received = values.get('alertas_reconocidas', [])
    keys = [(str(item['alerta_id']), item['version']) for item in received]
    required = {(item['alerta_id'], item['version']) for item in expected}
    if len(set(keys)) != len(keys):
        raise ValidationError({'alertas_reconocidas': 'No repitas avisos.'})
    # Un lote puede incluir avisos de otros miembros: el llamador comprueba el
    # conjunto total; aquí se exige el subconjunto exacto correspondiente al animal.
    if not required <= set(keys):
        raise ValidationError({'alertas_reconocidas': 'Consulta y reconoce los avisos vigentes y su versión.'})
    if expected and not values.get('motivo'):
        raise ValidationError({'motivo': 'Indica el motivo del movimiento con retiro.'})
    for item in expected:
        WithdrawalAcknowledgement.objects.create(
            **metadata(actor), alert_id=item['alerta_id'], alert_version=item['version'],
            responsible=movement.responsible, movement=movement, reason=values['motivo'],
        )
    return required


def create_fact(actor, ranch, animal_id, kind, values):
    permission = {'DEATH': PermissionCode.MORTALITY_CAPTURE, 'MISSING': PermissionCode.MORTALITY_CAPTURE,
                  'ISOLATION': PermissionCode.ISOLATION_CAPTURE, 'REINTEGRATION': PermissionCode.ISOLATION_CAPTURE,
                  'WEANING': PermissionCode.ANIMAL_CAPTURE, 'RECOVERED': PermissionCode.ANIMAL_EDIT_DIRECT}[kind]
    stay = actor_stay(actor, ranch.pk, animal_id, permission, on=values['fecha_efectiva'], lock=True)
    if values['fecha_efectiva'] > ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'La fecha no puede ser futura.'})
    if kind not in ('DEATH',) and not values.get('motivo'):
        raise ValidationError({'motivo': 'Indica el motivo.'})
    if kind == 'DEATH' and stay.facts.filter(kind='DEATH', annulled=False).exists():
        raise StateConflict()
    row = AnimalFact.objects.create(**metadata(actor), animal_id=animal_id, stay=stay, kind=kind,
        effective_date=values['fecha_efectiva'], responsible=require_responsible(ranch.pk, values['responsable_id']),
        effective_time=effective_time(values['fecha_efectiva'], values.get('hora_efectiva')),
        reason=values.get('motivo') or values.get('causa') or '')
    return row, {'id': str(row.pk), 'version': row.version, 'animal_id': str(animal_id), 'tipo': kind,
                 'fecha_efectiva': row.effective_date, 'motivo': row.reason}


def external_exit(actor, ranch, values):
    if len(set(values['animal_ids'])) != len(values['animal_ids']):
        raise ValidationError({'animal_ids': 'No repitas animales.'})
    kind = {'EXTERNAL_SALE': 'VENTA', 'DONATION': 'DONACION', 'SLAUGHTER': 'SACRIFICIO'}.get(values['tipo'], values['tipo'])
    if not values.get('motivo'):
        raise ValidationError({'motivo': 'Indica el motivo del movimiento.'})
    counterparty = values.get('destinatario_externo')
    if counterparty is not None and (not counterparty.get('nombre') or set(counterparty) - {'nombre', 'referencia', 'contacto'}):
        raise ValidationError({'destinatario_externo': 'Indica nombre y solo datos de contraparte admitidos.'})
    files = evidence_for(ranch.pk, values.get('evidence_ids', []), ['MOVEMENT', 'SALE'])
    needed, movements, group = set(), [], uuid4()
    versions = {str(item['animal_id']): item['version'] for item in values['versiones_origen']}
    permission = PermissionCode.MORTALITY_CAPTURE if kind == 'SACRIFICIO' else PermissionCode.MOVEMENT_CONFIRM
    for identity in sorted(values['animal_ids'], key=str):
        stay = actor_stay(actor, ranch.pk, identity, permission, on=values['fecha_efectiva'], lock=True)
        if stay.status != 'OPEN' or values['fecha_efectiva'] > ranch_today(ranch):
            raise StateConflict()
        from apps.animals.projections import state_input
        if state_input(stay, values['fecha_efectiva'])['estado_inventario'] not in ('ACTIVE', 'TRANSFER_PENDING'):
            raise StateConflict()
        if versions.get(str(identity)) != stay.animal.version:
            raise VersionConflict()
        row = AnimalFact.objects.create(**metadata(actor), animal_id=identity, stay=stay, kind='EXIT',
            exit_reason=kind, effective_date=values['fecha_efectiva'],
            effective_time=effective_time(values['fecha_efectiva'], values.get('hora_efectiva')),
            responsible=require_responsible(ranch.pk, values['responsable_id']), reason=values['motivo'],
            group_id=group, counterparty=counterparty if not movements else None,
            amount=values.get('importe_mxn') if not movements else None)
        row.evidence.set(files)
        needed |= acknowledge_movement(actor, stay, row, kind, values)
        stay.status, stay.exit_date = 'CLOSED', values['fecha_efectiva']
        stay.version += 1
        stay.save(update_fields=['status', 'exit_date', 'version', 'updated_at'])
        stay.animal.version += 1
        stay.animal.save(update_fields=['version', 'updated_at'])
        movements.append(row)
    if set((str(x['alerta_id']), x['version']) for x in values.get('alertas_reconocidas', [])) != needed:
        raise ValidationError({'alertas_reconocidas': 'Hay avisos ajenos o versiones desactualizadas.'})
    return movements[0], {'id': str(movements[0].pk), 'version': 1, 'movimientos': [str(m.pk) for m in movements],
                           'animal_ids': values['animal_ids'], 'autorizacion_sanitaria': False}
