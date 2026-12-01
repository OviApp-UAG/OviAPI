import hashlib
import json
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from uuid import UUID

from django.apps import apps
from django.db import transaction
from django.db.models import Q, Sum

from apps.animals.domain_models import AnimalFact
from apps.animals.models import Animal, EstanciaAnimal, Medicion
from apps.core.domain import ranch_today
from apps.reproduction.models import CriaParto, EventoReproductivo, Gestacion, Parto
from apps.ranches.models import Ranch
from apps.nutrition.models import FormulaVersion, FormulaComponent, IngredientVersion
from .catalog import BY_CODE, CALCULATION_VERSION
from .models import IndicatorSnapshot

CENT = Decimal('0.01')


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, default=str, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def _records(queryset, fields):
    return list(queryset.values(*fields).order_by('pk'))


def source_version(ranch, cut, start, end):
    """Fingerprint source rows in ranch scope; corrections yield a new immutable version."""
    stays = EstanciaAnimal.objects.filter(ranch=ranch, entry_date__lte=cut).exclude(status='ANNULLED')
    stay_ids = list(stays.values_list('pk', flat=True))
    animals = Animal.objects.filter(estancias__in=stays).distinct()
    facts = AnimalFact.objects.filter(stay_id__in=stay_ids, effective_date__lte=cut)
    births = Parto.objects.filter(ranch=ranch, effective_date__lte=cut).exclude(status='ANNULLED')
    pregnancies = Gestacion.objects.filter(ranch=ranch)
    weights = Medicion.objects.filter(stay_id__in=stay_ids, type='WEIGHT', effective_date__lte=cut)
    sources = {
        'calculation_definition': CALCULATION_VERSION,
        'stays': _records(stays, ['id', 'version', 'updated_at', 'entry_date', 'exit_date', 'status']),
        'animals': _records(animals, ['id', 'version', 'updated_at', 'birth_date', 'registry_status']),
        'facts': _records(facts, ['id', 'version', 'updated_at', 'kind', 'effective_date', 'annulled', 'group_id']),
        'births': _records(births, ['id', 'version', 'updated_at', 'effective_date', 'status', 'pregnancy_id']),
        'children': _records(CriaParto.objects.filter(birth__in=births), ['id', 'version', 'updated_at', 'birth_id', 'animal_id', 'birth_condition']),
        'pregnancies': _records(pregnancies, ['id', 'version', 'updated_at', 'status', 'diagnosis_event_id', 'ended_at', 'cohort_id']),
        'events': _records(EventoReproductivo.objects.filter(ranch=ranch, effective_date__lte=cut), ['id', 'version', 'updated_at', 'type', 'effective_date', 'data']),
        'weights': _records(weights, ['id', 'version', 'updated_at', 'animal_id', 'effective_date', 'value']),
        'period': [start, end, cut],
    }
    try:
        payments = apps.get_model('core', 'FinancialPayment').objects.filter(entry__ranch=ranch, fecha_pago__lte=cut)
        if start:
            payments = payments.filter(fecha_pago__gte=start)
        if end:
            payments = payments.filter(fecha_pago__lte=end)
        sources['payments'] = _records(payments, ['id', 'entry_id', 'fecha_pago', 'importe_mxn', 'entry__tipo'])
    except LookupError:
        sources['payments'] = None
    sources['formulas'] = _records(FormulaVersion.objects.filter(ranch=ranch),
        ['id', 'identity', 'revision', 'updated_at', 'daily_kg', 'base', 'valid_from', 'valid_until'])
    sources['components'] = _records(FormulaComponent.objects.filter(formula__ranch=ranch),
        ['id', 'formula_id', 'ingredient_id', 'fraction', 'ingredient__price', 'ingredient__dry_fraction'])
    return _digest(sources)


def _coverage(observed, total):
    missing = max(total - observed, 0)
    return {'observed': observed, 'missing': missing, 'total': total,
            'ratio': float((Decimal(observed) / Decimal(total)).quantize(Decimal('0.0001'))) if total else None}


def _json_number(value):
    if value is None:
        return None
    return float(value) if isinstance(value, Decimal) else value


