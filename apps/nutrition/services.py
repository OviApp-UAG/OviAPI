"""Versiones explícitas de origen, evaluación durable y ninguna aprobación implícita."""
from datetime import timedelta

from django.db import transaction
from django.db.models import Max, Q
from rest_framework.exceptions import NotFound, ValidationError
from apps.core.domain import actor_stay, metadata, json_data, ranch_today, domain_error, require_access
from apps.accounts.access_policy import PermissionCode
from apps.animals.domain_models import AnimalFact, ReproductiveAssessment
from apps.animals.estado_animal import INVENTARIO_ACTIVO, compute_age, compute_stage, compute_mother_lactation, latest_aptitude
from apps.animals.models import Medicion
from apps.animals.projections import state_input
from apps.core.exceptions import StateConflict, VersionConflict
from apps.health.models import HealthApplication
from apps.ranches.services import lock_ranch
from apps.reproduction.models import Gestacion, Parto
from . import applicability
from .models import DietAssignment, IngredientVersion, NutritionProfileVersion, FormulaVersion, FormulaComponent, FormulaEvaluation
from .nutricion import CUMPLE, DESCONOCIDO, NO_EVALUABLE, Ingrediente, Componente, validate_formula, evaluate_formula, compare_substitution, NutritionValidationError


class NutritionConflict(StateConflict):
    def __init__(self, field, message):
        self.issue = {'field': field, 'code': 'INVALID_VALUE', 'message': message}
        super().__init__()


def version_record(model, ranch_id, identity, revision):
    row = model.objects.filter(ranch_id=ranch_id, identity=identity, revision=revision).first()
    if row is None:
        raise NotFound()
    return row


def ingredient_domain(row):
    return Ingrediente.desde_datos({'id': str(row.identity), 'version': row.revision, 'fraccion_ms': row.dry_fraction,
        'precio_mxn_kg_tco': row.price, 'analisis': row.analysis})


def ingredient_data(row):
    return {'id': str(row.identity), 'version': row.revision, 'nombre': row.name, 'unidad_compra': row.purchase_unit,
            'kg_por_unidad': row.kg_per_unit, 'precio_mxn_kg_tco': row.price, 'fraccion_ms': row.dry_fraction,
            'analisis': row.analysis, 'fuente': row.source, 'fecha_fuente': row.source_date, 'activo': row.active}


def new_revision(model, ranch, values, identity):
    if identity is None:
        if values.get('base_version') is not None:
            raise ValidationError({'base_version': 'La creación inicial no lleva una versión previa.'})
        return {}
    latest = model.objects.filter(identity=identity, ranch=ranch).order_by('-revision').first()
    if latest is None:
        raise NotFound()
    if not values.get('motivo'):
        raise ValidationError({'motivo': 'Indica el motivo de la nueva versión.'})
    if values.get('base_version') != latest.revision:
        raise VersionConflict()
    return {'identity': identity, 'revision': latest.revision + 1}


def create_ingredient(actor, ranch, values, identity=None):
    revision = new_revision(IngredientVersion, ranch, values, identity)
    row = IngredientVersion.objects.create(**metadata(actor), **revision, ranch=ranch,
        name=values['nombre'], purchase_unit=values['unidad_compra'], kg_per_unit=values['kg_por_unidad'],
        price=values.get('precio_mxn_kg_tco'), dry_fraction=values.get('fraccion_ms'),
        analysis=json_data(values.get('analisis')), source=values['fuente'], source_date=values['fecha_fuente'])
    try:
        ingredient_domain(row)
    except NutritionValidationError as exc:
        domain_error(exc)
    return row, ingredient_data(row)


def profile_domain(row):
    return {'id': str(row.identity), 'version': row.revision, 'limites': row.limits, 'restricciones_ingredientes': row.restrictions}


def is_validated(row):
    return bool(row.status == row.Status.VALIDATED and row.validated_at and row.validated_by_id)


def approval_data(row):
    validated = is_validated(row)
    if row.status == row.Status.REVOKED or not row.active:
        status = 'INACTIVE'
    else:
        status = row.Status.VALIDATED if validated else row.Status.DRAFT
    historical_approval = validated or row.status == row.Status.REVOKED
    review = getattr(row, 'nutrition_review', None) if historical_approval else None
    review_status = 'RECORDED' if review else 'LEGACY' if historical_approval else None
    return {'status': status, 'aprobacion_profesional': validated,
            'validated_by': row.validated_by.public_id if historical_approval and row.validated_by_id else None,
            'validated_at': row.validated_at if historical_approval else None,
            'review_status': review_status, 'decision_status': row.status, 'version_resource_id': row.pk,
            'created_at': row.created_at, 'updated_at': row.updated_at}


