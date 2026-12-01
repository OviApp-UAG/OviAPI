from decimal import Decimal, ROUND_HALF_UP
from uuid import uuid4

from django.db import transaction
from django.db.models import Max, Q, Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.auditing.services import ambito_rancho, registrar_auditoria
from apps.animals.domain_models import AnimalFact
from apps.core.exceptions import IdempotencyConflict, StateConflict
from apps.ranches.models import Ranch
from apps.accounts.access_policy import PermissionCode
from apps.core.domain import require_access
from apps.ranches.services import lock_ranch
from .commands import durable_financial_command
from .models import (FinancialCostAllocation, FinancialEntry, FinancialPayment, FinancialPeriod,
                    FinancialPeriodClosure)


def period_for(ranch, day):
    periodo = day.strftime('%Y-%m')
    period, _ = FinancialPeriod.objects.get_or_create(ranch=ranch, periodo=periodo)
    period = FinancialPeriod.objects.select_for_update().get(pk=period.pk)
    if period.status not in (FinancialPeriod.OPEN, FinancialPeriod.PREPARED):
        raise StateConflict()
    return period


def _invalidate_preparation(period, actor, request_id):
    if period is None or period.status != FinancialPeriod.PREPARED:
        return
    version = period.version
    period.status = FinancialPeriod.OPEN
    period.version += 1
    period.prepared_at = None
    period.prepared_by = None
    period.preparation_reason = ''
    period.save(update_fields=('status', 'version', 'prepared_at', 'prepared_by',
                               'preparation_reason', 'updated_at'))
    registrar_auditoria(
        ambito=ambito_rancho(period.ranch), recurso=period, accion='UPDATE', actor=actor,
        antes={'status': FinancialPeriod.PREPARED}, despues={'status': FinancialPeriod.OPEN},
        version_antes=version, version_despues=period.version, request_id=request_id,
        motivo='Se requiere volver a preparar por un cambio en las partidas del periodo.',
    )


def _entry_payload(values):
    keys = ('fecha_hecho', 'tipo', 'categoria_codigo', 'descripcion', 'importe_mxn', 'estado_pago',
            'fecha_pago', 'contraparte', 'animal_id', 'lote_id', 'movement_id', 'productive_fact_id',
            'comprobante_id', 'is_proposal', 'reparto')
    normalized = {key: values.get(key, False if key == 'is_proposal' else None) for key in keys}
    def normalize(value):
        if isinstance(value, dict):
            return {key: normalize(sorted(item, key=lambda member: (str(member.get('animal_id')), str(member.get('lote_id'))))
                                   if key == 'miembros' else item)
                    for key, item in value.items()}
        if isinstance(value, (list, tuple)):
            return [normalize(item) for item in value]
        return str(value) if value is not None else None
    return normalize(normalized)


def _allocation_data(entry):
    rows = list(entry.cost_allocations.all())
    if not rows:
        return None
    first = rows[0]
    return {
        'criterio': first.criterio,
        'criterio_version': first.criterio_version,
        'miembros': [
            {**_allocation_target(row, stringify=True), 'animal_dias': row.animal_dias,
             'importe_mxn': str(row.importe_mxn)}
            for row in rows
        ],
    }


def _allocation_target(row, *, stringify=False):
    field = 'animal_id' if row.animal_id else 'lote_id'
    identity = getattr(row, field)
    return {field: str(identity) if stringify else identity}


def _allocation_request_data(entry):
    rows = list(entry.cost_allocations.all())
    if not rows:
        return None
    first = rows[0]
    members = []
    for row in rows:
        member = _allocation_target(row)
        if row.criterio == FinancialCostAllocation.DIRECT:
            member['importe_mxn'] = row.importe_mxn
        else:
            member['animal_dias'] = row.animal_dias
        members.append(member)
    return {'criterio': first.criterio, 'criterio_version': first.criterio_version, 'miembros': members}