def _indicator(definition, numerator, denominator, *, cohort_id, start, end, cut,
               coverage=None, provisional=None, explanation=None, multiplier=1):
    quality = 'FINAL'
    value = None
    if denominator is None or denominator == 0:
        quality = 'NOT_CALCULABLE'
        explanation = explanation or 'No hay población válida en el denominador para el periodo y cohorte solicitados.'
    else:
        value = (Decimal(numerator) * Decimal(multiplier) / Decimal(denominator)).quantize(CENT, rounding=ROUND_HALF_UP)
        if provisional:
            quality = 'PROVISIONAL'
            explanation = explanation or provisional
    return {
        'codigo': definition.code, 'nombre': definition.name, 'valor': _json_number(value),
        'unidad': definition.unit, 'numerador': _json_number(numerator),
        'denominador': _json_number(denominator),
        'cohorte_id': str(cohort_id) if cohort_id else None,
        'fecha_desde': start.isoformat() if start else None, 'fecha_hasta': end.isoformat() if end else None,
        'fecha_corte': cut.isoformat(), 'quality': quality, 'coverage': coverage or _coverage(0, 0),
        'periodo': {'fecha_desde': start.isoformat() if start else None,
                    'fecha_hasta': end.isoformat() if end else None,
                    'cohorte_id': str(cohort_id) if cohort_id else None,
                    'fecha_corte': cut.isoformat()},
        'calculation_version': CALCULATION_VERSION, 'definition_version': '1.0',
        'source_data_version': '', 'explanation': explanation,
    }


def _cohort_births(ranch, start, end, cut, cohort_id):
    births = Parto.objects.filter(ranch=ranch, effective_date__lte=cut).exclude(status='ANNULLED')
    if start:
        births = births.filter(effective_date__gte=start)
    if end:
        births = births.filter(effective_date__lte=end)
    if cohort_id:
        births = births.filter(Q(pregnancy__cohort_id=cohort_id) | Q(pregnancy_id=cohort_id) | Q(pk=cohort_id))
    return births


