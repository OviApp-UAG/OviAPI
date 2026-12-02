import hashlib
import json
from datetime import date
from decimal import Decimal, ROUND_HALF_UP
from zoneinfo import ZoneInfo

from django.apps import apps
from django.db import transaction
from django.db.models import Count, Q, Sum

from apps.animals.domain_models import AnimalFact
from apps.animals.models import Animal, EstanciaAnimal, Medicion
from apps.core.domain import ranch_today
from apps.reproduction.models import CriaParto, EventoReproductivo, Gestacion, Parto
from apps.ranches.models import Ranch
from apps.nutrition.models import FormulaComponent, FormulaVersion
from .catalog import BY_CODE, CALCULATION_VERSION
from .models import IndicatorSnapshot

CENT = Decimal('0.01')


def _digest(value):
    encoded = json.dumps(value, sort_keys=True, default=str, separators=(',', ':')).encode()
    return hashlib.sha256(encoded).hexdigest()


def _records(queryset, fields):
    return list(queryset.values(*fields).order_by('pk'))


def source_version(ranch, cut, start, end, codes, budget):
    """Fingerprint source rows in ranch scope; corrections yield a new immutable version."""
    stays = EstanciaAnimal.objects.filter(ranch=ranch, entry_date__lte=cut).exclude(status='ANNULLED')
    stay_ids = stays.values('pk')
    animals = Animal.objects.filter(estancias__in=stays).distinct()
    facts = AnimalFact.objects.filter(stay_id__in=stay_ids, effective_date__lte=cut)
    births = Parto.objects.filter(ranch=ranch, effective_date__lte=cut).exclude(status='ANNULLED')
    pregnancies = Gestacion.objects.filter(ranch=ranch)
    weights = Medicion.objects.filter(stay_id__in=stay_ids, type='WEIGHT', effective_date__lte=cut)
    sources = {
        'calculation_definition': CALCULATION_VERSION,
        'ranch_timezone': ranch.timezone,
        'period': [start, end, cut],
    }
    inventory = {'INVENTARIO_VIVO_CORTE', 'MORTALIDAD_GENERAL_PERIODO'}
    gestation = {'PRENEZ_POR_CAMPANA', 'PARTO_GESTACION_CONFIRMADA'}
    birth = {'PROLIFICIDAD', 'MORTINATALIDAD', 'MORTALIDAD_PREDESTETE', 'TASA_DESTETE_COHORTE'}
    requested = set(codes)
    if requested & inventory or 'GANANCIA_DIARIA_PESO' in requested or budget:
        sources['stays'] = _records(stays, ['id', 'animal_id', 'entry_date', 'exit_date', 'status'])
    if requested & inventory:
        sources['animals'] = _records(animals, ['id', 'registry_status'])
    if requested & (inventory | {'MORTALIDAD_PREDESTETE', 'TASA_DESTETE_COHORTE'}):
        kinds = {'DEATH', 'EXIT'}
        if 'INVENTARIO_VIVO_CORTE' in requested:
            kinds.update(('MISSING', 'RECOVERED', 'MISSING_CLOSED'))
        if requested & {'MORTALIDAD_PREDESTETE', 'TASA_DESTETE_COHORTE'}:
            kinds.add('WEANING')
        sources['facts'] = _records(facts.filter(kind__in=kinds),
            ['id', 'animal_id', 'stay_id', 'kind', 'effective_date', 'effective_time', 'annulled'])
    if requested & (birth | inventory | {'PARTO_GESTACION_CONFIRMADA'}):
        sources['births'] = _records(births, ['id', 'effective_date', 'status', 'pregnancy_id', 'pregnancy__cohort_id'])
        sources['children'] = _records(CriaParto.objects.filter(birth__in=births).exclude(animal__registry_status='ANNULLED'),
            ['id', 'birth_id', 'animal_id', 'birth_condition'])
    if requested & gestation:
        sources['pregnancies'] = _records(pregnancies,
            ['id', 'status', 'created_at', 'mother_id', 'breeding_event__effective_date',
             'diagnosis_event__effective_date', 'ended_at', 'cohort_id'])
    if 'GANANCIA_DIARIA_PESO' in requested:
        sources['weights'] = _records(weights, ['id', 'animal_id', 'effective_date', 'value'])
    if 'SALDO_CAJA_PERIODO' in requested:
        payments = apps.get_model('core', 'FinancialPayment').objects.filter(entry__ranch=ranch, fecha_pago__lte=cut)
        if start:
            payments = payments.filter(fecha_pago__gte=start)
        if end:
            payments = payments.filter(fecha_pago__lte=end)
        sources['payments'] = _records(payments, ['id', 'entry_id', 'fecha_pago', 'importe_mxn', 'entry__tipo'])
    if 'COSTO_ALIMENTARIO_PREVISTO' in requested and budget:
        formulas = FormulaVersion.objects.filter(ranch=ranch, identity=budget['formula_id'], revision=budget['formula_version'])
        sources['formulas'] = _records(formulas, ['id', 'daily_kg', 'base', 'valid_from', 'valid_until'])
        sources['components'] = _records(FormulaComponent.objects.filter(formula__in=formulas),
            ['id', 'ingredient_id', 'fraction', 'ingredient__price', 'ingredient__dry_fraction', 'ingredient__kg_per_unit'])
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
    if numerator is None or denominator is None or denominator == 0:
        quality = 'NOT_CALCULABLE'
        explanation = explanation or 'No hay población válida en el denominador para el periodo y cohorte solicitados.'
    else:
        value = (Decimal(numerator) * Decimal(multiplier) / Decimal(denominator)).quantize(CENT, rounding=ROUND_HALF_UP)
        if provisional:
            quality = 'PROVISIONAL'
            explanation = explanation or provisional
    return {
        'codigo': definition.code, 'nombre': definition.name, 'formula': definition.formula,
        'valor': _json_number(value),
        'unidad': definition.unit, 'numerador': _json_number(numerator),
        'denominador': _json_number(denominator),
        'cohorte_id': str(cohort_id) if cohort_id else None,
        'fecha_desde': start.isoformat() if start else None, 'fecha_hasta': end.isoformat() if end else None,
        'fecha_corte': cut.isoformat(), 'quality': quality, 'coverage': coverage or _coverage(0, 0),
        'periodo': {'fecha_desde': start.isoformat() if start else None,
                    'fecha_hasta': end.isoformat() if end else None,
                    'cohorte_id': str(cohort_id) if cohort_id else None,
                    'fecha_corte': cut.isoformat()},
        'calculation_version': CALCULATION_VERSION, 'definition_version': CALCULATION_VERSION,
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


def _exposure_window(ranch, start, end, cut):
    gestations = Gestacion.objects.filter(ranch=ranch).filter(
        Q(breeding_event__effective_date__lte=cut) | Q(breeding_event__isnull=True, created_at__date__lte=cut),
    )
    if start:
        gestations = gestations.filter(
            Q(breeding_event__effective_date__gte=start) | Q(breeding_event__isnull=True, created_at__date__gte=start),
        )
    if end:
        gestations = gestations.filter(
            Q(breeding_event__effective_date__lte=end) | Q(breeding_event__isnull=True, created_at__date__lte=end),
        )
    return gestations


def _offspring_followup(child_rows, facts):
    live_children = {
        child.animal_id: child.birth.effective_date for child in child_rows
        if child.birth.status == 'CONFIRMED' and child.birth_condition == 'LIVE'
    }
    outcomes = {}
    transitions = facts.filter(
        animal_id__in=live_children, kind__in=('DEATH', 'WEANING'),
    ).order_by('effective_date', 'effective_time', 'created_at', 'pk')
    for animal_id, kind, day in transitions.values_list('animal_id', 'kind', 'effective_date'):
        if day >= live_children[animal_id]:
            outcomes.setdefault(animal_id, kind)
    dead = sum(kind == 'DEATH' for kind in outcomes.values())
    weaned = sum(kind == 'WEANING' for kind in outcomes.values())
    return len(live_children), dead, weaned


def calculate(ranch, start, end, cut, codes, cohort_id=None, budget=None):
    if cohort_id is not None:
        return _calculate(ranch, start, end, cut, codes, cohort_id, budget)
    gestation_codes = {'PRENEZ_POR_CAMPANA', 'PARTO_GESTACION_CONFIRMADA'}
    birth_codes = {'MORTINATALIDAD', 'MORTALIDAD_PREDESTETE', 'TASA_DESTETE_COHORTE'}
    expanded = []
    for code in codes:
        if code in gestation_codes:
            campaigns = _exposure_window(ranch, start, end, cut)
            if code == 'PRENEZ_POR_CAMPANA':
                campaigns = campaigns.filter(cohort_id__isnull=False)
            scope = list(campaigns.order_by('cohort_id').values_list('cohort_id', flat=True).distinct())
        elif code in birth_codes:
            births = _cohort_births(ranch, start, end, cut, None)
            scope = list(births.order_by('pregnancy__cohort_id').values_list('pregnancy__cohort_id', flat=True).distinct())
        else:
            scope = [None]
        for identity in scope or [None]:
            expanded.extend(_calculate(
                ranch, start, end, cut, [code], identity, budget,
                unassigned_only=identity is None and code in gestation_codes | birth_codes,
            ))
    return expanded


def _calculate(ranch, start, end, cut, codes, cohort_id, budget, *, unassigned_only=False):
    requested = [BY_CODE[code] for code in codes]
    result = []
    stays = EstanciaAnimal.objects.filter(ranch=ranch, entry_date__lte=cut).exclude(status='ANNULLED').select_related('animal')
    needs_stays = bool({'INVENTARIO_VIVO_CORTE', 'MORTALIDAD_GENERAL_PERIODO'}.intersection(codes))
    cutoff_stays = list(stays) if needs_stays else []
    stillborn_ids = set(CriaParto.objects.filter(
        animal_id__in=stays.values('animal_id'), birth_condition='STILLBORN', birth__effective_date__lte=cut,
    ).exclude(birth__status='ANNULLED').values_list('animal_id', flat=True)) if needs_stays else set()
    facts = AnimalFact.objects.filter(stay__ranch=ranch, effective_date__lte=cut, annulled=False)
    births = _cohort_births(ranch, start, end, cut, cohort_id)
    if unassigned_only:
        births = births.filter(pregnancy__cohort_id__isnull=True)
    children = CriaParto.objects.filter(birth__in=births).exclude(animal__registry_status='ANNULLED')

    for definition in requested:
        code = definition.code
        row = None
        if code == 'INVENTARIO_VIVO_CORTE':
            closed_stays, missing_stays = set(), set()
            states = facts.filter(stay__in=stays, kind__in=('DEATH', 'EXIT', 'MISSING', 'RECOVERED', 'MISSING_CLOSED'))
            for stay_id, kind in states.order_by('effective_date', 'created_at', 'pk').values_list('stay_id', 'kind'):
                if kind in ('DEATH', 'EXIT'):
                    closed_stays.add(stay_id)
                elif kind == 'MISSING':
                    missing_stays.add(stay_id)
                else:
                    missing_stays.discard(stay_id)
            living = set()
            for stay in cutoff_stays:
                if ((stay.exit_date is None or stay.exit_date > cut) and stay.pk not in closed_stays
                        and stay.pk not in missing_stays and stay.animal_id not in stillborn_ids
                        and stay.animal.registry_status != 'ANNULLED'):
                    living.add(stay.animal_id)
            row = _indicator(definition, len(living), 1, cohort_id=cohort_id, start=start, end=end, cut=cut,
                             coverage=_coverage(len(cutoff_stays), len(cutoff_stays)))
            row['valor'] = float(Decimal(len(living)).quantize(CENT))
        elif code == 'PRENEZ_POR_CAMPANA':
            gestations = _exposure_window(ranch, start, end, cut).filter(cohort_id=cohort_id) if cohort_id else Gestacion.objects.none()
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
            child_rows = list(children.select_related('animal', 'birth'))
            if code == 'PARTO_GESTACION_CONFIRMADA':
                gestations = _exposure_window(ranch, start, end, cut).filter(cohort_id=cohort_id)
                ended_births = set(Parto.objects.filter(
                    ranch=ranch, pregnancy__in=gestations, status='CONFIRMED', effective_date__lte=cut,
                ).values_list('pregnancy_id', flat=True))
                ended = len(ended_births)
                confirmed_count = 0
                zone = ZoneInfo(ranch.timezone)
                for item in gestations.select_related('diagnosis_event'):
                    if item.pk in ended_births:
                        confirmed_count += 1
                    elif item.diagnosis_event and item.diagnosis_event.effective_date > cut:
                        continue
                    elif item.status in ('CONFIRMED', 'ENDED_BY_BIRTH', 'ENDED_BY_LOSS'):
                        confirmed_count += 1
                        if item.status == 'ENDED_BY_LOSS' and item.ended_at and item.ended_at.astimezone(zone).date() <= cut:
                            ended += 1
                numerator, denominator = len(ended_births), ended
                provisional = 'La cohorte de gestaciones aún no ha concluido su seguimiento.' if ended < confirmed_count else None
                row = _indicator(definition, numerator, denominator, cohort_id=cohort_id, start=start, end=end, cut=cut,
                                 coverage=_coverage(ended, confirmed_count), provisional=provisional, multiplier=100)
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
            else:
                total, dead, weaned = _offspring_followup(child_rows, facts)
                observed = dead + weaned
                row = _indicator(
                    definition, dead if code == 'MORTALIDAD_PREDESTETE' else weaned, total,
                    cohort_id=cohort_id, start=start, end=end, cut=cut, coverage=_coverage(observed, total),
                    provisional='Hay nacidos vivos sin cierre de seguimiento.' if observed < total else None,
                    multiplier=100,
                )
        elif code == 'MORTALIDAD_GENERAL_PERIODO':
            period = facts.filter(kind='DEATH')
            if start: period = period.filter(effective_date__gte=start)
            if end: period = period.filter(effective_date__lte=end)
            closed_before = set(facts.filter(stay__in=stays, kind__in=('DEATH', 'EXIT'),
                effective_date__lt=start or date.min).values_list('stay_id', flat=True))
            at_risk = set()
            for stay in cutoff_stays:
                entered = stay.entry_date <= (end or cut)
                not_exited_before = stay.exit_date is None or stay.exit_date >= (start or date.min)
                if (entered and not_exited_before and stay.animal_id not in stillborn_ids
                        and stay.pk not in closed_before and stay.animal.registry_status != 'ANNULLED'):
                    at_risk.add(stay.animal_id)
            if cohort_id:
                member_ids = set(children.values_list('animal_id', flat=True))
                at_risk &= member_ids
            numerator = period.filter(animal_id__in=at_risk).values('animal_id').distinct().count()
            row = _indicator(definition, numerator, len(at_risk), cohort_id=cohort_id, start=start, end=end, cut=cut,
                             coverage=_coverage(len(at_risk), len(at_risk)), multiplier=100)
        elif code == 'GANANCIA_DIARIA_PESO':
            weights = list(Medicion.objects.filter(
                stay__in=stays, type='WEIGHT', effective_date__lte=cut,
            ).order_by('animal_id', 'effective_date', 'created_at', 'pk'))
            if start: weights = [m for m in weights if m.effective_date >= start]
            if end: weights = [m for m in weights if m.effective_date <= end]
            if cohort_id:
                member_ids = set(children.values_list('animal_id', flat=True))
                weights = [m for m in weights if m.animal_id in member_ids]
            by_animal = {}
            for measurement in weights:
                by_animal.setdefault(measurement.animal_id, []).append(measurement)
            gain_total, day_total, observed = Decimal('0'), 0, 0
            has_negative = False
            for series in by_animal.values():
                if len(series) < 2: continue
                first, last = series[0], series[-1]
                days = (last.effective_date - first.effective_date).days
                if days <= 0: continue
                gain = last.value - first.value
                has_negative |= gain < 0
                gain_total += gain
                day_total += days
                observed += 1
            row = _indicator(definition, gain_total, day_total, cohort_id=cohort_id, start=start, end=end, cut=cut,
                             coverage=_coverage(observed, len(by_animal)), explanation='Se requieren dos pesos con fechas reales diferentes por animal.' if day_total == 0 else ('Hay ganancias negativas; revisa las mediciones correspondientes.' if has_negative else None))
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
                totals = payments.aggregate(
                    income=Sum('importe_mxn', filter=Q(entry__tipo='INCOME'), default=Decimal('0')),
                    expense=Sum('importe_mxn', filter=Q(entry__tipo='EXPENSE'), default=Decimal('0')),
                    count=Count('pk'),
                )
                income, expense = totals['income'], totals['expense']
                row = _indicator(definition, income - expense, 1, cohort_id=cohort_id, start=start, end=end, cut=cut,
                    coverage=_coverage(totals['count'], totals['count']), explanation='Cobros menos pagos reales en MXN; no es utilidad neta.')
        elif code == 'COSTO_ALIMENTARIO_PREVISTO':
            estimate, assumptions, missing = planned_feed_budget(ranch, start, end, cut, budget)
            row = _indicator(definition, estimate, 0 if estimate is None else 1,
                cohort_id=cohort_id, start=start, end=end, cut=cut,
                explanation='; '.join(missing) if missing else 'Presupuesto planificado; no representa consumo observado ni genera un asiento.')
            row['supuestos'] = assumptions
            row['faltantes'] = missing
        if row:
            row['ranch_id'] = str(ranch.pk)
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
    stays = EstanciaAnimal.objects.filter(ranch=ranch, animal_id__in=ids, entry_date__lte=start).exclude(status='ANNULLED').filter(Q(exit_date__isnull=True) | Q(exit_date__gt=end))
    if set(stays.values_list('animal_id', flat=True)) != set(ids):
        raise NotFound()
    missing = []
    components = list(formula.components.all())
    if formula.daily_kg is None:
        missing.append('Falta cantidad diaria de la fórmula.')
    if not components or sum((component.fraction for component in components), Decimal(0)) != 1:
        missing.append('Fórmula incompleta: las fracciones deben sumar uno.')
    if formula.base != 'TCO':
        missing.append('La fórmula no está expresada en tal como ofrecido (TCO).')
    if (formula.valid_from and formula.valid_from > start) or (formula.valid_until and formula.valid_until < end):
        missing.append('La fórmula no es vigente durante todo el periodo.')
    unit_cost = Decimal(0)
    for component in components:
        ingredient = component.ingredient
        if ingredient.price is None:
            missing.append(f'Falta precio del ingrediente {ingredient.identity}, versión {ingredient.revision}.')
            continue
        unit_cost += component.fraction * ingredient.price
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