def _entry_data(entry):
    return {
        'id': str(entry.pk), 'ranch_id': str(entry.ranch_id), 'period_id': str(entry.period_id),
        'operation_id': str(entry.operation_id) if entry.operation_id else None,
        'fecha_hecho': entry.fecha_hecho.isoformat(), 'tipo': entry.tipo,
        'categoria_codigo': entry.categoria_codigo, 'descripcion': entry.descripcion,
        'importe_mxn': str(entry.importe_mxn), 'estado_pago': entry.estado_pago,
        'fecha_pago': entry.fecha_pago.isoformat() if entry.fecha_pago else None,
        'contraparte': entry.contraparte, 'animal_id': str(entry.animal_id) if entry.animal_id else None,
        'lote_id': str(entry.lote_id) if entry.lote_id else None,
        'movement_id': str(entry.movement_id) if entry.movement_id else None,
        'productive_fact_id': str(entry.productive_fact_id) if entry.productive_fact_id else None,
        'productive_fact_annulled': entry.productive_fact_annulled,
        'comprobante_id': str(entry.comprobante_id) if entry.comprobante_id else None,
        'is_proposal': entry.is_proposal,
        'adjusts_entry_id': str(entry.adjusts_entry_id) if entry.adjusts_entry_id else None,
        'clasificacion_egreso': ('INVESTMENT' if entry.tipo == FinancialEntry.EXPENSE and
                                 entry.categoria_codigo == 'INVESTMENT_EQUIPMENT' else
                                 'OPERATING_EXPENSE' if entry.tipo == FinancialEntry.EXPENSE else None),
        'reparto': _allocation_data(entry), 'paid_amount_mxn': str(entry.paid_amount_mxn),
        'outstanding_amount_mxn': str(entry.outstanding_amount_mxn), 'version': entry.version,
        'actor_id': str(entry.actor.public_id), 'created_at': entry.created_at.isoformat(),
        'updated_at': entry.updated_at.isoformat(),
    }


def _payment_data(payment):
    return {
        'id': str(payment.pk), 'entry_id': str(payment.entry_id), 'period_id': str(payment.period_id),
        'operation_id': str(payment.operation_id) if payment.operation_id else None,
        'fecha_pago': payment.fecha_pago.isoformat(), 'importe_mxn': str(payment.importe_mxn),
        'responsable_id': str(payment.responsable.public_id),
        'comprobante_id': str(payment.comprobante_id) if payment.comprobante_id else None,
        'version': 1, 'created_at': payment.created_at.isoformat(),
        'updated_at': payment.created_at.isoformat(),
    }