def calculate(ranch, start, end, cut, codes, cohort_id=None, budget=None):
    if cohort_id is None:
        expanded = []
        for code in codes:
            if code == 'PRENEZ_POR_CAMPANA':
                campaigns = Gestacion.objects.filter(ranch=ranch, cohort_id__isnull=False)
                if start: campaigns = campaigns.filter(Q(breeding_event__effective_date__gte=start) | Q(breeding_event__isnull=True, created_at__date__gte=start))
                if end: campaigns = campaigns.filter(Q(breeding_event__effective_date__lte=end) | Q(breeding_event__isnull=True, created_at__date__lte=end))
                campaign_ids = list(campaigns.values_list('cohort_id', flat=True).distinct())
                if campaign_ids:
                    for identity in campaign_ids:
                        expanded.extend(calculate(ranch, start, end, cut, [code], identity, budget))
                else:
                    expanded.append(_indicator(BY_CODE[code], 0, 0, cohort_id=None, start=start, end=end, cut=cut,
                        coverage=_coverage(0, 0), explanation='No hay una campaña reproductiva identificada en la ventana solicitada.'))
            elif code == 'PARTO_GESTACION_CONFIRMADA':
                campaigns = Gestacion.objects.filter(ranch=ranch, status__in=['ENDED_BY_BIRTH', 'ENDED_BY_LOSS'],
                    cohort_id__isnull=False, ended_at__date__lte=cut)
                if start: campaigns = campaigns.filter(Q(breeding_event__effective_date__gte=start) | Q(breeding_event__isnull=True, created_at__date__gte=start))
                if end: campaigns = campaigns.filter(Q(breeding_event__effective_date__lte=end) | Q(breeding_event__isnull=True, created_at__date__lte=end))
                campaign_ids = list(campaigns.values_list('cohort_id', flat=True).distinct())
                if campaign_ids:
                    for identity in campaign_ids:
                        expanded.extend(calculate(ranch, start, end, cut, [code], identity, budget))
                else:
                    expanded.extend(calculate(ranch, start, end, cut, [code], UUID(int=0, version=4), budget))
            elif code in {'PROLIFICIDAD', 'MORTINATALIDAD', 'MORTALIDAD_PREDESTETE', 'TASA_DESTETE_COHORTE'}:
                birth_query = _cohort_births(ranch, start, end, cut, None)
                cohort_ids = list(birth_query.values_list('id', flat=True))
                if not cohort_ids:
                    expanded.extend(calculate(ranch, start, end, cut, [code], UUID(int=0, version=4), budget))
                for identity in cohort_ids:
                    expanded.extend(calculate(ranch, start, end, cut, [code], identity, budget))
        # Non-cohort formulas are evaluated once after cohort formulas are expanded.
        cohort_codes = {'PRENEZ_POR_CAMPANA', 'PARTO_GESTACION_CONFIRMADA', 'PROLIFICIDAD', 'MORTINATALIDAD',
                        'MORTALIDAD_PREDESTETE', 'TASA_DESTETE_COHORTE'}
        non_cohort_codes = [code for code in codes if code not in cohort_codes]
        if non_cohort_codes:
            expanded.extend(calculate(ranch, start, end, cut, non_cohort_codes, UUID(int=0, version=4), budget))
            for item in expanded:
                if item['cohorte_id'] == str(UUID(int=0, version=4)):
                    item['cohorte_id'] = None
        return expanded
    if cohort_id == UUID(int=0, version=4):
        cohort_id = None
    requested = [BY_CODE[code] for code in codes]
    result = []
    stays = EstanciaAnimal.objects.filter(ranch=ranch, entry_date__lte=cut).exclude(status='ANNULLED').select_related('animal')
    cutoff_stays = list(stays)
    facts = AnimalFact.objects.filter(stay__ranch=ranch, effective_date__lte=cut, annulled=False)
    births = _cohort_births(ranch, start, end, cut, cohort_id)
    children = CriaParto.objects.filter(birth__in=births)

    for definition in requested:
        code = definition.code
        row = None
        if code == 'INVENTARIO_VIVO_CORTE':
            living = set()
            for stay in cutoff_stays:
                state_facts = list(stay.facts.filter(annulled=False, effective_date__lte=cut).order_by('effective_date', 'created_at'))
                dead = any(fact.kind in ['DEATH', 'EXIT'] for fact in state_facts)
                missing = False
                for fact in state_facts:
                    if fact.kind == 'MISSING':
                        missing = True
                    elif fact.kind in ['RECOVERED', 'MISSING_CLOSED']:
                        missing = False
                stillborn = CriaParto.objects.filter(animal=stay.animal, birth_condition='STILLBORN', birth__effective_date__lte=cut).exclude(birth__status='ANNULLED').exists()
                if (stay.exit_date is None or stay.exit_date > cut) and not dead and not missing and not stillborn and stay.animal.registry_status != 'ANNULLED':
                    living.add(stay.animal_id)
            row = _indicator(definition, len(living), 1, cohort_id=cohort_id, start=start, end=end, cut=cut,
                             coverage=_coverage(len(cutoff_stays), len(cutoff_stays)))
            row['valor'] = float(Decimal(len(living)).quantize(CENT))
        elif code == 'PRENEZ_POR_CAMPANA':
            gestations = Gestacion.objects.filter(ranch=ranch).filter(Q(breeding_event__effective_date__lte=cut) | Q(breeding_event__isnull=True, created_at__date__lte=cut))
            if start: gestations = gestations.filter(Q(breeding_event__effective_date__gte=start) | Q(breeding_event__isnull=True, created_at__date__gte=start))
            if end: gestations = gestations.filter(Q(breeding_event__effective_date__lte=end) | Q(breeding_event__isnull=True, created_at__date__lte=end))
            if cohort_id: gestations = gestations.filter(cohort_id=cohort_id)
            gestation_rows = list(gestations.select_related('diagnosis_event'))
            # The population is unique females, not repeated episodes for the same ewe.
            exposed_ids = {item.mother_id for item in gestation_rows}
            total = len(exposed_ids)
            confirmed_ids = {item.mother_id for item in gestation_rows
                if item.status in ['CONFIRMED', 'ENDED_BY_BIRTH', 'ENDED_BY_LOSS']
                and item.diagnosis_event is not None and item.diagnosis_event.effective_date <= cut}
            diagnosed_ids = {item.mother_id for item in gestation_rows
                if item.diagnosis_event is not None and item.diagnosis_event.effective_date <= cut}
            confirmed, diagnosed = len(confirmed_ids), len(diagnosed_ids)
            row = _indicator(definition, confirmed, total, cohort_id=cohort_id, start=start, end=end, cut=cut,
                             coverage=_coverage(diagnosed, total), provisional='Hay hembras expuestas sin diagnóstico al corte.' if diagnosed < total else None,
                             explanation='Hay hembras expuestas sin diagnóstico al corte.' if diagnosed < total else None, multiplier=100)
        elif code in ('PARTO_GESTACION_CONFIRMADA', 'PROLIFICIDAD', 'MORTINATALIDAD', 'MORTALIDAD_PREDESTETE', 'TASA_DESTETE_COHORTE'):
            birth_list = list(births.select_related('pregnancy'))
            birth_ids = [birth.pk for birth in birth_list]
            child_rows = list(children.select_related('animal', 'birth'))
            if code == 'PARTO_GESTACION_CONFIRMADA':
                confirmed = Gestacion.objects.filter(ranch=ranch, status__in=['ENDED_BY_BIRTH', 'ENDED_BY_LOSS'], ended_at__date__lte=cut).filter(
                    Q(breeding_event__effective_date__lte=cut) | Q(breeding_event__isnull=True, created_at__date__lte=cut))
                if start: confirmed = confirmed.filter(Q(breeding_event__effective_date__gte=start) | Q(breeding_event__isnull=True, created_at__date__gte=start))
                if end: confirmed = confirmed.filter(Q(breeding_event__effective_date__lte=end) | Q(breeding_event__isnull=True, created_at__date__lte=end))
                if cohort_id: confirmed = confirmed.filter(cohort_id=cohort_id)
                denominator = confirmed.count()
                numerator = confirmed.filter(partos__in=birth_list).distinct().count()
                provisional = 'La cohorte de gestaciones aún no ha concluido su seguimiento.' if cut < (end or cut) else None
                row = _indicator(definition, numerator, denominator, cohort_id=cohort_id, start=start, end=end, cut=cut,
                                 coverage=_coverage(numerator, denominator), provisional=provisional, multiplier=100)
            elif code == 'PROLIFICIDAD':
                valid_births = [item for item in birth_list if item.status == 'CONFIRMED']
                n = sum(1 for child in child_rows if child.birth.status == 'CONFIRMED')
                row = _indicator(definition, n, len(valid_births), cohort_id=cohort_id, start=start, end=end, cut=cut,
                                 coverage=_coverage(len(valid_births), len(birth_list)))
            elif code == 'MORTINATALIDAD':
                total = sum(1 for child in child_rows if child.birth.status == 'CONFIRMED')
                stillborn = sum(1 for child in child_rows if child.birth.status == 'CONFIRMED' and child.birth_condition == 'STILLBORN')
                row = _indicator(definition, stillborn, total, cohort_id=cohort_id, start=start, end=end, cut=cut,
                                 coverage=_coverage(total, total), multiplier=100)
            elif code == 'MORTALIDAD_PREDESTETE':
                live_children = [child for child in child_rows if child.birth.status == 'CONFIRMED' and child.birth_condition == 'LIVE']
                dead = 0
                observed_followup = 0
                for child in live_children:
                    death = AnimalFact.objects.filter(animal=child.animal, stay__ranch=ranch, kind='DEATH', annulled=False, effective_date__lte=cut).exists()
                    weaned = AnimalFact.objects.filter(animal=child.animal, stay__ranch=ranch, kind='WEANING', annulled=False, effective_date__lte=cut).exists()
                    dead += int(death and not weaned)
                    observed_followup += int(death or weaned)
                row = _indicator(definition, dead, len(live_children), cohort_id=cohort_id, start=start, end=end, cut=cut,
                                 coverage=_coverage(observed_followup, len(live_children)), provisional='Hay nacidos vivos que siguen lactantes o sin cierre de seguimiento.' if observed_followup < len(live_children) or (end and cut < end) else None,
                                 explanation='Hay nacidos vivos que siguen lactantes o sin cierre de seguimiento.' if observed_followup < len(live_children) or (end and cut < end) else None, multiplier=100)
            else:
                live_children = [child for child in child_rows if child.birth.status == 'CONFIRMED' and child.birth_condition == 'LIVE']
                weaned = sum(1 for child in live_children if AnimalFact.objects.filter(animal=child.animal, stay__ranch=ranch, kind='WEANING', annulled=False, effective_date__lte=cut).exists())
                open_followup = weaned < len(live_children) or (end is not None and cut < end)
                row = _indicator(definition, weaned, len(live_children), cohort_id=cohort_id, start=start, end=end, cut=cut,
                                 coverage=_coverage(weaned, len(live_children)), provisional='Hay crías sin destete registrado o la ventana sigue abierta.' if open_followup else None,
                                 explanation='Hay crías sin destete registrado o la ventana sigue abierta.' if open_followup else None, multiplier=100)
        elif code == 'MORTALIDAD_GENERAL_PERIODO':
            period = facts.filter(kind='DEATH')
            if start: period = period.filter(effective_date__gte=start)
            if end: period = period.filter(effective_date__lte=end)
            numerator = period.values('animal_id').distinct().count()
            at_risk = set()
            for stay in cutoff_stays:
                entered = stay.entry_date <= (end or cut)
                not_exited_before = stay.exit_date is None or stay.exit_date >= (start or date.min)
                stillborn = CriaParto.objects.filter(animal_id=stay.animal_id, birth_condition='STILLBORN').exclude(birth__status='ANNULLED').exists()
                dead_before = stay.facts.filter(kind='DEATH', annulled=False, effective_date__lt=start or date.min).exists()
                if entered and not_exited_before and not stillborn and not dead_before:
                    at_risk.add(stay.animal_id)
            if cohort_id:
                member_ids = set(children.values_list('animal_id', flat=True))
                at_risk &= member_ids
            numerator = period.filter(animal_id__in=at_risk).values('animal_id').distinct().count()
            row = _indicator(definition, numerator, len(at_risk), cohort_id=cohort_id, start=start, end=end, cut=cut,
                             coverage=_coverage(len(at_risk), len(at_risk)), multiplier=100)
        elif code == 'GANANCIA_DIARIA_PESO':
            weights = list(Medicion.objects.filter(stay__ranch=ranch, type='WEIGHT', effective_date__lte=cut).order_by('animal_id', 'effective_date'))
            if start: weights = [m for m in weights if m.effective_date >= start]
            if end: weights = [m for m in weights if m.effective_date <= end]
            if cohort_id:
                member_ids = set(children.values_list('animal_id', flat=True))
                weights = [m for m in weights if m.animal_id in member_ids]
            by_animal = {}
            for measurement in weights:
                by_animal.setdefault(measurement.animal_id, []).append(measurement)
            gain_total, day_total, observed = Decimal('0'), 0, 0
            for series in by_animal.values():
                if len(series) < 2: continue
                first, last = series[0], series[-1]
                days = (last.effective_date - first.effective_date).days
                if days <= 0: continue
                gain_total += last.value - first.value
                day_total += days
                observed += 1
            row = _indicator(definition, gain_total, day_total, cohort_id=cohort_id, start=start, end=end, cut=cut,
                             coverage=_coverage(observed, len(by_animal)), explanation='Se requieren dos pesos con fechas reales diferentes por animal.' if day_total == 0 else ('Ganancia negativa: revisar las mediciones sin convertirlas en cero.' if gain_total < 0 else None))
        elif code == 'SALDO_CAJA_PERIODO':
            try:
                Payment = apps.get_model('core', 'FinancialPayment')
            except LookupError:
                Payment = None
            if Payment is None:
                row = _indicator(definition, 0, 0, cohort_id=cohort_id, start=start, end=end, cut=cut,
                    explanation='El módulo de pagos no está disponible.')
            else:
                payments = Payment.objects.filter(entry__ranch=ranch, fecha_pago__lte=min(end or cut, cut))
                if start:
                    payments = payments.filter(fecha_pago__gte=start)
                income = payments.filter(entry__tipo='INCOME').aggregate(total=Sum('importe_mxn'))['total'] or Decimal('0')
                expense = payments.filter(entry__tipo='EXPENSE').aggregate(total=Sum('importe_mxn'))['total'] or Decimal('0')
                row = _indicator(definition, income - expense, 1, cohort_id=cohort_id, start=start, end=end, cut=cut,
                    coverage=_coverage(payments.count(), payments.count()), explanation='Cobros menos pagos reales en MXN; no es utilidad neta.')
        elif code == 'COSTO_ALIMENTARIO_PREVISTO':
            estimate, assumptions, missing = planned_feed_budget(ranch, start, end, cut, budget)
            row = _indicator(definition, estimate or 0, 0 if estimate is None else 1,
                cohort_id=cohort_id, start=start, end=end, cut=cut,
                explanation='; '.join(missing) if missing else 'Presupuesto planificado; no representa consumo observado ni genera un asiento.')
            row['supuestos'] = assumptions
            row['faltantes'] = missing
        if row:
            # Any open requested window remains provisional unless already not calculable.
            if row['quality'] == 'FINAL' and end is not None and cut < end:
                row['quality'] = 'PROVISIONAL'
                row['explanation'] = 'La ventana solicitada aún no ha llegado a su fecha final de seguimiento.'
            result.append(row)
    return result