def profile_data(row):
    return {**profile_domain(row), **approval_data(row), 'nombre': row.name, 'especie': row.species,
            'categoria': row.category, 'situacion_fisiologica': row.physiological_state, 'criterios': row.criteria, 'fuente': row.source,
            'vigencia_desde': row.valid_from, 'vigencia_hasta': row.valid_until,
            'peso_desde_kg': row.min_weight_kg, 'peso_hasta_kg': row.max_weight_kg}


@transaction.atomic
def create_profile(actor, ranch, values, identity=None):
    if identity:
        lock_ranch(ranch.pk)
    require_access(actor, ranch.pk, PermissionCode.NUTRITION_VALIDATE, professional=True, section='NUTRITION')
    revision = new_revision(NutritionProfileVersion, ranch, values, identity)
    for restriction in values.get('restricciones_ingredientes', []):
        if not IngredientVersion.objects.filter(ranch=ranch, identity=restriction['ingrediente_id']).exists():
            raise ValidationError({'restricciones_ingredientes': 'Hay un ingrediente fuera del ámbito.'})
    row = NutritionProfileVersion.objects.create(**metadata(actor), **revision, ranch=ranch, name=values['nombre'],
        species=values['especie'], category=values['categoria'], physiological_state=values['situacion_fisiologica'],
        criteria=values.get('criterios', {}),
        source=values['fuente'], valid_from=values['vigencia_desde'], valid_until=values.get('vigencia_hasta'),
        min_weight_kg=values.get('peso_desde_kg'), max_weight_kg=values.get('peso_hasta_kg'), limits=json_data(values['limites']),
        restrictions=json_data(values.get('restricciones_ingredientes', [])))
    return row, profile_data(row)


def create_formula(actor, ranch, values, identity=None):
    revision = new_revision(FormulaVersion, ranch, values, identity)
    selected, domains = [], []
    for component in values['ingredientes']:
        ingredient = version_record(IngredientVersion, ranch.pk, component['ingrediente_id'], component['version'])
        if not ingredient.active:
            raise ValidationError({'ingredientes': 'El ingrediente está desactivado.'})
        selected.append((ingredient, component['fraccion']))
        domains.append(Componente(ingredient_domain(ingredient), component['fraccion']))
    try:
        validate_formula(domains)
    except NutritionValidationError as exc:
        domain_error(exc)
    profile = None
    if values.get('perfil_id'):
        profile = version_record(NutritionProfileVersion, ranch.pk, values['perfil_id'], values['perfil_version'])
    row = FormulaVersion.objects.create(**metadata(actor), **revision, ranch=ranch, name=values['nombre'], base='TCO',
        profile=profile, daily_kg=values.get('cantidad_diaria_kg'), valid_from=values.get('vigencia_desde'), valid_until=values.get('vigencia_hasta'))
    FormulaComponent.objects.bulk_create([FormulaComponent(formula=row, ingredient=ingredient, fraction=fraction) for ingredient, fraction in selected])
    return row, formula_data(row)


def formula_data(row, *, include_names=False):
    return {'id': str(row.identity), 'version': row.revision, 'nombre': row.name, 'base': row.base,
            **approval_data(row), 'perfil_id': row.profile.identity if row.profile_id else None,
            'perfil_version': row.profile.revision if row.profile_id else None, 'cantidad_diaria_kg': row.daily_kg,
            'vigencia_desde': row.valid_from, 'vigencia_hasta': row.valid_until,
            'ingredientes': [{'ingrediente_id': str(c.ingredient.identity), 'version': c.ingredient.revision, 'fraccion': c.fraction,
                              **({'nombre': c.ingredient.name} if include_names else {})}
                             for c in row.components.select_related('ingredient').order_by('id')]}


def evaluation_summary(result):
    results = [{**row, 'compliance': 'PASS' if row['resultado'] == CUMPLE else
                'UNKNOWN' if row['resultado'] == DESCONOCIDO else 'FAIL'} for row in result['limites']]
    missing = [f'results.{i}.valor' for i, row in enumerate(results) if row['compliance'] == 'UNKNOWN']
    if result.get('motivo') == 'PROFILE_OUTSIDE_VALIDITY':
        missing.append('perfil.vigencia')
    return {'status': 'NOT_EVALUABLE' if result['resultado'] == NO_EVALUABLE else 'EVALUABLE',
            'results': results, 'missing_fields': missing, 'cost_mxn_kg_tco': result['composicion']['costo_mxn_kg_tco']}