@durable_financial_command("FINANCIAL_ENTRY_CREATE")
@transaction.atomic
def create_entry(ranch_id, actor, values, request_id, _record_audit=True, *, authority=None):
    ranch = lock_ranch(ranch_id)
    require_access(authority or actor, ranch_id, PermissionCode.FINANCE_CAPTURE, section='FINANCE')
    if values['categoria_codigo'] == 'FINANCIAL_ADJUSTMENT':
        raise ValidationError({'categoria_codigo': 'Usa el comando de ajuste vinculado al asiento original.'})
    op_id = values.get('operation_id')
    if op_id:
        old = FinancialEntry.objects.filter(ranch=ranch, operation_id=op_id).first()
        if old:
            if old.actor_id != actor.pk:
                raise IdempotencyConflict()
            payload = {key: val for key, val in values.items() if key != 'operation_id'}
            old_payload = {
                'fecha_hecho': old.fecha_hecho, 'tipo': old.tipo, 'categoria_codigo': old.categoria_codigo,
                'descripcion': old.descripcion, 'importe_mxn': old.importe_mxn, 'estado_pago': old.estado_pago,
                'fecha_pago': old.fecha_pago, 'contraparte': old.contraparte, 'animal_id': old.animal_id,
                'lote_id': old.lote_id, 'movement_id': old.movement_id, 'comprobante_id': old.comprobante_id,
                'productive_fact_id': old.productive_fact_id,
                'is_proposal': old.is_proposal,
                'reparto': _allocation_request_data(old),
            }
            if _entry_payload(payload) != _entry_payload(old_payload):
                raise IdempotencyConflict()
            return _entry_data(old), False
    from apps.core.domain import ranch_today
    if values["fecha_hecho"] > ranch_today(ranch) or (
        values.get("fecha_pago") and values["fecha_pago"] > ranch_today(ranch)
    ):
        raise ValidationError({"fecha_hecho": "Los hechos y pagos no admiten fechas futuras."})
    _validate_references(ranch, values)
    if values.get('movement_id') and values['categoria_codigo'] == 'ANIMAL_SALE':
        _validate_sale_entry(ranch, values)
    origin_period = period_for(ranch, values['fecha_hecho'])
    payment_period = None
    if values['estado_pago'] == FinancialEntry.PAID:
        payment_period = period_for(ranch, values['fecha_pago'])
    allocation = values.get('reparto')
    entry_values = {key: value for key, value in values.items() if key not in ('operation_id', 'reparto')}
    entry = FinancialEntry.objects.create(
        ranch=ranch, period=origin_period, actor=actor, created_by=actor, updated_by=actor,
        operation_id=op_id, **entry_values,
    )
    if allocation:
        _validate_animal_days(ranch, values)
        members = allocation['miembros']
        if allocation['criterio'] == 'DIRECT':
            assigned = [member['importe_mxn'] for member in members]
        else:
            days_total = sum(member['animal_dias'] for member in members)
            assigned = [(entry.importe_mxn * Decimal(member['animal_dias']) / days_total).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP) for member in members]
            residual_cents = int((entry.importe_mxn - sum(assigned)) * 100)
            order = sorted(
                (index for index, member in enumerate(members) if member['animal_dias'] > 0),
                key=lambda index: str(members[index]['animal_id']),
            )
            if residual_cents < 0:
                order = [index for index in order if assigned[index] >= Decimal('0.01')]
            direction = 1 if residual_cents > 0 else -1
            for offset in range(abs(residual_cents)):
                assigned[order[offset % len(order)]] += Decimal(direction) / 100
        FinancialCostAllocation.objects.bulk_create([
            FinancialCostAllocation(entry=entry, criterio=allocation['criterio'],
                                    criterio_version=allocation['criterio_version'],
                                    animal_id=member.get('animal_id'), lote_id=member.get('lote_id'),
                                    animal_dias=member.get('animal_dias'),
                                    importe_mxn=amount)
            for member, amount in zip(members, assigned)
        ])
    if payment_period:
        FinancialPayment.objects.create(
            entry=entry, period=payment_period, fecha_pago=values['fecha_pago'],
            importe_mxn=values['importe_mxn'], responsable=actor, comprobante_id=values.get('comprobante_id'),
            operation_id=op_id,
        )
        if payment_period.pk != origin_period.pk:
            _invalidate_preparation(payment_period, actor, request_id)
    _invalidate_preparation(origin_period, actor, request_id)
    if _record_audit:
        registrar_auditoria(
            ambito=ambito_rancho(ranch), recurso=entry, accion='CREATE', actor=actor,
            despues={'fecha_hecho': entry.fecha_hecho, 'tipo': entry.tipo, 'categoria_codigo': entry.categoria_codigo,
                     'importe_mxn': entry.importe_mxn, 'estado_pago': entry.estado_pago,
                     'period_id': entry.period_id, 'is_proposal': entry.is_proposal,
                     'movement_id': entry.movement_id, 'productive_fact_id': entry.productive_fact_id},
            version_despues=entry.version, request_id=request_id,
        )
    return _entry_data(entry), True


def create_sale_proposal(actor, ranch, movement, values, request_id):
    """La propuesta y el movimiento se confirman en la misma transacción."""
    single = len(values['animal_ids']) == 1
    proposal = {
        'operation_id': values['operation_id'], 'fecha_hecho': movement.effective_date,
        'tipo': FinancialEntry.INCOME, 'categoria_codigo': 'ANIMAL_SALE',
        'descripcion': 'Ingreso propuesto por venta externa', 'importe_mxn': values['importe_mxn'],
        'estado_pago': FinancialEntry.PENDING, 'contraparte': movement.counterparty,
        'movement_id': movement.pk, 'is_proposal': True,
    }
    if single:
        proposal.update(animal_id=movement.animal_id, productive_fact_id=movement.pk)
    else:
        proposal['lote_id'] = movement.group_id
    create_entry.__wrapped__(ranch.pk, actor, proposal, request_id)


