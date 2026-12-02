"""Registra el dictamen humano después de comprobar la versión y su evidencia."""

from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied

from apps.accounts.access_policy import PermissionCode
from apps.accounts.credentials import ProfessionalAccreditation
from apps.core.domain import domain_error, json_data, metadata, ranch_today, require_access
from apps.core.exceptions import StateConflict, VersionConflict
from apps.storage.services import nutrition_review_evidence
from apps.synchronization.services import fingerprint_payload

from .approval_models import NutritionReview, NutritionReviewEvidence
from .models import FormulaEvaluation, FormulaVersion, IngredientVersion
from .nutricion import CUMPLIMIENTO_ARITMETICO, Componente, NutritionValidationError, evaluate_formula
from .serializers import ProfileInput
from .services import NutritionConflict, formula_data, ingredient_domain, is_validated, profile_data, profile_domain


def _professional(actor, ranch):
    now = timezone.now()
    accreditation = ProfessionalAccreditation.objects.select_for_update().filter(
        ranch=ranch, user=actor, active=True, valid_from__lte=now,
    ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now)).order_by('-valid_from', 'pk').first()
    if accreditation is None:
        raise PermissionDenied()
    require_access(actor, ranch.pk, PermissionCode.NUTRITION_VALIDATE, professional=True, section='NUTRITION')
    return accreditation


def _exact_version(model, ranch, identity, revision):
    versions = model.objects.filter(ranch=ranch, identity=identity)
    version = versions.select_for_update().filter(revision=revision).first()
    if version is None:
        if versions.exists():
            raise VersionConflict()
        raise NotFound()
    return version


def _check_current_version(version, today):
    if (not version.active or version.valid_from is None or
            (version.valid_until is not None and version.valid_until < max(version.valid_from, today))):
        raise NutritionConflict('vigencia_desde', 'La versión necesita un período de vigencia válido y utilizable.')


def _profile_fingerprint(profile):
    return fingerprint_payload({
        'ranch_id': profile.ranch_id, 'id': profile.identity, 'revision': profile.revision, 'name': profile.name,
        'species': profile.species, 'category': profile.category, 'physiological_state': profile.physiological_state,
        'criteria': profile.criteria, 'source': profile.source, 'start': profile.valid_from, 'end': profile.valid_until,
        'min_weight_kg': profile.min_weight_kg, 'max_weight_kg': profile.max_weight_kg,
        'limits': profile.limits, 'restrictions': profile.restrictions,
    })


def formula_content_fingerprint(formula, profile, rows=None):
    if rows is None:
        rows = formula.components.select_related('ingredient').order_by('ingredient_id')
    return fingerprint_payload({
        'ranch_id': formula.ranch_id, 'id': formula.identity, 'revision': formula.revision, 'name': formula.name,
        'base': formula.base, 'profile_id': profile.pk, 'profile_sha256': _profile_fingerprint(profile),
        'daily_kg': formula.daily_kg, 'start': formula.valid_from, 'end': formula.valid_until,
        'ingredients': [{
            'id': row.ingredient_id, 'revision': row.ingredient.revision, 'fraction': row.fraction,
            'name': row.ingredient.name, 'purchase_unit': row.ingredient.purchase_unit,
            'kg_per_unit': row.ingredient.kg_per_unit, 'price': row.ingredient.price,
            'dry_fraction': row.ingredient.dry_fraction, 'analysis': row.ingredient.analysis,
            'source': row.ingredient.source, 'source_date': row.ingredient.source_date,
        } for row in rows],
    })


def _evaluation_snapshot(result):
    ingredients = sorted(result.get('ingredientes', []), key=lambda row: (row['ingrediente_id'], row['version']))
    return {'ingredientes': ingredients, **{field: result.get(field) for field in (
        'composicion', 'limites', 'restricciones_ingredientes', 'resultado',
    )}}