def evaluate(actor, ranch, values):
    from .approvals import formula_content_fingerprint

    formula = version_record(FormulaVersion, ranch.pk, values['formula_id'], values['formula_version'])
    profile = version_record(NutritionProfileVersion, ranch.pk, values['perfil_id'], values['perfil_version'])
    components = [Componente(ingredient_domain(c.ingredient), c.fraction) for c in formula.components.select_related('ingredient')]
    substitutions = [{**item, 'ingrediente_origen_id': str(item['ingrediente_origen_id']),
                      'ingrediente_destino_id': str(item['ingrediente_destino_id'])} for item in values.get('sustituciones', [])]
    try:
        if substitutions:
            ingredients = [c.ingrediente for c in components]
            for item in substitutions:
                destination = version_record(IngredientVersion, ranch.pk, item['ingrediente_destino_id'], item['version_destino'])
                if not destination.active:
                    raise ValidationError({'sustituciones': 'El ingrediente está desactivado.'})
                ingredients.append(ingredient_domain(destination))
            result = compare_substitution(components, substitutions, ingredients, profile_domain(profile))
        else:
            result = evaluate_formula(components, profile_domain(profile))
    except NutritionValidationError as exc:
        domain_error(exc)
    application_day = values.get('fecha_aplicacion', ranch_today(ranch))
    evaluations = [result['actual'], result['propuesta']] if substitutions else [result]
    for evaluation in evaluations:
        if not profile.active or profile.valid_from > application_day or (profile.valid_until and profile.valid_until < application_day):
            evaluation.update(resultado=NO_EVALUABLE, motivo='PROFILE_OUTSIDE_VALIDITY')
        evaluation.update(evaluation_summary(evaluation))
    if substitutions:
        result.update(evaluation_summary(result['propuesta']))
    result['aprobacion_profesional'] = False
    result['estado_perfil'] = approval_data(profile)['status']
    result['formula_id'], result['formula_version'] = str(formula.identity), formula.revision
    result['perfil_id'], result['perfil_version'] = str(profile.identity), profile.revision
    result['fecha_aplicacion'] = application_day
    if not substitutions:
        result['content_sha256'] = formula_content_fingerprint(formula, profile)
    row = FormulaEvaluation.objects.create(**metadata(actor), ranch=ranch, formula=formula, profile=profile,
        result=json_data(result), evaluated_on=application_day)
    return row, {'id': str(row.pk), 'version': row.version, 'created_at': row.created_at,
                 'updated_at': row.updated_at, **row.result}


def review_dimensions(source, day):
    estimate = source['edad_estimada']
    if estimate and estimate['fecha_estimacion'] > day:
        estimate = None
    birth = source['fecha_nacimiento']
    age = compute_age(day, birth if birth and birth <= day else None, estimate)
    stage = compute_stage(age, source['destetado'], source['cria_conocida'])['etapa']
    lactation = compute_mother_lactation(source['crias'], source['ingreso']) if source['sexo'] == 'FEMALE' else None
    assessment = latest_aptitude(source['evaluaciones'], day)['evaluacion_id']
    return stage, source['gestacion'], lactation, source['sanidad'], assessment, source['sexo'], source['estado_inventario']


def state_for_profile(dimensions):
    stage, gestation, lactation, health, _, sex, _ = dimensions
    return {'etapa': stage, 'gestacion': gestation, 'lactancia': lactation, 'sanidad': health, 'sexo': sex}


def weights_by_stay(stay_ids, day):
    weights = Medicion.objects.filter(stay_id__in=stay_ids, type='WEIGHT', unit='kg', effective_date__lte=day)
    latest = weights.order_by('stay_id', '-effective_date', '-created_at', '-id').distinct('stay_id')
    return dict(latest.values_list('stay_id', 'value'))


def assignment_end(row):
    successor = getattr(row, 'superseded_by', None)
    last_day = successor.start_date - timedelta(days=1) if successor is not None else None
    return min((day for day in (row.end_date, row.stay.exit_date, last_day) if day is not None), default=None)


