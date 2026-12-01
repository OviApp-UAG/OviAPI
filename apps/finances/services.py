from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.auditing.services import ambito_rancho, registrar_auditoria
from apps.core.exceptions import IdempotencyConflict, StateConflict
from apps.ranches.models import Ranch
from .models import FinancialCostAllocation, FinancialEntry, FinancialPayment, FinancialPeriod


def period_for(ranch, day):
    periodo = day.strftime('%Y-%m')
    period, _ = FinancialPeriod.objects.get_or_create(ranch=ranch, periodo=periodo)
    period = FinancialPeriod.objects.select_for_update().get(pk=period.pk)
    if period.status != FinancialPeriod.OPEN:
        raise StateConflict()
    return period


def _entry_payload(values):
    keys = ('fecha_hecho', 'tipo', 'categoria_codigo', 'descripcion', 'importe_mxn', 'estado_pago',
            'fecha_pago', 'contraparte', 'animal_id', 'lote_id', 'movement_id', 'comprobante_id', 'is_proposal', 'reparto')
    normalized = {key: values.get(key, False if key == 'is_proposal' else None) for key in keys}
    def normalize(value):
        if isinstance(value, dict):
            return {key: normalize(sorted(item, key=lambda member: str(member['animal_id']))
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
            {'animal_id': str(row.animal_id), 'animal_dias': row.animal_dias,
             'importe_mxn': str(row.importe_mxn)}
            for row in rows
        ],
    }


def _allocation_request_data(entry):
    rows = list(entry.cost_allocations.all())
    if not rows:
        return None
    first = rows[0]
    members = []
    for row in rows:
        member = {'animal_id': row.animal_id}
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
        'comprobante_id': str(entry.comprobante_id) if entry.comprobante_id else None,
        'is_proposal': entry.is_proposal,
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
        'created_at': payment.created_at.isoformat(),
    }


@transaction.atomic
def create_entry(ranch_id, actor, values, request_id):
    ranch = Ranch.objects.select_for_update().get(pk=ranch_id)
    op_id = values.get('operation_id')
    if op_id:
        old = FinancialEntry.objects.filter(ranch=ranch, operation_id=op_id).first()
        if old:
            payload = {key: val for key, val in values.items() if key != 'operation_id'}
            old_payload = {
                'fecha_hecho': old.fecha_hecho, 'tipo': old.tipo, 'categoria_codigo': old.categoria_codigo,
                'descripcion': old.descripcion, 'importe_mxn': old.importe_mxn, 'estado_pago': old.estado_pago,
                'fecha_pago': old.fecha_pago, 'contraparte': old.contraparte, 'animal_id': old.animal_id,
                'lote_id': old.lote_id, 'movement_id': old.movement_id, 'comprobante_id': old.comprobante_id,
                'is_proposal': old.is_proposal,
                'reparto': _allocation_request_data(old),
            }
            if _entry_payload(payload) != _entry_payload(old_payload):
                raise IdempotencyConflict()
            return _entry_data(old), False
    if values.get('is_proposal') and values.get('movement_id') and FinancialEntry.objects.filter(
        ranch=ranch, movement_id=values['movement_id'], is_proposal=True,
    ).exists():
        raise ValidationError({'movement_id': 'Ya existe una propuesta financiera activa para este movimiento.'})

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
        members = allocation['miembros']
        if allocation['criterio'] == 'DIRECT':
            assigned = [member['importe_mxn'] for member in members]
        else:
            days_total = sum(member['animal_dias'] for member in members)
            assigned = [(entry.importe_mxn * Decimal(member['animal_dias']) / days_total).quantize(
                Decimal('0.01'), rounding=ROUND_HALF_UP) for member in members]
            residual_cents = int((entry.importe_mxn - sum(assigned)) * 100)
            order = sorted(range(len(members)), key=lambda index: str(members[index]['animal_id']))
            if residual_cents < 0:
                order = [index for index in order if assigned[index] >= Decimal('0.01')]
            direction = 1 if residual_cents > 0 else -1
            for offset in range(abs(residual_cents)):
                assigned[order[offset % len(order)]] += Decimal(direction) / 100
        FinancialCostAllocation.objects.bulk_create([
            FinancialCostAllocation(entry=entry, criterio=allocation['criterio'],
                                    criterio_version=allocation['criterio_version'],
                                    animal_id=member['animal_id'], animal_dias=member.get('animal_dias'),
                                    importe_mxn=amount)
            for member, amount in zip(members, assigned)
        ])
    if payment_period:
        FinancialPayment.objects.create(
            entry=entry, period=payment_period, fecha_pago=values['fecha_pago'],
            importe_mxn=values['importe_mxn'], responsable=actor, comprobante_id=values.get('comprobante_id'),
            operation_id=op_id,
        )
    registrar_auditoria(
        ambito=ambito_rancho(ranch), recurso=entry, accion='CREATE', actor=actor,
        despues={'fecha_hecho': entry.fecha_hecho, 'tipo': entry.tipo, 'categoria_codigo': entry.categoria_codigo,
                 'importe_mxn': entry.importe_mxn, 'estado_pago': entry.estado_pago,
                 'period_id': entry.period_id, 'is_proposal': entry.is_proposal},
        version_despues=entry.version, request_id=request_id,
    )
    return _entry_data(entry), True


@transaction.atomic
def create_payment(ranch_id, entry_id, actor, values, request_id):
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
        entry.fecha_pago = values['fecha_pago']
    entry.version += 1
    entry.updated_by = actor
    entry.save(update_fields=('estado_pago', 'fecha_pago', 'version', 'updated_by', 'updated_at'))
    registrar_auditoria(
        ambito=ambito_rancho(entry.ranch), recurso=entry, accion='PAYMENT', actor=actor,
        antes=before, despues={'estado_pago': entry.estado_pago, 'paid_amount_mxn': str(paid),
                               'outstanding_amount_mxn': str(entry.outstanding_amount_mxn),
                               'payment_id': payment.pk},
        version_antes=entry.version - 1, version_despues=entry.version, request_id=request_id,
    )
    return {'payment': _payment_data(payment), 'entry': _entry_data(entry)}, True


def period_data(period):
    payments = FinancialPayment.objects.filter(period=period)
    confirmed_income = payments.filter(entry__tipo=FinancialEntry.INCOME).aggregate(total=Sum('importe_mxn'))['total'] or Decimal('0.00')
    confirmed_expense = payments.filter(entry__tipo=FinancialEntry.EXPENSE).aggregate(total=Sum('importe_mxn'))['total'] or Decimal('0.00')
    pending = FinancialEntry.objects.filter(period=period, estado_pago=FinancialEntry.PENDING)
    pending_income = sum((entry.outstanding_amount_mxn for entry in pending.filter(tipo=FinancialEntry.INCOME)), Decimal('0.00'))
    pending_expense = sum((entry.outstanding_amount_mxn for entry in pending.filter(tipo=FinancialEntry.EXPENSE)), Decimal('0.00'))
    return {'id': str(period.pk), 'periodo': period.periodo, 'status': period.status,
            'confirmed_income_mxn': str(confirmed_income), 'confirmed_expense_mxn': str(confirmed_expense),
            'pending_receivable_mxn': str(pending_income), 'pending_payable_mxn': str(pending_expense),
            'version': period.version}