def _check_formula(formula, today, values):
    profile = formula.profile
    if profile is None or profile.ranch_id != formula.ranch_id:
        raise NutritionConflict('perfil_id', 'La fórmula debe referir un perfil aprobado dentro del rancho.')
    review = getattr(profile, 'nutrition_review', None)
    if not is_validated(profile) or review is None or review.revoked_at or not profile.active:
        raise NutritionConflict('perfil_id', 'El perfil debe contar con un dictamen profesional documentado vigente.')
    if review.content_sha256 != _profile_fingerprint(profile):
        raise NutritionConflict('perfil_id', 'El contenido del perfil difiere del registrado en su dictamen.')
    if formula.daily_kg is None or formula.daily_kg <= 0 or formula.base != 'TCO':
        raise NutritionConflict('cantidad_diaria_kg', 'Indica la cantidad diaria positiva y la base de la fórmula revisada.')
    if formula.valid_from < profile.valid_from or (profile.valid_until is not None and (
            formula.valid_until is None or formula.valid_until > profile.valid_until)):
        raise NutritionConflict('vigencia_desde', 'La vigencia de la fórmula debe quedar dentro de la del perfil.')

    evaluation = FormulaEvaluation.objects.filter(
        pk=values['evaluation_id'], ranch_id=formula.ranch_id, formula=formula, profile=profile,
    ).first()
    if evaluation is None:
        raise NotFound()
    if evaluation.version != values['evaluation_version']:
        raise VersionConflict()
    if (evaluation.evaluated_on < formula.valid_from or
            (formula.valid_until is not None and evaluation.evaluated_on > formula.valid_until)):
        raise NutritionConflict('evaluation_id', 'La fecha de la evaluación debe corresponder a la vigencia de la fórmula y su perfil.')
    if 'propuesta' in evaluation.result or evaluation.result.get('resultado') != CUMPLIMIENTO_ARITMETICO:
        raise NutritionConflict('evaluation_id', 'Se requiere una evaluación base con todos los límites y restricciones cumplidos.')

    rows = list(formula.components.select_related('ingredient').order_by('ingredient_id'))
    if any(row.ingredient.ranch_id != formula.ranch_id or not row.ingredient.active or
           not row.ingredient.source.strip() or row.ingredient.source_date > today for row in rows):
        raise NutritionConflict('ingredientes', 'Cada ingrediente requiere una versión activa y una fuente fechada en este rancho.')
    try:
        components = [Componente(ingredient_domain(row.ingredient), row.fraction) for row in rows]
        current = evaluate_formula(components, profile_domain(profile))
    except NutritionValidationError as exc:
        domain_error(exc)
    content = formula_content_fingerprint(formula, profile, rows)
    if (evaluation.result.get('content_sha256') != content or current['resultado'] != CUMPLIMIENTO_ARITMETICO or
            json_data(_evaluation_snapshot(current)) != _evaluation_snapshot(evaluation.result)):
        raise NutritionConflict('evaluation_id', 'Repite la evaluación base sobre el contenido actual antes de aprobar.')
    return evaluation, content


def _check_profile(profile, operation_id):
    if profile.species != 'OVINO':
        raise NutritionConflict('especie', 'La aprobación nutricional corresponde a perfiles ovinos.')
    # Las filas importadas deben cumplir las mismas reglas que los borradores creados por la API.
    fields = ProfileInput().fields
    data = {key: value for key, value in profile_data(profile).items() if key in fields}
    validated = ProfileInput(data=json_data({**data, 'operation_id': operation_id}))
    validated.is_valid(raise_exception=True)
    restrictions = validated.validated_data.get('restricciones_ingredientes', [])
    ids = {row['ingrediente_id'] for row in restrictions}
    if ids and IngredientVersion.objects.filter(ranch_id=profile.ranch_id, identity__in=ids).values(
            'identity').distinct().count() != len(ids):
        raise NutritionConflict('restricciones_ingredientes', 'Cada restricción debe referir un ingrediente del rancho.')
    return _profile_fingerprint(profile)