def assignment_status(row, today, clinical_change, dimensions, weight):
    end = assignment_end(row)
    if end and end < today:
        return DietAssignment.Status.ENDED
    if clinical_change and clinical_change > row.created_at:
        return DietAssignment.Status.PENDING_REEVALUATION
    profile = row.formula.profile
    current_day = max(row.start_date, today)
    if not profile or any(not revision.active or revision.status == 'REVOKED'
                          or (revision.valid_from and revision.valid_from > current_day)
                          or (revision.valid_until and revision.valid_until < current_day)
                          for revision in (row.formula, profile)):
        return DietAssignment.Status.PENDING_REEVALUATION
    key, current = (row.stay_id, row.start_date), (row.stay_id, current_day)
    if current not in dimensions:
        dimensions[current] = review_dimensions(state_input(row.stay, today), current_day)
    recorded = tuple(row.condition_at_assignment)
    if not recorded:
        if key not in dimensions:
            dimensions[key] = review_dimensions(state_input(row.stay, row.start_date), row.start_date)
        recorded = dimensions[key]
    observed = dimensions[current]
    # Los cinco elementos originales siguen siendo comparables en asignaciones anteriores.
    if recorded != observed[:len(recorded)]:
        return DietAssignment.Status.PENDING_REEVALUATION
    if (observed[-1] not in INVENTARIO_ACTIVO or not applicability.matches_conditions(profile, state_for_profile(observed))
            or not applicability.matches_weight(profile, weight)):
        return DietAssignment.Status.PENDING_REEVALUATION
    return DietAssignment.Status.ACTIVE


def assignment_list(rows, today, status):
    rows = list(rows)
    if not rows:
        return []
    stays = {row.stay_id: row.stay for row in rows}
    clinical_changes = latest_clinical_changes(stays, today, min(row.created_at for row in rows))
    dimensions = {}
    weights = weights_by_stay(stays, today)
    data = []
    for row in rows:
        current_status = assignment_status(row, today, clinical_changes.get(row.stay_id), dimensions, weights.get(row.stay_id))
        if not status or status == current_status:
            data.append(assignment_data(row, current_status))
    return data


def latest_clinical_changes(stays, today, recorded_after):
    facts = {'stay_id__in': stays, 'effective_date__lte': today, 'updated_at__gt': recorded_after}
    assessments = ReproductiveAssessment.objects.filter(**facts)
    treatments = HealthApplication.objects.filter(**facts)
    husbandry = AnimalFact.objects.filter(**facts, kind__in=('ISOLATION', 'REINTEGRATION', 'WEANING'))
    direct = {}
    for records in (assessments, treatments, husbandry):
        for stay_id, changed_at in records.values('stay_id').annotate(last=Max('updated_at')).values_list('stay_id', 'last'):
            direct[stay_id] = max(changed_at, direct.get(stay_id, changed_at))

    mothers = {'ranch_id__in': {stay.ranch_id for stay in stays.values()},
               'mother_id__in': {stay.animal_id for stay in stays.values()}, 'updated_at__gt': recorded_after}
    births = Parto.objects.filter(**mothers, effective_date__lte=today).exclude(status='UNDER_REVIEW')
    pregnancies = Gestacion.objects.filter(**mothers).filter(
        Q(diagnosis_event__effective_date__lte=today) | Q(breeding_event__effective_date__lte=today)
        | Q(diagnosis_event__isnull=True, breeding_event__isnull=True, created_at__date__lte=today))
    reproductive = {}
    for records in (births, pregnancies):
        grouped = records.values('ranch_id', 'mother_id').annotate(last=Max('updated_at'))
        for ranch_id, mother_id, changed_at in grouped.values_list('ranch_id', 'mother_id', 'last'):
            reproductive[ranch_id, mother_id] = max(changed_at, reproductive.get((ranch_id, mother_id), changed_at))
    for stay_id, stay in stays.items():
        change = reproductive.get((stay.ranch_id, stay.animal_id))
        if change:
            direct[stay_id] = max(change, direct.get(stay_id, change))
    return direct


def assignment_data(row, status):
    return json_data({'id': row.pk, 'version': row.version, 'created_at': row.created_at, 'updated_at': row.updated_at,
        'animal_id': row.stay.animal_id, 'formula_id': row.formula.identity, 'formula_version': row.formula.revision,
        'cantidad_diaria_kg': row.daily_kg, 'fecha_inicio': row.start_date, 'fecha_fin': row.end_date,
        'fecha_fin_efectiva': assignment_end(row), 'status': status, 'motivo': row.reason,
        'sustituye_id': row.supersedes_id, 'responsable_id': row.created_by.public_id if row.created_by_id else None})


