"""Aplicaciones reales, avisos derivados y reconocimiento atómico con el movimiento."""
from datetime import date, timedelta, timezone as fixed_timezone
from uuid import uuid4
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ValidationError, NotFound, PermissionDenied
from apps.accounts.access_policy import PermissionCode, filter_authorized_ranch_ids
from apps.accounts.credentials import DatabaseAccreditationReader, ProfessionalAccreditation
from apps.core.domain import actor_stay, require_access, metadata, json_data, ranch_today, require_responsible
from apps.core.domain import effective_time
from apps.core.exceptions import StateConflict, VersionConflict
from apps.synchronization.services import fingerprint_payload
from apps.animals.domain_models import AnimalFact
from apps.ranches.models import Vinculo
from .models import HealthProduct, HealthApplication, WithdrawalAlert, WithdrawalAcknowledgement
from .retiro_sanitario import Aplicacion, withdrawal_status, movement_alerts


PRODUCT_DETAIL_FIELDS = ('principio_activo', 'concentracion', 'via', 'fabricante', 'fuente')


def catalog_ranch(actor, *, write=False):
    if write:
        now = timezone.now()
        ranch_ids = ProfessionalAccreditation.objects.filter(
            user=actor, active=True, valid_from__lte=now,
        ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now)).order_by('ranch_id').values_list(
            'ranch_id', flat=True,
        ).distinct()
        for ranch_id in ranch_ids:
            try:
                require_access(actor, ranch_id, PermissionCode.HEALTH_VALIDATE_CLINICAL, professional=True, section='HEALTH')
            except (PermissionDenied, NotFound):
                continue
            return ranch_id
    else:
        accreditation_reader = DatabaseAccreditationReader()
        for permission in (PermissionCode.HEALTH_READ, PermissionCode.HEALTH_CAPTURE, PermissionCode.HEALTH_VALIDATE_CLINICAL):
            ranch_ids = filter_authorized_ranch_ids(actor, permission, accreditation_reader=accreditation_reader)
            for ranch_id in sorted(ranch_ids):
                try:
                    require_access(actor, ranch_id, permission, section='HEALTH')
                except (PermissionDenied, NotFound):
                    continue
                return ranch_id
    raise PermissionDenied()


def product_data(row):
    return {
        'id': str(row.identity), 'version': row.revision,
        'created_at': row.created_at.isoformat(), 'updated_at': row.updated_at.isoformat(),
        'nombre': row.name, 'tipo': row.kind, 'unidad': row.unit, 'activo': row.active,
        **{key: row.details[key] for key in PRODUCT_DETAIL_FIELDS if key in row.details},
    }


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


def create_treatment(actor, ranch, animal_id, values, *, authority=None, resolve_responsible=require_responsible):
    stay = actor_stay(authority or actor, ranch.pk, animal_id, PermissionCode.HEALTH_CAPTURE, on=values['fecha_efectiva'], lock=True, section='HEALTH')
    if values['fecha_efectiva'] > ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'No declares una aplicación futura como realizada.'})
    application_time = effective_time(values['fecha_efectiva'], values.get('hora_efectiva'))
    require_event_before_death(stay.animal, values['fecha_efectiva'], application_time)
    if 'retiro_carne_dias' in values or 'retiro_leche_dias' in values:
        require_access(authority or actor, ranch.pk, PermissionCode.HEALTH_VALIDATE_CLINICAL, professional=True, section='HEALTH')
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
    responsible = resolve_responsible(ranch.pk, values['responsable_id'])
    row = HealthApplication.objects.create(
        **metadata(actor), animal_id=animal_id, stay=stay, product=product,
        effective_date=values['fecha_efectiva'], responsible=responsible, amount=values['cantidad'],
        effective_time=application_time,
        effective_offset_minutes=_offset_minutes(application_time),
        unit=values['unidad'], route=values['via'], reason=values['motivo'], next_date=values.get('proxima_fecha'),
        withdrawal_meat_days=values.get('retiro_carne_dias'), withdrawal_milk_days=values.get('retiro_leche_dias'),
        withdrawal_verified_by=actor if ('retiro_carne_dias' in values or 'retiro_leche_dias' in values) else None,
    )
    return row, treatment_data(row)


