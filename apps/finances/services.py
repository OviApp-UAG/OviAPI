from decimal import Decimal, ROUND_HALF_UP

from django.db import transaction
from django.db.models import Q, Sum
from django.utils import timezone
from rest_framework.exceptions import ValidationError

from apps.auditing.services import ambito_rancho, registrar_auditoria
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
def create_entry(ranch_id, actor, values, request_id, _record_audit=True):
    ranch = lock_ranch(ranch_id)
    require_access(actor, ranch_id, PermissionCode.FINANCE_CAPTURE)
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

    from apps.core.domain import ranch_today
    if values["fecha_hecho"] > ranch_today(ranch) or (
        values.get("fecha_pago") and values["fecha_pago"] > ranch_today(ranch)
    ):
        raise ValidationError({"fecha_hecho": "Los hechos y pagos no admiten fechas futuras."})
    _validate_references(ranch, values)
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
    if _record_audit:
        registrar_auditoria(
            ambito=ambito_rancho(ranch), recurso=entry, accion='CREATE', actor=actor,
            despues={'fecha_hecho': entry.fecha_hecho, 'tipo': entry.tipo, 'categoria_codigo': entry.categoria_codigo,
                     'importe_mxn': entry.importe_mxn, 'estado_pago': entry.estado_pago,
                     'period_id': entry.period_id, 'is_proposal': entry.is_proposal},
            version_despues=entry.version, request_id=request_id,
        )
    return _entry_data(entry), True


@durable_financial_command("FINANCIAL_PAYMENT_CREATE")
@transaction.atomic
def create_payment(ranch_id, entry_id, actor, values, request_id):
    lock_ranch(ranch_id)
    require_access(actor, ranch_id, PermissionCode.FINANCE_CAPTURE)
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


