"""Versiones explícitas de origen, evaluación durable y ninguna aprobación implícita."""
from django.db import models
from rest_framework.exceptions import NotFound, ValidationError
from apps.core.domain import metadata, json_data, ranch_today, domain_error, require_access
from apps.accounts.access_policy import PermissionCode
from apps.core.exceptions import VersionConflict
from .models import IngredientVersion, NutritionProfileVersion, FormulaVersion, FormulaComponent, FormulaEvaluation
from .nutricion import Ingrediente, Componente, validate_formula, evaluate_formula, compare_substitution, NutritionValidationError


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


def create_profile(actor, ranch, values):
    require_access(actor, ranch.pk, PermissionCode.NUTRITION_VALIDATE, professional=True, section='NUTRITION')
    for restriction in values.get('restricciones_ingredientes', []):
        if not IngredientVersion.objects.filter(ranch=ranch, identity=restriction['ingrediente_id']).exists():
            raise ValidationError({'restricciones_ingredientes': 'Hay un ingrediente fuera del ámbito.'})
    row = NutritionProfileVersion.objects.create(**metadata(actor), ranch=ranch, name=values['nombre'],
        species=values['especie'], category=values['categoria'], physiological_state=values['situacion_fisiologica'],
        source=values['fuente'], valid_from=values['vigencia_desde'], limits=json_data(values['limites']),
        restrictions=json_data(values.get('restricciones_ingredientes', [])))
    return row, {**profile_domain(row), 'nombre': row.name, 'status': row.status, 'aprobacion_profesional': False}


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
            'status': row.status, 'aprobacion_profesional': False,
            'ingredientes': [{'ingrediente_id': str(c.ingredient.identity), 'version': c.ingredient.revision, 'fraccion': c.fraction,
                              **({'nombre': c.ingredient.name} if include_names else {})}
                             for c in row.components.select_related('ingredient').order_by('id')]}


def evaluate(actor, ranch, values):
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
    today = ranch_today(ranch)
    if not profile.active or profile.valid_from > today or (profile.valid_until and profile.valid_until < today):
        for evaluation in ([result['actual'], result['propuesta']] if substitutions else [result]):
            evaluation.update(resultado='NOT_EVALUABLE', motivo='PROFILE_OUTSIDE_VALIDITY')
    result['aprobacion_profesional'] = False
    result['estado_perfil'] = profile.status
    result['formula_id'], result['formula_version'] = str(formula.identity), formula.revision
    row = FormulaEvaluation.objects.create(**metadata(actor), ranch=ranch, formula=formula, profile=profile,
        result=json_data(result), evaluated_on=today)
    return row, {'id': str(row.pk), 'version': row.version, **row.result}