@durable_financial_command("FINANCIAL_PAYMENT_CREATE")
@transaction.atomic
def create_payment(ranch_id, entry_id, actor, values, request_id):
    lock_ranch(ranch_id)
    require_access(actor, ranch_id, PermissionCode.FINANCE_CAPTURE, section='FINANCE')
    entry = FinancialEntry.objects.select_for_update().filter(pk=entry_id, ranch_id=ranch_id).first()
    if entry is None:
        from rest_framework.exceptions import NotFound
        raise NotFound()
    op_id = values.get('operation_id')
    if op_id:
        old = FinancialPayment.objects.filter(entry=entry, operation_id=op_id).first()
        if old:
            same = (old.fecha_pago == values['fecha_pago'] and old.importe_mxn == values['importe_mxn']
                    and old.comprobante_id == values.get('comprobante_id'))
            if not same:
                raise IdempotencyConflict()
            return {'payment': _payment_data(old), 'entry': _entry_data(entry)}, False
    _validate_references(entry.ranch, {'comprobante_id': values.get('comprobante_id')})
    from apps.core.domain import ranch_today
    if values["fecha_pago"] > ranch_today(entry.ranch):
        raise ValidationError({"fecha_pago": "Los pagos no admiten fechas futuras."})
    payment_period = period_for(entry.ranch, values['fecha_pago'])
    outstanding = entry.outstanding_amount_mxn
    if values['importe_mxn'] > outstanding:
        raise ValidationError({'importe_mxn': 'El pago excede el saldo pendiente.'})
    before = {'estado_pago': entry.estado_pago, 'paid_amount_mxn': str(entry.paid_amount_mxn),
              'outstanding_amount_mxn': str(outstanding)}
    payment = FinancialPayment.objects.create(
        entry=entry, period=payment_period, operation_id=op_id, fecha_pago=values['fecha_pago'],
        importe_mxn=values['importe_mxn'], responsable=actor, comprobante_id=values.get('comprobante_id'),
    )
    paid = entry.paid_amount_mxn
    if entry.outstanding_amount_mxn == Decimal('0.00'):
        entry.estado_pago = FinancialEntry.PAID
        entry.fecha_pago = entry.payments.aggregate(last_payment=Max('fecha_pago'))['last_payment']
    entry.version += 1
    entry.updated_by = actor
    entry.save(update_fields=('estado_pago', 'fecha_pago', 'version', 'updated_by', 'updated_at'))
    _invalidate_preparation(payment_period, actor, request_id)
    if entry.period_id != payment_period.pk and values['fecha_pago'] <= period_end(entry.period.periodo):
        origin_period = FinancialPeriod.objects.select_for_update().filter(pk=entry.period_id).first()
        _invalidate_preparation(origin_period, actor, request_id)
    registrar_auditoria(
        ambito=ambito_rancho(entry.ranch), recurso=entry, accion='PAYMENT', actor=actor,
        antes=before, despues={'estado_pago': entry.estado_pago, 'paid_amount_mxn': str(paid),
                               'outstanding_amount_mxn': str(entry.outstanding_amount_mxn),
                               'payment_id': payment.pk},
        version_antes=entry.version - 1, version_despues=entry.version, request_id=request_id,
    )
    return {'payment': _payment_data(payment), 'entry': _entry_data(entry)}, True