def validate_assignment_profile(stay, profile, start, end, today):
    state_day = min(start, today)
    source = state_input(stay, state_day)
    dimensions = review_dimensions(source, start)
    state = state_for_profile(dimensions)
    weight = weights_by_stay([stay.pk], state_day).get(stay.pk)
    if (source['estado_inventario'] not in INVENTARIO_ACTIVO or not applicability.matches_conditions(profile, state)
            or not applicability.matches_weight(profile, weight)):
        raise NutritionConflict('formula_id', 'El perfil no cubre todas las condiciones o faltan datos. Requiere revisión profesional.')
    available = {'ranch_id': stay.ranch_id, 'status': 'VALIDATED', 'active': True, 'validated_at__isnull': False,
                 'validated_by__isnull': False, 'valid_from__lte': start}
    validity = Q(valid_until__isnull=True)
    if end is not None:
        validity |= Q(valid_until__gte=end)
    formulas = FormulaVersion.objects.filter(validity, **available).values('profile_id')
    alternatives = NutritionProfileVersion.objects.filter(validity, **available, species=profile.species,
        category=profile.category, pk__in=formulas).exclude(identity=profile.identity)
    for other in alternatives:
        could_apply = applicability.matches_conditions(other, state) and (weight is None or applicability.matches_weight(other, weight))
        if could_apply and not applicability.more_specific(profile, other):
            raise NutritionConflict('formula_id', 'Las condiciones compiten entre perfiles aplicables. Requiere revisión profesional.')
    return dimensions


def assignment_predecessor(stay, profile, start, end):
    candidates = DietAssignment.objects.filter(stay=stay, formula__ranch=stay.ranch).select_related(
        'formula__profile', 'superseded_by', 'stay__animal', 'stay__ranch')
    candidates = candidates.filter(Q(end_date__isnull=True) | Q(end_date__gte=start)).filter(
        Q(superseded_by__isnull=True) | Q(superseded_by__start_date__gt=start))
    if end:
        candidates = candidates.filter(start_date__lte=end)
    overlaps = list(candidates.order_by('start_date')[:2])
    if not overlaps:
        return None
    if len(overlaps) != 1 or overlaps[0].start_date > start or getattr(overlaps[0], 'superseded_by', None) is not None:
        raise NutritionConflict('fecha_inicio', 'Hay asignaciones programadas en el período. Requiere revisión profesional.')
    previous = overlaps[0]
    previous_profile = previous.formula.profile
    if previous_profile and (previous_profile.species, previous_profile.category, applicability.scope_conditions(previous_profile)) == (
            profile.species, profile.category, applicability.scope_conditions(profile)):
        return previous
    if assignment_list([previous], min(start, ranch_today(stay.ranch)), None)[0]['status'] == DietAssignment.Status.PENDING_REEVALUATION:
        return previous
    raise NutritionConflict('formula_id', 'Las condiciones compiten sin perfil combinado validado. Requiere revisión profesional.')


def request_assignment(actor, ranch, animal_id, values):
    start, end = values['fecha_inicio'], values.get('fecha_fin')
    stay = actor_stay(actor, ranch.pk, animal_id, PermissionCode.NUTRITION_READ, on=start, lock=True, section='NUTRITION')
    formula = version_record(FormulaVersion, ranch.pk, values['formula_id'], values['formula_version'])
    profile = formula.profile
    if not profile or profile.ranch_id != ranch.pk or not is_validated(profile) or not is_validated(formula):
        raise NutritionConflict('formula_id', 'La fórmula y su perfil deben contar con una validación profesional vigente.')
    if getattr(formula, 'nutrition_review', None) is not None and values['cantidad_diaria_kg'] != formula.daily_kg:
        raise NutritionConflict('cantidad_diaria_kg', 'La cantidad debe coincidir con la revisión profesional de esta versión.')
    for version in (formula, profile):
        if (not version.active or version.valid_from is None or start < version.valid_from
                or (version.valid_until is not None and (end is None or end > version.valid_until))):
            raise NutritionConflict('fecha_inicio', 'El período debe quedar dentro de la vigencia de la fórmula y el perfil.')
    if stay.exit_date is not None and (end is None or end > stay.exit_date):
        raise NutritionConflict('fecha_fin', 'El período supera el fin de la estancia.')
    dimensions = validate_assignment_profile(stay, profile, start, end, ranch_today(ranch))
    previous = assignment_predecessor(stay, profile, start, end)
    row = DietAssignment.objects.create(**metadata(actor), stay=stay, formula=formula, daily_kg=values['cantidad_diaria_kg'],
        start_date=start, end_date=end, reason=values['motivo'], supersedes=previous, condition_at_assignment=dimensions)
    return row, assignment_data(row, DietAssignment.Status.ACTIVE)