def require_event_before_death(animal, day, time):
    earlier = Q(effective_date__lt=day)
    if time is not None:
        earlier |= Q(effective_date=day, effective_time__lt=time)
    if animal.facts.filter(earlier, kind='DEATH', annulled=False).exists():
        raise StateConflict()


def _offset_minutes(instant):
    return instant.utcoffset() // timedelta(minutes=1) if instant is not None else None


def _treatment_hour(row):
    if row.effective_time is None:
        return None
    offset = row.effective_offset_minutes
    zone = fixed_timezone(timedelta(minutes=offset)) if offset is not None else fixed_timezone.utc
    local = row.effective_time.astimezone(zone)
    if local.date() != row.effective_date:
        return None
    return local.timetz().isoformat().replace('+00:00', 'Z')


def treatment_data(row):
    return {'id': str(row.pk), 'version': row.version, 'tipo': 'TREATMENT',
            'created_at': row.created_at, 'updated_at': row.updated_at,
            'animal_id': str(row.animal_id), 'actor_id': str(row.created_by.public_id) if row.created_by_id else None,
            'fecha_efectiva': row.effective_date,
            'hora_efectiva': _treatment_hour(row),
            'producto_id': str(row.product.identity), 'producto_version': row.product.revision, 'producto_nombre': row.product.name,
            'cantidad': row.amount, 'unidad': row.unit, 'via': row.route, 'motivo': row.reason,
            'retiro_carne_dias': row.withdrawal_meat_days, 'retiro_leche_dias': row.withdrawal_milk_days,
            'responsable_id': str(row.responsible.public_id), 'proxima_fecha': row.next_date}


def treatment_correction_permission(actor, ranch_id, values):
    now = timezone.now()
    clinical = set(values) - {'operation_id', 'base_version', 'motivo', 'fecha_efectiva', 'hora_efectiva', 'responsable_id'}
    if not clinical and Vinculo.objects.filter(
        user=actor, ranch_id=ranch_id, scope_type='RANCH', profile='OWNER', status='ACTIVE', valid_from__lte=now,
    ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now)).exists():
        return PermissionCode.ANIMAL_EDIT_DIRECT
    require_access(actor, ranch_id, PermissionCode.HEALTH_VALIDATE_CLINICAL, professional=True, section='HEALTH')
    return PermissionCode.HEALTH_VALIDATE_CLINICAL


def correct_treatment(actor, ranch, animal_id, treatment_id, values):
    permission = treatment_correction_permission(actor, ranch.pk, values)
    actor_stay(actor, ranch.pk, animal_id, permission, lock=True, section='HEALTH')
    row = HealthApplication.objects.select_for_update(of=('self',)).select_related(
        'product', 'responsible', 'created_by', 'stay',
    ).filter(pk=treatment_id, animal_id=animal_id, stay__ranch=ranch).exclude(stay__status='ANNULLED').first()
    if row is None:
        raise NotFound()
    if row.version != values['base_version']:
        raise VersionConflict()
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
        row.effective_offset_minutes = _offset_minutes(row.effective_time)
    if 'responsable_id' in values:
        row.responsible = require_responsible(ranch.pk, values['responsable_id'])
    if 'producto_id' in values:
        row.product = HealthProduct.objects.filter(identity=values['producto_id'], revision=values['producto_version']).first()
        if row.product is None:
            raise ValidationError({'producto_id': 'Producto/versión no disponible.'})
    if (row.effective_date > ranch_today(ranch) or row.effective_date < row.stay.entry_date
            or (row.stay.exit_date and row.effective_date > row.stay.exit_date)):
        raise ValidationError({'fecha_efectiva': 'La fecha no corresponde a la estancia.'})
    if {'fecha_efectiva', 'hora_efectiva'} & values.keys():
        require_event_before_death(row.animal, row.effective_date, row.effective_time)
    if row.next_date and row.next_date < row.effective_date:
        raise ValidationError({'proxima_fecha': 'La siguiente aplicación no puede anteceder a esta.'})
    if row.unit != row.product.unit or (row.product.details.get('via') and row.route != row.product.details['via']):
        raise ValidationError({'unidad': 'Unidad/vía incompatible con el producto.'})
    if 'retiro_carne_dias' in values or 'retiro_leche_dias' in values:
        row.withdrawal_verified_by = actor
    if json_data(treatment_data(row)) == before:
        return row, treatment_data(row), {'skip': True}
    row.version += 1
    row.updated_by = actor
    row.save()
    return row, treatment_data(row), {'action': 'CORRECT', 'before': before, 'after': json_data(treatment_data(row))}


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
    if row.kind == 'MISSING_CLOSED':
        from apps.commercial.availability import on_missing_closed
        on_missing_closed(stay, actor)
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