def period_data(period, *, frozen=True):
    if frozen and period.status == FinancialPeriod.CLOSED:
        closure = period.closures.order_by("-version").first()
        if closure is not None:
            return {**closure.summary, "closure_id": str(closure.pk)}
    from .serializers import FINANCIAL_CATEGORIES
    payments = FinancialPayment.objects.filter(period=period)
    confirmed_income = payments.filter(entry__tipo=FinancialEntry.INCOME).aggregate(total=Sum('importe_mxn'))['total'] or Decimal('0.00')
    confirmed_expense = payments.filter(entry__tipo=FinancialEntry.EXPENSE).aggregate(total=Sum('importe_mxn'))['total'] or Decimal('0.00')
    cutoff = period_end(period.periodo)
    entry_rows = period.entries.annotate(
        paid_at_cutoff=Sum('payments__importe_mxn', filter=Q(payments__fecha_pago__lte=cutoff)),
    ).order_by('fecha_hecho', 'id')
    entries = []
    pending_commitments = []
    pending_totals = {FinancialEntry.INCOME: Decimal('0.00'), FinancialEntry.EXPENSE: Decimal('0.00')}
    for entry in entry_rows:
        paid = entry.paid_at_cutoff or Decimal('0.00')
        outstanding = entry.importe_mxn - paid
        item = {'entry_id': str(entry.pk), 'tipo': entry.tipo, 'descripcion': entry.descripcion,
                'importe_mxn': str(entry.importe_mxn), 'paid_amount_mxn': str(paid),
                'outstanding_amount_mxn': str(outstanding)}
        if outstanding > 0:
            pending_totals[entry.tipo] += outstanding
            pending_commitments.append(item)
        entries.append({**item, 'fecha_hecho': entry.fecha_hecho.isoformat(),
                        'categoria_codigo': entry.categoria_codigo,
                        'estado_pago': FinancialEntry.PENDING if outstanding else FinancialEntry.PAID})
    return {'id': str(period.pk), 'periodo': period.periodo, 'status': period.status,
            'confirmed_income_mxn': str(confirmed_income), 'confirmed_expense_mxn': str(confirmed_expense),
            'pending_receivable_mxn': str(pending_totals[FinancialEntry.INCOME]),
            'pending_payable_mxn': str(pending_totals[FinancialEntry.EXPENSE]),
            'entries': entries, 'pending_commitments': pending_commitments,
            'missing_items': [
                {'entry_id': str(entry.pk), 'code': 'UNCLASSIFIED_CATEGORY'}
                for entry in period.entries.exclude(categoria_codigo__in=set().union(*FINANCIAL_CATEGORIES.values())).order_by('id')
            ],
            'prepared_at': period.prepared_at.isoformat() if period.prepared_at else None,
            'prepared_by_id': str(period.prepared_by.public_id) if period.prepared_by_id else None,
            'closed_at': period.closed_at.isoformat() if period.closed_at else None,
            'closed_by_id': str(period.closed_by.public_id) if period.closed_by_id else None,
            'closure_history': [
                {'closure_id': str(closure.pk), 'version': closure.version,
                 'closed_at': closure.closed_at.isoformat(), 'closed_by_id': str(closure.closed_by.public_id),
                 'reason': closure.reason}
                for closure in period.closures.select_related('closed_by').all()
            ],
            'version': period.version}


@durable_financial_command("FINANCIAL_PERIOD_CREATE", "period")
@transaction.atomic
def create_period(ranch_id, actor, values, request_id):
    month = values["periodo"]
    ranch = Ranch.objects.select_for_update().get(pk=ranch_id)
    if FinancialPeriod.objects.filter(ranch=ranch, periodo=month).exists():
        raise StateConflict()
    period = FinancialPeriod.objects.create(ranch=ranch, periodo=month, status=FinancialPeriod.OPEN, version=1)
    registrar_auditoria(
        ambito=ambito_rancho(ranch), recurso=period, accion='CREATE', actor=actor,
        despues={'periodo': month, 'status': period.status, 'version': period.version},
        version_despues=period.version, request_id=request_id,
    )
    return period_data(period)


@durable_financial_command("FINANCIAL_PERIOD_PREPARE", "period", versioned=True, view_required=True)
@transaction.atomic
def prepare_period(ranch_id, period_id, actor, values, request_id, request=None):
    reason = values["motivo"]
    period = FinancialPeriod.objects.select_for_update().select_related('ranch').filter(
        pk=period_id, ranch_id=ranch_id,
    ).first()
    if period is None:
        from rest_framework.exceptions import NotFound
        raise NotFound()
    if period.status == FinancialPeriod.CLOSED:
        raise StateConflict()
    before = {'status': period.status, 'version': period.version}
    period.status = FinancialPeriod.PREPARED
    period.version += 1
    period.prepared_at = timezone.now()
    period.prepared_by = actor
    period.preparation_reason = reason
    period.save(update_fields=('status', 'version', 'prepared_at', 'prepared_by', 'preparation_reason', 'updated_at'))
    summary = period_data(period)
    registrar_auditoria(
        ambito=ambito_rancho(period.ranch), recurso=period, accion='UPDATE', actor=actor,
        antes=before, despues={'status': period.status, 'version': period.version,
                              'pending_commitment_count': len(summary['pending_commitments']),
                              'missing_item_count': len(summary['missing_items']),
                              'pending_receivable_mxn': summary['pending_receivable_mxn'],
                              'pending_payable_mxn': summary['pending_payable_mxn']},
        version_antes=before['version'], version_despues=period.version,
        motivo=reason, exigir_motivo=True, request_id=request_id,
    )
    return summary