def planned_feed_budget(ranch, start, end, cut, budget):
    from rest_framework.exceptions import NotFound
    assumptions = dict(budget or {})
    if not budget or start is None or end is None:
        return None, assumptions, ['Se requieren fechas, fórmula/version y animales explícitos para un presupuesto.']
    formula = FormulaVersion.objects.filter(ranch=ranch, identity=budget['formula_id'],
        revision=budget['formula_version']).prefetch_related('components__ingredient').first()
    if formula is None:
        raise NotFound()
    ids = budget['animal_ids']
    stays = EstanciaAnimal.objects.filter(ranch=ranch, animal_id__in=ids, entry_date__lte=start).exclude(status='ANNULLED').filter(Q(exit_date__isnull=True) | Q(exit_date__gte=end))
    if set(stays.values_list('animal_id', flat=True)) != set(ids):
        raise NotFound()
    missing = []
    components = list(formula.components.all())
    if formula.daily_kg is None:
        missing.append('Falta cantidad diaria de la fórmula.')
    if not components or sum((component.fraction for component in components), Decimal(0)) != 1:
        missing.append('Fórmula incompleta: las fracciones deben sumar uno.')
    if (formula.valid_from and formula.valid_from > start) or (formula.valid_until and formula.valid_until < end):
        missing.append('La fórmula no es vigente durante todo el periodo.')
    unit_cost = Decimal(0)
    for component in components:
        ingredient = component.ingredient
        if ingredient.price is None:
            missing.append(f'Falta precio del ingrediente {ingredient.identity}, versión {ingredient.revision}.')
            continue
        fraction = component.fraction
        if formula.base == 'MS':
            if not ingredient.dry_fraction:
                missing.append(f'Falta materia seca del ingrediente {ingredient.identity}.')
                continue
            fraction /= ingredient.dry_fraction
        unit_cost += fraction * ingredient.price
    days = (end - start).days + 1
    assumptions = {'formula_id': str(formula.identity), 'formula_version': formula.revision,
        'animal_ids': [str(identity) for identity in ids], 'cantidad_animales': len(ids),
        'dias': days, 'base': formula.base, 'cantidad_diaria_kg': _json_number(formula.daily_kg),
        'precio_mxn_kg': _json_number(unit_cost) if not missing else None, 'is_observed_consumption': False}
    if missing:
        return None, assumptions, missing
    return formula.daily_kg * unit_cost * days * len(ids), assumptions, []


def version_and_store(ranch, query_key, source_data_version, results):
    with transaction.atomic():
        Ranch.objects.select_for_update().only('pk').get(pk=ranch.pk)
        latest = IndicatorSnapshot.objects.select_for_update().filter(ranch_id=ranch.pk, query_key=query_key).order_by('-calculation_version').first()
        if latest and latest.source_data_version == source_data_version:
            return latest.payload
        version = latest.calculation_version + 1 if latest else 1
        for item in results:
            item['source_data_version'] = source_data_version
            item['calculation_version'] = version
        IndicatorSnapshot.objects.create(ranch_id=ranch.pk, query_key=query_key, calculation_version=version,
                                         source_data_version=source_data_version, payload=results)
        return results