def _require_reportable_missing(stay, day):
    """Solo se extravía un animal vivo en inventario, sin otro extravío abierto ni salida posterior."""
    from apps.animals.projections import state_input
    if state_input(stay, day)['estado_inventario'] not in ('ACTIVE', 'TRANSFER_PENDING'):
        raise StateConflict()
    later = stay.facts.filter(annulled=False, effective_date__gt=day, kind__in=('DEATH', 'EXIT', 'MISSING'))
    if later.exists() or stay.exit_date is not None:
        raise StateConflict()


def create_fact(actor, ranch, animal_id, kind, values, *, authority=None, resolve_responsible=require_responsible):
    permission = {'DEATH': PermissionCode.MORTALITY_CAPTURE, 'MISSING': PermissionCode.MORTALITY_CAPTURE,
                  'ISOLATION': PermissionCode.ISOLATION_CAPTURE, 'REINTEGRATION': PermissionCode.ISOLATION_CAPTURE,
                  'WEANING': PermissionCode.ANIMAL_CAPTURE, 'RECOVERED': PermissionCode.ANIMAL_EDIT_DIRECT}[kind]
    stay = actor_stay(authority or actor, ranch.pk, animal_id, permission, on=values['fecha_efectiva'], lock=True)
    if values['fecha_efectiva'] > ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'La fecha no puede ser futura.'})
    if kind not in ('DEATH',) and not values.get('motivo'):
        raise ValidationError({'motivo': 'Indica el motivo.'})
    event_time = effective_time(values['fecha_efectiva'], values.get('hora_efectiva'))
    if kind == 'DEATH':
        from .deaths import require_alive
        if stay.facts.filter(kind='DEATH', annulled=False).exists():
            raise StateConflict()
        # REGLAS 7.2: deja de estar vivo desde su fecha efectiva, sin hechos posteriores incompatibles.
        require_alive(stay, values['fecha_efectiva'], time=event_time)
    elif kind == 'MISSING':
        _require_reportable_missing(stay, values['fecha_efectiva'])
    elif kind in ('ISOLATION', 'REINTEGRATION'):
        require_event_before_death(stay.animal, values['fecha_efectiva'], event_time)
    row = AnimalFact.objects.create(**metadata(actor), animal_id=animal_id, stay=stay, kind=kind,
        effective_date=values['fecha_efectiva'], responsible=resolve_responsible(ranch.pk, values['responsable_id']),
        effective_time=event_time,
        # La causa de una muerte solo sale de `causa`; vacía significa Pendiente, nunca el motivo de captura.
        reason=(values.get('causa') or '') if kind == 'DEATH' else (values.get('motivo') or values.get('causa') or ''))
    if kind == 'DEATH':
        from apps.commercial.availability import on_animal_unavailable
        from .deaths import death_data
        on_animal_unavailable(stay, 'DEATH', actor)
        return row, {**death_data(row), 'motivo': row.reason}
    result = {'id': str(row.pk), 'version': row.version, 'animal_id': str(animal_id), 'tipo': kind,
              'fecha_efectiva': row.effective_date, 'motivo': row.reason}
    if kind in ('ISOLATION', 'REINTEGRATION'):
        result.update(created_at=row.created_at, updated_at=row.updated_at,
                      hora_efectiva=values.get('hora_efectiva'),
                      actor_id=actor.public_id, responsable_id=row.responsible.public_id)
    return row, result


DESTINATION_REQUIRED = {
    'VENTA': 'La venta externa registra el destinatario externo mínimo.',
    'SACRIFICIO': 'El sacrificio registra su destino.',
}
EXIT_TYPES = {'VENTA': 'EXTERNAL_SALE', 'DONACION': 'DONATION', 'SACRIFICIO': 'SLAUGHTER'}
EXIT_NOTICE = ('Salida registrada en OviApp. No crea cuenta ni aceptación del destinatario y no expide '
               'certificado ni permiso de movilización.')