@durable_financial_command("FINANCIAL_PERIOD_CLOSE", "period", versioned=True, permission=PermissionCode.FINANCE_CLOSE, sensitive=True)
@transaction.atomic
def close_period(ranch_id, period_id, actor, values, request_id, request=None):
    reason = values["motivo"]
    period = FinancialPeriod.objects.select_for_update().select_related('ranch').filter(
        pk=period_id, ranch_id=ranch_id,
    ).first()
    if period is None:
        from rest_framework.exceptions import NotFound
        raise NotFound()
    if period.status != FinancialPeriod.PREPARED:
        raise StateConflict()
    before = {'status': period.status, 'version': period.version}
    period.status = FinancialPeriod.CLOSED
    period.version += 1
    period.closed_at = timezone.now()
    period.closed_by = actor
    period.closure_reason = reason
    period.save(update_fields=('status', 'version', 'closed_at', 'closed_by', 'closure_reason', 'updated_at'))
    summary = period_data(period, frozen=False)
    closure_id = uuid4()
    summary['closure_id'] = str(closure_id)
    summary['closure_history'].append({
        'closure_id': str(closure_id), 'version': period.version, 'closed_at': period.closed_at.isoformat(),
        'closed_by_id': str(actor.public_id), 'reason': reason,
    })
    FinancialPeriodClosure.objects.create(
        id=closure_id, period=period, version=period.version, summary=summary, reason=reason,
        closed_at=period.closed_at, closed_by=actor,
    )
    registrar_auditoria(
        ambito=ambito_rancho(period.ranch), recurso=period, accion='CLOSE', actor=actor,
        antes=before, despues={'status': period.status, 'version': period.version,
                              'closure_id': closure_id,
                              'pending_commitment_count': len(summary['pending_commitments']),
                              'missing_item_count': len(summary['missing_items']),
                              'pending_receivable_mxn': summary['pending_receivable_mxn'],
                              'pending_payable_mxn': summary['pending_payable_mxn']},
        version_antes=before['version'], version_despues=period.version,
        motivo=reason, request_id=request_id,
    )
    return summary


@durable_financial_command("FINANCIAL_PERIOD_REOPEN", "period", versioned=True, permission=PermissionCode.FINANCE_CLOSE, sensitive=True)
@transaction.atomic
def reopen_period(ranch_id, period_id, actor, values, request_id, request=None):
    reason = values["motivo"]
    period = FinancialPeriod.objects.select_for_update().select_related('ranch').filter(
        pk=period_id, ranch_id=ranch_id,
    ).first()
    if period is None:
        from rest_framework.exceptions import NotFound
        raise NotFound()
    if period.status != FinancialPeriod.CLOSED:
        raise StateConflict()
    before = {'status': period.status, 'version': period.version}
    period.status = FinancialPeriod.OPEN
    period.version += 1
    period.reopened_at = timezone.now()
    period.reopened_by = actor
    period.reopening_reason = reason
    period.save(update_fields=('status', 'version', 'reopened_at', 'reopened_by', 'reopening_reason', 'updated_at'))
    result = period_data(period)
    registrar_auditoria(
        ambito=ambito_rancho(period.ranch), recurso=period, accion='REOPEN', actor=actor,
        antes=before, despues={'status': period.status, 'version': period.version,
                              'closure_ids': list(period.closures.values_list('id', flat=True))},
        version_antes=before['version'], version_despues=period.version,
        motivo=reason, request_id=request_id,
    )
    return result