def period_data(period, *, frozen=True):
    if frozen and period.status == FinancialPeriod.CLOSED:
        closure = period.closures.order_by("-version").first()
        if closure is not None:
            return {**closure.summary, "closure_id": str(closure.pk)}
    from .serializers import FINANCIAL_CATEGORIES
    payments = FinancialPayment.objects.filter(period=period)
    confirmed_income = payments.filter(entry__tipo=FinancialEntry.INCOME).aggregate(total=Sum('importe_mxn'))['total'] or Decimal('0.00')
    confirmed_expense = payments.filter(entry__tipo=FinancialEntry.EXPENSE).aggregate(total=Sum('importe_mxn'))['total'] or Decimal('0.00')
    pending = FinancialEntry.objects.filter(period=period).order_by('fecha_hecho', 'id')
    pending_income = sum((outstanding_at(entry, period_end(period.periodo)) for entry in pending.filter(tipo=FinancialEntry.INCOME)), Decimal('0.00'))
    pending_expense = sum((outstanding_at(entry, period_end(period.periodo)) for entry in pending.filter(tipo=FinancialEntry.EXPENSE)), Decimal('0.00'))
    pending_rows = list(pending)
    entry_rows = period.entries.order_by('fecha_hecho', 'id')
    return {'id': str(period.pk), 'periodo': period.periodo, 'status': period.status,
            'confirmed_income_mxn': str(confirmed_income), 'confirmed_expense_mxn': str(confirmed_expense),
            'pending_receivable_mxn': str(pending_income), 'pending_payable_mxn': str(pending_expense),
            'entries': [
                {'entry_id': str(entry.pk), 'fecha_hecho': entry.fecha_hecho.isoformat(), 'tipo': entry.tipo,
                 'categoria_codigo': entry.categoria_codigo, 'descripcion': entry.descripcion,
                 'importe_mxn': str(entry.importe_mxn), 'paid_amount_mxn': str(entry.paid_amount_mxn),
                 'outstanding_amount_mxn': str(entry.outstanding_amount_mxn), 'estado_pago': entry.estado_pago}
                for entry in entry_rows
            ],
            'pending_commitments': [
                {'entry_id': str(entry.pk), 'tipo': entry.tipo, 'descripcion': entry.descripcion,
                 'importe_mxn': str(entry.importe_mxn), 'paid_amount_mxn': str(entry.paid_amount_mxn),
                 'outstanding_amount_mxn': str(entry.outstanding_amount_mxn)}
                for entry in pending_rows
            ],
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


@durable_financial_command("FINANCIAL_PERIOD_PREPARE", "period", versioned=True)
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
    closure = FinancialPeriodClosure.objects.create(
        period=period, version=period.version, summary=summary, reason=reason,
        closed_at=period.closed_at, closed_by=actor,
    )
    summary['closure_id'] = str(closure.pk)
    summary['closure_history'].append({
        'closure_id': str(closure.pk), 'version': closure.version, 'closed_at': closure.closed_at.isoformat(),
        'closed_by_id': str(actor.public_id), 'reason': reason,
    })
    registrar_auditoria(
        ambito=ambito_rancho(period.ranch), recurso=period, accion='CLOSE', actor=actor,
        antes=before, despues={'status': period.status, 'version': period.version,
                              'closure_id': closure.pk,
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
    source_period = FinancialPeriod.objects.select_for_update().get(pk=original.period_id)
    from apps.core.domain import ranch_today
    effective_day = ranch_today(original.ranch)
    target_period = period_for(original.ranch, effective_day)
    amount = values.get('importe_mxn', original.importe_mxn).quantize(Decimal('0.01'), rounding=ROUND_HALF_UP)
    if amount <= Decimal('0.00'):
        raise ValidationError({'importe_mxn': 'El importe compensatorio debe ser mayor que cero.'})
    productive_fact_id = values.get('productive_fact_id')
    entry = FinancialEntry.objects.create(
        ranch=original.ranch, period=target_period,
        tipo=FinancialEntry.EXPENSE if original.tipo == FinancialEntry.INCOME else FinancialEntry.INCOME,
        categoria_codigo='FINANCIAL_ADJUSTMENT', descripcion=f"Ajuste: {original.descripcion}"[:1000],
        fecha_hecho=effective_day, importe_mxn=amount, estado_pago=FinancialEntry.PENDING, contraparte=original.contraparte,
        animal_id=original.animal_id, lote_id=original.lote_id,
        movement_id=original.movement_id, productive_fact_id=productive_fact_id,
        productive_fact_annulled=values.get('productive_fact_annulled', False), adjusts_entry=original,
        actor=actor, created_by=actor, updated_by=actor,
    )
    registrar_auditoria(
        ambito=ambito_rancho(original.ranch), recurso=entry, accion='CREATE', actor=actor,
        despues={'adjusts_entry_id': original.pk, 'period_id': target_period.pk,
                 'importe_mxn': amount, 'productive_fact_annulled': values.get('productive_fact_annulled', False),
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


def apply_entry(actor, ranch, values, request_id=None):
    """Aplica una unidad ya protegida por la operación durable de sincronización."""
    entry_values = dict(values)
    body, _ = create_entry.__wrapped__(ranch.pk, actor, entry_values, request_id, _record_audit=False)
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
    from apps.animals.domain_models import AnimalFact
    movement_id = values.get("movement_id")
    if movement_id and not TransferProposal.objects.filter(
        Q(origin=ranch) | Q(destination=ranch), pk=movement_id,
    ).exists() and not AnimalFact.objects.filter(
        Q(pk=movement_id) | Q(group_id=movement_id), stay__ranch=ranch,
    ).exists():
        raise NotFound()
    lot_id = values.get("lote_id")
    if lot_id and not AnimalFact.objects.filter(group_id=lot_id, stay__ranch=ranch).exists():
        raise NotFound()
    evidence_id = values.get("comprobante_id")
    if evidence_id and not EvidenceFile.objects.filter(pk=evidence_id, ranch=ranch, status__in=['AVAILABLE', 'CONFIRMED']).exists():
        raise NotFound()
    allocation = values.get("reparto")
    if allocation:
        animal_ids = {member["animal_id"] for member in allocation["miembros"]}
        found = set(EstanciaAnimal.objects.filter(
            ranch=ranch, animal_id__in=animal_ids,
        ).exclude(status="ANNULLED").values_list("animal_id", flat=True))
        if found != animal_ids:
            raise NotFound()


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
        if member['animal_dias'] != len(eligible) or not eligible:
            raise ValidationError({'reparto': 'Los animal-días deben coincidir con la estancia elegible observada del periodo.'})