def _version_data(version, review):
    data = formula_data(version) if isinstance(version, FormulaVersion) else profile_data(version)
    return {**data, 'review_id': review.pk if review is not None else None}


def _audit_data(version, review):
    return {'version_id': version.pk, 'revision': version.revision,
            'status': version.status, 'review_id': review.pk if review else None}


def _set_version_status(version, status, actor, *, approved_at=None):
    version.status = status
    version.version += 1
    version.updated_by = actor
    fields = ['status', 'version', 'updated_by', 'updated_at']
    if approved_at is not None:
        version.validated_by = actor
        version.validated_at = approved_at
        fields += ['validated_by', 'validated_at']
    version.save(update_fields=fields)


def approve_version(actor, ranch, model, identity, values):
    """Se ejecuta bajo el bloqueo del rancho de write_operation."""
    accreditation = _professional(actor, ranch)
    version = _exact_version(model, ranch, identity, values['base_version'])
    if version.status != model.Status.DRAFT or getattr(version, 'nutrition_review', None):
        raise StateConflict()
    if not values['evidence_ids']:
        raise NutritionConflict('g_02', 'Adjunta el dictamen profesional en PDF vinculado a esta versión.')
    links = nutrition_review_evidence(ranch.pk, version, values['evidence_ids'])
    today = ranch_today(ranch)
    _check_current_version(version, today)
    if model is FormulaVersion:
        evaluation, content = _check_formula(version, today, values)
        target = {'formula': version, 'evaluation': evaluation}
    else:
        content = _check_profile(version, values['operation_id'])
        target = {'profile': version}
    review = NutritionReview.objects.create(
        **metadata(actor), **target, accreditation=accreditation, reason=values['motivo'],
        content_sha256=content,
        evidence_snapshot=[{'id': str(link.file_id), 'sha256': link.file.stored_sha256} for link in links],
    )
    NutritionReviewEvidence.objects.bulk_create([NutritionReviewEvidence(review=review, link=link) for link in links])
    _set_version_status(version, model.Status.VALIDATED, actor, approved_at=review.created_at)
    return review, _version_data(version, review), {'action': 'VALIDATE', 'after': _audit_data(version, review)}


def revoke_version(actor, ranch, model, identity, values):
    """Registra el retiro del dictamen sin modificar el contenido revisado."""
    accreditation = _professional(actor, ranch)
    version = _exact_version(model, ranch, identity, values['base_version'])
    if not is_validated(version):
        raise StateConflict()
    review = getattr(version, 'nutrition_review', None)
    if review is not None and review.revoked_at is not None:
        raise StateConflict()
    before = _audit_data(version, review)
    if review is not None:
        review.revoked_at = timezone.now()
        review.revoked_by = actor
        review.revocation_accreditation = accreditation
        review.revocation_reason = values['motivo']
        review.version += 1
        review.updated_by = actor
        review.save(update_fields=['revoked_at', 'revoked_by', 'revocation_accreditation', 'revocation_reason',
                                   'version', 'updated_by', 'updated_at'])
    _set_version_status(version, model.Status.REVOKED, actor)
    return review or version, {**_version_data(version, review), 'status': model.Status.REVOKED}, {
        'action': 'REVOKE', 'before': before, 'after': _audit_data(version, review),
    }


def review_data(review, version):
    return {'id': review.pk, 'version': version.revision, 'resource_id': version.identity,
            'status': version.status, 'decision_version': review.version, 'reviewed_at': review.created_at,
            'reviewed_by': review.created_by.public_id, 'motivo': review.reason,
            'content_sha256': review.content_sha256, 'evidence': review.evidence_snapshot,
            'evaluation_id': review.evaluation_id,
            'revoked_at': review.revoked_at, 'revoked_by': review.revoked_by.public_id if review.revoked_by_id else None,
            'revocation_reason': review.revocation_reason or None}