@durable_financial_command("FINANCIAL_ADJUSTMENT_CREATE", versioned=True, correction=True)
@transaction.atomic
def create_adjustment(ranch_id, entry_id, actor, values, request_id):
    original = FinancialEntry.objects.select_for_update().select_related('ranch', 'period').filter(
        pk=entry_id, ranch_id=ranch_id,
    ).first()
    if original is None:
        from rest_framework.exceptions import NotFound
        raise NotFound()
    if original.adjusts_entry_id:
        raise ValidationError({'entry_id': 'Un asiento compensatorio no puede compensarse como original.'})
    from apps.core.domain import ranch_today
    effective_day = ranch_today(original.ranch)
    amount = values.get('importe_mxn', original.importe_mxn).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if amount <= Decimal('0.00'):
        raise ValidationError({'importe_mxn': 'El importe compensatorio debe ser mayor que cero.'})
    productive_fact_id = values.get('productive_fact_id')
    if productive_fact_id is not None:
        fact = _productive_fact(original.ranch, productive_fact_id)
        if not fact.annulled or not _entry_matches_fact(original, fact):
            raise ValidationError({'productive_fact_id': 'El hecho debe estar anulado y vinculado al asiento original.'})
    target_period = period_for(original.ranch, effective_day)
    entry = FinancialEntry.objects.create(
        ranch=original.ranch, period=target_period,
        tipo=FinancialEntry.EXPENSE if original.tipo == FinancialEntry.INCOME else FinancialEntry.INCOME,
        categoria_codigo='FINANCIAL_ADJUSTMENT', descripcion=f"Ajuste: {original.descripcion}"[:1000],
        fecha_hecho=effective_day, importe_mxn=amount, estado_pago=FinancialEntry.PENDING, contraparte=original.contraparte,
        animal_id=original.animal_id, lote_id=original.lote_id,
        movement_id=original.movement_id, productive_fact_id=productive_fact_id,
        productive_fact_annulled=productive_fact_id is not None, adjusts_entry=original,
        actor=actor, created_by=actor, updated_by=actor,
    )
    _invalidate_preparation(target_period, actor, request_id)
    registrar_auditoria(
        ambito=ambito_rancho(original.ranch), recurso=entry, accion='CREATE', actor=actor,
        despues={'adjusts_entry_id': original.pk, 'period_id': target_period.pk,
                 'importe_mxn': amount, 'productive_fact_annulled': entry.productive_fact_annulled,
                 'productive_fact_id': productive_fact_id,
                 'original_payment_ids': list(original.payments.values_list('id', flat=True))},
        version_despues=entry.version, motivo=values['motivo'], exigir_motivo=True, request_id=request_id,
    )
    return _entry_data(entry)


def period_end(month):
    from calendar import monthrange
    from datetime import date
    year, number = map(int, month.split("-"))
    return date(year, number, monthrange(year, number)[1])


def outstanding_at(entry, cutoff):
    paid = entry.payments.filter(fecha_pago__lte=cutoff).aggregate(total=Sum("importe_mxn"))["total"]
    return entry.importe_mxn - (paid or Decimal("0.00"))


def apply_entry(actor, ranch, values, request_id=None, *, authority=None):
    """Aplica una unidad ya protegida por la operación durable de sincronización."""
    entry_values = dict(values)
    body, _ = create_entry.__wrapped__(ranch.pk, actor, entry_values, request_id, _record_audit=False, authority=authority)
    return FinancialEntry.objects.get(pk=body["id"], ranch=ranch), body


def _validate_references(ranch, values):
    from apps.animals.models import EstanciaAnimal
    from apps.animals.movement_models import TransferProposal
    from apps.storage.models import EvidenceFile
    from rest_framework.exceptions import NotFound
    animal_id = values.get("animal_id")
    if animal_id and not EstanciaAnimal.objects.filter(
        ranch=ranch, animal_id=animal_id,
    ).exclude(status="ANNULLED").exists():
        raise NotFound()
    movement_id = values.get("movement_id")
    if movement_id and not TransferProposal.objects.filter(
        Q(origin=ranch) | Q(destination=ranch), pk=movement_id,
    ).exists() and not AnimalFact.objects.filter(
        Q(pk=movement_id) | Q(group_id=movement_id), stay__ranch=ranch, kind='EXIT',
    ).exists():
        raise NotFound()
    lot_id = values.get("lote_id")
    if lot_id and not _has_lots(ranch, {lot_id}):
        raise NotFound()
    fact_id = values.get('productive_fact_id')
    if fact_id is not None:
        fact = _productive_fact(ranch, fact_id)
        if ((animal_id and animal_id != fact.animal_id)
                or (lot_id and lot_id != fact.group_id)
                or (movement_id and not _movement_matches_fact(ranch, movement_id, fact))):
            raise ValidationError({'productive_fact_id': 'El hecho no corresponde a las referencias del asiento.'})
    evidence_id = values.get("comprobante_id")
    if evidence_id and not EvidenceFile.objects.filter(pk=evidence_id, ranch=ranch,
            status__in=['AVAILABLE', 'CONFIRMED'], import_birth_evidence__isnull=True).exists():
        raise NotFound()
    allocation = values.get("reparto")
    if allocation:
        animal_ids = {member["animal_id"] for member in allocation["miembros"] if "animal_id" in member}
        lot_ids = {member["lote_id"] for member in allocation["miembros"] if "lote_id" in member}
        found = set(EstanciaAnimal.objects.filter(
            ranch=ranch, animal_id__in=animal_ids,
        ).exclude(status="ANNULLED").values_list("animal_id", flat=True))
        if found != animal_ids or (lot_ids and not _has_lots(ranch, lot_ids)):
            raise NotFound()