def external_exit(actor, ranch, values, request_id):
    if len(set(values['animal_ids'])) != len(values['animal_ids']):
        raise ValidationError({'animal_ids': 'No repitas animales.'})
    kind = {'EXTERNAL_SALE': 'VENTA', 'DONATION': 'DONACION', 'SLAUGHTER': 'SACRIFICIO'}.get(values['tipo'], values['tipo'])
    if not values.get('motivo'):
        raise ValidationError({'motivo': 'Indica el motivo del movimiento.'})
    if 'importe_mxn' in values:
        require_access(actor, ranch.pk, PermissionCode.FINANCE_CAPTURE, section='FINANCE')
    counterparty = values.get('destinatario_externo')
    if counterparty is not None and (not counterparty.get('nombre') or set(counterparty) - {'nombre', 'referencia', 'contacto'}):
        raise ValidationError({'destinatario_externo': 'Indica nombre y solo datos de contraparte admitidos.'})
    if counterparty is None and kind in DESTINATION_REQUIRED:
        # REGLAS 7.3: la venta registra el destinatario externo mínimo y el sacrificio su destino.
        raise ValidationError({'destinatario_externo': DESTINATION_REQUIRED[kind]})
    if values['fecha_efectiva'] > ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'La fecha no puede ser futura.'})
    from apps.commercial.availability import on_exit
    from apps.storage.services import evidence_by_animal
    purposes = ['MOVEMENT', 'SALE'] if kind == 'VENTA' else ['MOVEMENT']
    files_by_animal = evidence_by_animal(ranch.pk, values.get('evidence_ids', []), purposes, values['animal_ids'])
    needed, movements, group = set(), [], uuid4()
    versions = {str(item['animal_id']): item['version'] for item in values['versiones_origen']}
    permission = PermissionCode.MORTALITY_CAPTURE if kind == 'SACRIFICIO' else PermissionCode.MOVEMENT_CONFIRM
    from apps.animals.transfers import reserved_animals
    for identity in sorted(values['animal_ids'], key=str):
        stay = actor_stay(actor, ranch.pk, identity, permission, on=values['fecha_efectiva'], lock=True)
        if (stay.status != 'OPEN' or values['fecha_efectiva'] > ranch_today(ranch)
                or reserved_animals([identity], timezone.now())):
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
            # El destino se conserva en cada salida del lote; el importe es del lote y no se reparte.
            group_id=group, counterparty=counterparty,
            amount=values.get('importe_mxn') if not movements else None)
        row.evidence.set(files_by_animal.get(identity, []))
        needed |= acknowledge_movement(actor, stay, row, kind, values)
        stay.status, stay.exit_date = 'CLOSED', values['fecha_efectiva']
        stay.version += 1
        stay.save(update_fields=['status', 'exit_date', 'version', 'updated_at'])
        stay.animal.version += 1
        stay.animal.save(update_fields=['version', 'updated_at'])
        on_exit(stay, kind, actor, row)
        movements.append(row)
    if set((str(x['alerta_id']), x['version']) for x in values.get('alertas_reconocidas', [])) != needed:
        raise ValidationError({'alertas_reconocidas': 'Hay avisos ajenos o versiones desactualizadas.'})
    if kind == 'VENTA' and values.get('importe_mxn', 0) > 0:
        from apps.finances.services import create_sale_proposal
        create_sale_proposal(actor, ranch, movements[0], values, request_id)
    # Comprador sin cuenta: no hay rancho destino, aceptación ni firma; reconocer un aviso
    # sanitario no equivale a un permiso de movilización (REGLAS 7.3 y 7.4).
    return movements[0], {'id': str(movements[0].pk), 'version': 1, 'movimientos': [str(m.pk) for m in movements],
                           'animal_ids': values['animal_ids'], 'tipo': EXIT_TYPES[kind], 'status': 'CONFIRMED',
                           'fecha_efectiva': values['fecha_efectiva'], 'responsable_id': values['responsable_id'],
                           'origen_ranch_id': ranch.pk, 'destino_ranch_id': None, 'destinatario_externo': counterparty,
                           'evidence_ids': sorted(str(file.pk) for files in files_by_animal.values() for file in files),
                           'avisos_reconocidos': len(needed), 'autorizacion_sanitaria': False,
                           'aviso': EXIT_NOTICE}
