from decimal import Decimal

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
from .models import FinancialEntry, FinancialPayment, FinancialPeriod


def period_for(ranch, day):
    periodo = day.strftime('%Y-%m')
    period, _ = FinancialPeriod.objects.get_or_create(ranch=ranch, periodo=periodo)
    period = FinancialPeriod.objects.select_for_update().get(pk=period.pk)
    if period.status != FinancialPeriod.OPEN:
        raise StateConflict()
    return period


def _entry_payload(values):
    keys = ('fecha_hecho', 'tipo', 'categoria_codigo', 'descripcion', 'importe_mxn', 'estado_pago',
            'fecha_pago', 'contraparte', 'animal_id', 'lote_id', 'movement_id', 'comprobante_id', 'is_proposal')
    normalized = {key: values.get(key, False if key == 'is_proposal' else None) for key in keys}
    return {key: str(value) if value is not None else None for key, value in normalized.items()}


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
        'is_proposal': entry.is_proposal, 'paid_amount_mxn': str(entry.paid_amount_mxn),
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
def create_entry(ranch_id, actor, values, request_id):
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
    entry = FinancialEntry.objects.create(
        ranch=ranch, period=origin_period, actor=actor, created_by=actor, updated_by=actor,
        operation_id=op_id, **{key: value for key, value in values.items() if key != 'operation_id'},
    )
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


def period_data(period):
    payments = FinancialPayment.objects.filter(period=period)
    confirmed_income = payments.filter(entry__tipo=FinancialEntry.INCOME).aggregate(total=Sum('importe_mxn'))['total'] or Decimal('0.00')
    confirmed_expense = payments.filter(entry__tipo=FinancialEntry.EXPENSE).aggregate(total=Sum('importe_mxn'))['total'] or Decimal('0.00')
    pending = FinancialEntry.objects.filter(period=period)
    pending_income = sum((outstanding_at(entry, period_end(period.periodo)) for entry in pending.filter(tipo=FinancialEntry.INCOME)), Decimal('0.00'))
    pending_expense = sum((outstanding_at(entry, period_end(period.periodo)) for entry in pending.filter(tipo=FinancialEntry.EXPENSE)), Decimal('0.00'))
    return {'id': str(period.pk), 'periodo': period.periodo, 'status': period.status,
            'confirmed_income_mxn': str(confirmed_income), 'confirmed_expense_mxn': str(confirmed_expense),
            'pending_receivable_mxn': str(pending_income), 'pending_payable_mxn': str(pending_expense),
            'version': period.version}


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
    entry_values = {key: value for key, value in values.items() if key != "operation_id"}
    body, _ = create_entry.__wrapped__(ranch.pk, actor, entry_values, request_id)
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