def _has_lots(ranch, identities):
    from apps.health.batch_models import TreatmentBatch
    found = set(AnimalFact.objects.filter(group_id__in=identities, stay__ranch=ranch, annulled=False)
                .values_list('group_id', flat=True))
    missing = identities - found
    if missing:
        found.update(TreatmentBatch.objects.filter(pk__in=missing, ranch=ranch, members__application__annulled=False)
                     .values_list('pk', flat=True))
    return found == identities


def _productive_fact(ranch, identity):
    from rest_framework.exceptions import NotFound
    fact = AnimalFact.objects.select_for_update(of=('self',)).filter(pk=identity, stay__ranch=ranch).first()
    if fact is None:
        raise NotFound()
    return fact


def _movement_matches_fact(ranch, movement_id, fact):
    if fact.kind != 'EXIT':
        return False
    if movement_id in (fact.pk, fact.group_id):
        return True
    return fact.group_id is not None and AnimalFact.objects.filter(
        pk=movement_id, group_id=fact.group_id, stay__ranch=ranch, kind='EXIT',
    ).exists()


def _entry_matches_fact(entry, fact):
    if entry.productive_fact_id:
        return entry.productive_fact_id == fact.pk
    if entry.movement_id:
        return _movement_matches_fact(entry.ranch, entry.movement_id, fact)
    return (entry.lote_id is not None and entry.lote_id == fact.group_id
            and entry.animal_id in (None, fact.animal_id))


def _validate_sale_entry(ranch, values):
    identity = values['movement_id']
    sales = AnimalFact.objects.filter(stay__ranch=ranch, kind='EXIT', exit_reason='VENTA')
    sale = sales.filter(Q(pk=identity) | Q(group_id=identity), annulled=False).order_by('created_at', 'pk').first()
    if sale is None or sale.effective_date != values['fecha_hecho']:
        raise ValidationError({'movement_id': 'El asiento requiere una venta confirmada en su fecha del hecho.'})
    if values.get('lote_id') and values['lote_id'] != sale.group_id:
        raise ValidationError({'lote_id': 'El lote no corresponde a la venta.'})
    members = sales.filter(group_id=sale.group_id) if sale.group_id is not None else sales.filter(pk=sale.pk)
    if values.get('animal_id') and not members.filter(animal_id=values['animal_id'], annulled=False).exists():
        raise ValidationError({'animal_id': 'El animal no corresponde a la venta.'})
    movement_ids = [sale.pk]
    if sale.group_id is not None:
        movement_ids = list(members.values_list('pk', flat=True))
        movement_ids.append(sale.group_id)
    if FinancialEntry.objects.filter(ranch=ranch, movement_id__in=movement_ids, categoria_codigo='ANIMAL_SALE').exists():
        raise ValidationError({'movement_id': 'Ya existe un asiento financiero para esta venta.'})


def _validate_animal_days(ranch, values):
    from calendar import monthrange
    from datetime import timedelta
    from apps.animals.models import EstanciaAnimal
    from apps.animals.domain_models import AnimalFact
    from apps.core.domain import ranch_today
    members = values['reparto']['miembros']
    if values['reparto']['criterio'] != 'ANIMAL_DAY':
        return
    day = values['fecha_hecho']
    start = day.replace(day=1)
    end = min(day.replace(day=monthrange(day.year, day.month)[1]), ranch_today(ranch))
    for member in members:
        eligible = set()
        stays = EstanciaAnimal.objects.filter(ranch=ranch, animal_id=member['animal_id'], entry_date__lte=end).exclude(status='ANNULLED')
        death = AnimalFact.objects.filter(stay__ranch=ranch, animal_id=member['animal_id'], kind='DEATH', annulled=False).order_by('effective_date').first()
        for stay in stays:
            first, last = max(start, stay.entry_date), min(end, stay.exit_date - timedelta(days=1) if stay.exit_date else end)
            if death:
                last = min(last, death.effective_date - timedelta(days=1))
            eligible.update(first + timedelta(days=index) for index in range(max(0, (last-first).days+1)))
        if member['animal_dias'] != len(eligible):
            raise ValidationError({'reparto': 'Los animal-días deben coincidir con la estancia elegible observada del periodo.'})
