"""Posibles duplicados de parto: detección, revisión y resolución (API-027; REGLAS 3.5, RF-06/19).

Dos teléfonos sin red pueden guardar el mismo parto con operaciones distintas. El primero que
llega se conserva; el segundo queda como ``BirthReview`` con su contenido, sin crías en el
inventario, hasta que lo decide la autoridad de 3.5:

- ``LINK_DUPLICATE``: era el mismo parto. La captura se enlaza al primer envío y no se admite.
- ``ADMIT_DISTINCT``: era otro hecho. Se guarda como parto, con el autor de la captura.

La resolución, el cambio y el acuse de la captura se confirman en una sola transacción; el
primer parto no se modifica ni se borra, y una resolución no se reabre.
"""
from collections import defaultdict
from datetime import datetime, time
from uuid import uuid4

from django.contrib.auth import get_user_model
from django.db import transaction
from django.db.models import F, OuterRef, Q, Subquery
from django.utils import timezone
from rest_framework.exceptions import ErrorDetail, NotAuthenticated, NotFound, PermissionDenied, ValidationError
from rest_framework.settings import api_settings

from apps.accounts.access_policy import (
    PermissionCode, ProfileCode, effective_vinculo_permissions, evaluate_access, vinculo_is_active,
)
from apps.accounts.credentials import DatabaseAccreditationReader
from apps.accounts.sensitive_action_policy import Scope, ScopeKind
from apps.accounts.serializers import instant
from apps.accounts.services import _advisory_lock
from apps.animals.models import Animal, FolioEstancia, Medicion
from apps.associations.models import Afiliacion
from apps.core.models import Vinculo
from apps.auditing.services import ContextoAuditoria, ambito_rancho
from apps.core.domain import json_data, require_responsible
from apps.core.exceptions import ERRORS, ISSUES, StateConflict, VersionConflict
from apps.ranches.services import (
    base_data, confirm_operation, lock_ranch, operation_replay, require_ranch_access,
)
from apps.storage.models import EvidenceLink
from apps.synchronization.models import Operacion

from .models import CriaParto, Parto
from .reservation_models import BirthReview

RESOLVE_KIND = 'BIRTH_DUPLICATE_RESOLVE'
#: Estado público de la revisión de duplicado, según su decisión.
PUBLIC_STATUS = {'': 'UNDER_REVIEW', 'LINK_DUPLICATE': 'LINKED_DUPLICATE', 'ADMIT_DISTINCT': 'ADMITTED_DISTINCT'}
DECISION_OF = {status: decision for decision, status in PUBLIC_STATUS.items()}
SUSPECTED = Q(first_birth__isnull=False) | Q(first_review__isnull=False)
REVIEWER_PROFILES = (ProfileCode.ASSOCIATION_ADMIN.value, ProfileCode.EVALUATOR_TECH.value)
#: Error de ADR-002 con el que se rechaza una captura enlazada como duplicado. Es el mismo en
#: el acuse guardado, en `captura.receipt` y al repetir el envío.
DUPLICATE_ERROR = {
    'code': 'VALIDATION_ERROR', 'message': ERRORS['VALIDATION_ERROR'][1],
    'details': [{'field': None, 'code': 'ALREADY_EXISTS', 'message': ISSUES['ALREADY_EXISTS']}],
}
OFFSPRING_FIELDS = ('client_ref', 'folio', 'sexo', 'condicion_nacimiento', 'raza_codigo', 'color_codigo', 'peso_nacimiento_kg')


# --- Detección ---------------------------------------------------------------------------


def find_first(ranch, mother, effective_date, pregnancy_id):
    """Primer envío recibido del mismo parto: ``(parto, revisión, base)``; sin coincidencia, base ``''``.

    REGLAS 3.5: se compara por rancho, madre y gestación; sin gestación, por madre y fecha
    efectiva. La fecha también se revisa cuando la captura trae una gestación que ningún envío
    anterior usó: una hembra no pare dos veces el mismo día. Se llama con el rancho bloqueado.

    El primero puede ser un parto guardado o, si todavía no hay ninguno, la captura más
    antigua que sigue en revisión (por ejemplo, la que espera a la asociación).
    """
    births = Parto.objects.filter(ranch=ranch, mother=mother).exclude(status='ANNULLED').order_by('created_at', 'pk')
    pending = BirthReview.objects.filter(ranch=ranch, mother=mother, status='UNDER_REVIEW').order_by('created_at', 'pk')
    by_pregnancy = (
        (births.filter(pregnancy_id=pregnancy_id), pending.filter(payload__gestacion_id=str(pregnancy_id)))
        if pregnancy_id else None
    )
    by_date = (births.filter(effective_date=effective_date), pending.filter(payload__fecha_efectiva=effective_date.isoformat()))
    for basis, candidates in (('PREGNANCY', by_pregnancy), ('MOTHER_DATE', by_date)):
        if candidates is None:
            continue
        birth = candidates[0].first()
        review = candidates[1].first()
        if birth is not None and (review is None or birth.created_at <= review.created_at):
            return birth, None, basis
        if review is not None:
            return None, review, basis
    return None, None, ''


# --- Autoridad ---------------------------------------------------------------------------


def institutional_affiliations(actor, association_id):
    from apps.associations.policy import ranchos_asignados, vinculos_vigentes
    from apps.associations.services import q_viva

    now = timezone.now()
    links = vinculos_vigentes(actor, now).filter(scope_type='ASSOCIATION', association_id=association_id,
        association__status='ACTIVE', profile__in=REVIEWER_PROFILES)
    if not any(PermissionCode.CORRECTION_RESOLVE in effective_vinculo_permissions(link) for link in links):
        raise NotFound()
    affiliations = Afiliacion.objects.filter(association_id=association_id, association__status='ACTIVE').filter(q_viva(now))
    assigned = ranchos_asignados(actor, association_id, now)
    return affiliations if assigned is None else affiliations.filter(ranch_id__in=assigned)


def authorize(actor, ranch_id, *, capturer_id=None, section='BIRTHS', expected_association_id=None):
    """Autoridad de REGLAS 3.5 sobre los posibles duplicados del rancho, hoy.

    Rancho afiliado (vínculo vigente o salida pendiente): quien resuelve correcciones por la
    asociación (`correction.resolve`), nunca quien hizo la captura. Rancho independiente: un
    dueño con edición directa. El dueño de un rancho afiliado y la asociación de un rancho que
    no es suyo no entran.
    """
    current = get_user_model().objects.filter(pk=actor.pk).values('is_active', 'status').first()
    if current is None or not current['is_active'] or current['status'] != 'ACTIVE':
        raise NotAuthenticated()
    from apps.associations.services import q_viva
    now = timezone.now()
    affiliation = Afiliacion.objects.filter(ranch_id=ranch_id).filter(q_viva(now)).first()
    if expected_association_id is not None and (affiliation is None or affiliation.association_id != expected_association_id):
        raise NotFound()
    if affiliation is None:
        require_ranch_access(actor, ranch_id, PermissionCode.ANIMAL_EDIT_DIRECT, owner=True)
        return None
    if capturer_id == actor.pk:
        raise PermissionDenied()
    links = Vinculo.objects.filter(user=actor, scope_type='ASSOCIATION',
        association_id=affiliation.association_id, profile__in=REVIEWER_PROFILES)
    allowed_sections = {'IDENTIFICATION', 'INVENTORY', 'BIRTHS', 'FILIATION', 'PROCEDURES'} | set(affiliation.shared_sections)
    for link in links:
        if not vinculo_is_active(link, now):
            continue
        if (link.profile == ProfileCode.EVALUATOR_TECH.value
                and not link.delegated_ranches.filter(pk=ranch_id).exists()):
            continue
        decision = evaluate_access(actor, Scope(ScopeKind.ASSOCIATION, affiliation.association_id),
            PermissionCode.CORRECTION_RESOLVE, now=now,
            accreditation_reader=_RanchAccreditation(ranch_id))
        if decision.allowed and section in allowed_sections:
            return affiliation
    visibility = evaluate_access(actor, Scope(ScopeKind.RANCH, ranch_id), PermissionCode.CORRECTION_RESOLVE,
        section=section, now=now, accreditation_reader=DatabaseAccreditationReader())
    if visibility.http_status == 404:
        raise NotFound()
    raise PermissionDenied()


class _RanchAccreditation:
    def __init__(self, ranch_id):
        self.scope = Scope(ScopeKind.RANCH, ranch_id)

    def is_verified(self, actor, scope):
        return DatabaseAccreditationReader().is_verified(actor, self.scope)


# --- Lectura -----------------------------------------------------------------------------


def suspected_reviews():
    return BirthReview.objects.filter(SUSPECTED).select_related('created_by', 'resolved_by')


def _instant_of(day, value):
    """El instante del parto que se capturó, para compararlo con el del primer envío."""
    try:
        return instant(datetime.combine(datetime.fromisoformat(day).date(), time.fromisoformat(value)))
    except (TypeError, ValueError):
        return None


def display_folio(animal_field, ranch_field='ranch_id', *, at_opening=True):
    """Último folio registrado del animal en el rancho, opcionalmente al abrir el trámite."""
    folios = FolioEstancia.objects.filter(
        ranch_id=OuterRef(ranch_field), estancia__animal_id=OuterRef(animal_field),
    ).exclude(status='ANNULLED')
    if at_opening:
        folios = folios.filter(valid_from__lte=OuterRef('created_at'))
    return Subquery(folios.order_by('-valid_from', '-pk').values('folio')[:1])


def capture_data(review, receipt=None, *, display_names=False):
    payload = review.payload if isinstance(review.payload, dict) else {}
    return {
        **({'receipt': receipt} if receipt is not None else {}),
        'status': review.status, 'motivo_revision': review.reason,
        'revision_institucional': review.institutional_review,
        'actor_id': review.created_by.public_id if review.created_by_id else None,
        **({'actor_name': review.created_by.nombre if review.created_by_id else None} if display_names else {}),
        'fecha_efectiva': payload.get('fecha_efectiva'),
        'captured_at': instant(review.captured_at),
        'motivo_historico': payload.get('motivo_historico'), 'motivo_sin_gestacion': payload.get('motivo_sin_gestacion'),
        'instante_efectivo': _instant_of(payload.get('fecha_efectiva'), payload.get('hora_efectiva')),
        'gestacion_id': payload.get('gestacion_id'), 'responsable_id': payload.get('responsable_id'),
        'evidence_ids': list(payload.get('evidence_ids') or []),
        'parto_id': review.admitted_birth_id,
        'crias': [{field: child.get(field) for field in OFFSPRING_FIELDS}
                  for child in payload.get('crias') or [] if isinstance(child, dict)],
    }


class _Page:
    """Lo que una página de revisiones necesita de otras tablas, en un número fijo de consultas."""

    def __init__(self, reviews, *, display_names=False):
        self.display_names = display_names
        # Primer envío de cada revisión: un parto guardado o una captura todavía en revisión.
        births = Parto.objects.select_related('created_by', 'responsible').in_bulk(
            {review.first_birth_id for review in reviews if review.first_birth_id})
        self.births = births
        self.reviews = BirthReview.objects.select_related('created_by').in_bulk(
            {review.first_review_id for review in reviews if review.first_review_id})
        self.children = defaultdict(list)
        children = list(CriaParto.objects.filter(birth_id__in=births).exclude(animal__registry_status='ANNULLED')
                        .select_related('animal').order_by('created_at', 'pk'))
        for child in children:
            self.children[child.birth_id].append(child)
        animals = [child.animal_id for child in children]
        self.folios, self.weights, self.evidence = {}, {}, defaultdict(set)
        ranches = {birth.ranch_id for birth in births.values()}
        for folio in FolioEstancia.objects.filter(
                ranch_id__in=ranches, estancia__animal_id__in=animals,
        ).exclude(status='ANNULLED').select_related('estancia').order_by('valid_from', 'pk'):
            self.folios.setdefault((folio.estancia.animal_id, folio.ranch_id), folio.folio)
        for weight in Medicion.objects.filter(animal_id__in=animals, type='WEIGHT', stay__ranch_id__in=ranches,
                effective_date__in={birth.effective_date for birth in births.values()}).select_related('stay').order_by('created_at', 'pk'):
            self.weights.setdefault((weight.animal_id, weight.stay.ranch_id, weight.effective_date), weight.value)
        for birth_id, file_id in EvidenceLink.objects.filter(birth_id__in=births, purpose='BIRTH',
                file__purpose='BIRTH', file__status='AVAILABLE', unlinked_at__isnull=True,
                ranch_id=F('birth__ranch_id'), file__ranch_id=F('ranch_id')).values_list('birth_id', 'file_id'):
            self.evidence[birth_id].add(str(file_id))
        # Older uploads can be associated directly with the newborn via the M2M.
        original = {child.animal_id: births[child.birth_id] for child in children}
        for animal_id, ranch_id, file_id in Animal.evidence.through.objects.filter(animal_id__in=animals,
                evidencefile__purpose='BIRTH', evidencefile__status='AVAILABLE', evidencefile__ranch_id__in=ranches,
                evidencefile__links__isnull=True).values_list('animal_id', 'evidencefile__ranch_id', 'evidencefile_id'):
            birth = original[animal_id]
            if birth.ranch_id == ranch_id:
                self.evidence[birth.pk].add(str(file_id))
        # Acuse de cada captura: su operación, su parto admitido y si a este le falta evidencia.
        self.captures = {resource: (operation, received, error) for resource, operation, received, error in Operacion.objects.filter(
            kind='BIRTH_REVIEW', resource_id__in=[review.pk for review in reviews],
        ).values_list('resource_id', 'operation_id', 'received_at', 'safe_error')}
        self.admitted = Parto.objects.in_bulk({review.admitted_birth_id for review in reviews if review.admitted_birth_id})
        from .births import offspring_without_birth_evidence
        with_offspring = set(CriaParto.objects.filter(birth_id__in=self.admitted).values_list('birth_id', flat=True))
        without_evidence = set(offspring_without_birth_evidence(self.admitted).values_list('birth_id', flat=True))
        self.evidence_pending = (set(self.admitted) - with_offspring) | without_evidence

    def first(self, review):
        if review.first_birth_id:
            return self._birth(self.births[review.first_birth_id])
        first = self.reviews[review.first_review_id]
        return {'tipo': 'REVIEW', **base_data(first), **capture_data(first, display_names=self.display_names)}

    def receipt(self, review):
        """Acuse vigente de la captura (ADR-005; DOC-002 §1.6.2, «Acuse»). El recurso es el
        parto admitido, el primer parto si se enlazó como duplicado o, mientras siga en
        revisión, la propia captura conservada. Un rechazo lleva su error de ADR-002."""
        status, resource = review.status, review
        if review.admitted_birth_id:
            resource = self.admitted[review.admitted_birth_id]
            status = 'EVIDENCE_PENDING' if resource.pk in self.evidence_pending else 'CONFIRMED'
        elif review.decision == 'LINK_DUPLICATE' and review.first_birth_id:
            resource = self.births[review.first_birth_id]
        operation_id, received, error = self.captures.get(review.pk, (None, review.created_at, None))
        resource_version = resource.version
        if review.admitted_birth_id:
            resource_version = 1
        elif review.decision == 'LINK_DUPLICATE' and review.first_birth_id:
            resource_version = review.first_version_reviewed
        return {
            'operation_id': operation_id, 'status': status, 'received_at': instant(received),
            'resource_id': resource.pk, 'resource_version': resource_version,
            **({'error': {key: value for key, value in (error or DUPLICATE_ERROR).items() if key != 'http_status'}}
               if status == 'REJECTED' else {}),
        }

    def _birth(self, birth):
        children = self.children[birth.pk]
        offspring = []
        for child in children:
            offspring.append({
                'animal_id': child.animal_id, 'client_ref': child.client_ref,
                'folio': self.folios.get((child.animal_id, birth.ranch_id)),
                'sexo': 'UNDETERMINED' if child.animal.sex == 'UNKNOWN' else child.animal.sex,
                'condicion_nacimiento': child.birth_condition,
                'raza_codigo': child.animal.breed_code, 'color_codigo': child.animal.color_code,
                # Solo el peso del día del parto es peso al nacimiento.
                'peso_nacimiento_kg': self.weights.get((child.animal_id, birth.ranch_id, birth.effective_date)),
            })
        return {
            'tipo': 'BIRTH', **base_data(birth), 'status': birth.status,
            'actor_id': birth.created_by.public_id if birth.created_by_id else None,
            **({
                'actor_name': birth.created_by.nombre if birth.created_by_id else None,
                'responsible_name': birth.responsible.nombre,
            } if self.display_names else {}),
            'fecha_efectiva': birth.effective_date, 'instante_efectivo': instant(birth.effective_time),
            'registration_kind': birth.registration_kind, 'captured_at': instant(birth.captured_at),
            'gestacion_id': birth.pregnancy_id, 'responsable_id': birth.responsible.public_id,
            'evidence_ids': sorted(self.evidence[birth.pk]),
            'crias': offspring,
        }


def reviews_data(reviews, *, display_names=False):
    """Cada posible duplicado con lo que RF-19 pide ver: propuesta, original, evidencia y tiempos."""
    reviews = list(reviews)
    page = _Page(reviews, display_names=display_names)
    return [json_data({
        **base_data(review), 'ranch_id': review.ranch_id, 'madre_id': review.mother_id,
        'status': PUBLIC_STATUS[review.decision], 'coincidencia': review.match_basis,
        'captura': capture_data(review, page.receipt(review), display_names=display_names),
        'primer_envio': page.first(review),
        'resolucion': None if not review.decision else {
            'decision': review.decision, 'motivo': review.resolution_reason,
            'resolved_by': review.resolved_by.public_id, 'resolved_at': instant(review.resolved_at),
            **({'resolved_by_name': review.resolved_by.nombre} if display_names else {}),
            'first_resource_version': review.first_version_reviewed,
        },
    }) for review in reviews]


# --- Acuse de la captura -----------------------------------------------------------------


def _capture_body(review):
    """Lo que la ruta de partos responde por la captura mientras no tiene un parto propio."""
    body = {'id': str(review.pk), 'version': review.version, 'status': review.status, 'motivo_revision': review.reason}
    if review.decision == 'LINK_DUPLICATE':
        body.update(decision=review.decision, parto_id=str(review.first_birth_id) if review.first_birth_id else None)
    return body


def capture_result(operation):
    """Repetición de una captura que quedó en revisión: su resultado de hoy (ADR-005).

    En revisión, 202 con la misma respuesta; admitida, 201 con el parto que se guardó;
    enlazada como duplicado, el rechazo conocido, sin volver a ejecutar nada.
    """
    review = BirthReview.objects.filter(pk=operation.resource_id).first()
    if review is not None and review.status == 'REJECTED':
        if operation.safe_error:
            from .births import DurableBirthError
            raise DurableBirthError(operation)
        raise ValidationError({api_settings.NON_FIELD_ERRORS_KEY: [
            ErrorDetail('Este parto ya estaba registrado; la captura se enlazó al primer envío.', code='unique'),
        ]})
    return operation.response_data, 201 if review is not None and review.status == 'CONFIRMED' else 202


@transaction.atomic
def resolve_institutional(actor, ranch_id, review_id, values, device_id, request_id, *, expected_association_id=None):
    """Finish the independent institutional review after duplicate admission, or
    after withdrawal remits that capture to the current ranch owner."""
    authorize(actor, ranch_id, expected_association_id=expected_association_id)
    fingerprint, replay = operation_replay(actor, 'BIRTH_INSTITUTIONAL_RESOLVE', values, str(review_id))
    ranch = lock_ranch(ranch_id)
    review = BirthReview.objects.select_for_update().filter(pk=review_id, ranch=ranch).first()
    if review is None:
        raise NotFound()
    affiliation = authorize(actor, ranch_id, capturer_id=review.created_by_id,
        expected_association_id=expected_association_id)
    if affiliation is not None and (review.created_at < affiliation.active_from
            or review.reason == 'AFFILIATION_ENDED_OWNER_REVIEW'):
        raise NotFound()
    if replay is not None:
        return replay
    if review.status != 'UNDER_REVIEW' or review.version != values['base_version']:
        if review.version != values['base_version']:
            raise VersionConflict()
        raise StateConflict()
    if review.reason not in ('INSTITUTIONAL_REVIEW', 'AFFILIATION_ENDED_OWNER_REVIEW'):
        raise StateConflict()
    if (review.first_birth_id or review.first_review_id) and review.decision != 'ADMIT_DISTINCT':
        raise StateConflict()  # The duplicate decision must precede institutional admission.
    capture = Operacion.objects.select_for_update().filter(kind='BIRTH_REVIEW', resource_id=review.pk).first()
    if capture is None:
        raise StateConflict()
    before, version_before = _snapshot(review), review.version
    body = None
    if values['decision'] == 'APPROVE':
        body, birth, _ = _admit(review, ranch, device_id, capture, actor)
        review.status, review.admitted_birth, review.institutional_review = 'CONFIRMED', birth, False
        capture.status, capture.safe_error = 'CONFIRMED', None
    else:
        review.status = 'REJECTED'
        capture.status = 'REJECTED'
        capture.safe_error = {'http_status': 409, 'code': 'STATE_CONFLICT',
            'message': ERRORS['STATE_CONFLICT'][1], 'details': []}
    review.version += 1
    review.updated_by = actor
    review.save()
    capture.response_data = body if body is not None else _capture_body(review)
    capture.resource_version = review.version
    capture.save(update_fields=['status', 'safe_error', 'response_data', 'resource_version', 'updated_at'])
    from .births import receipt_for
    result = json_data({'id': review.pk, 'version': review.version, 'status': review.status,
        'decision': values['decision'], 'motivo': values['motivo'], 'receipt': receipt_for(capture)})
    operation = confirm_operation(actor, ranch, 'BIRTH_INSTITUTIONAL_RESOLVE', values, fingerprint, review, result)
    from apps.imports.birth_evidence import settle_birth_review
    settle_birth_review(review, actor, operation, request_id, values['motivo'])
    ContextoAuditoria(ambito=ambito_rancho(ranch), actor=actor, accion='RESOLVE', motivo=values['motivo'],
        operacion=operation, request_id=request_id, resolution_id=review.pk).registrar(
            review, antes=before, despues=_snapshot(review), version_antes=version_before, version_despues=review.version)
    return result


# --- Resolución --------------------------------------------------------------------------


def _admit(review, ranch, device_id, capture, authority):
    """Guarda como parto la captura conservada, con su autor y por el mismo paso que la ruta."""
    from .births import capture_evidence, register_birth, validate_mother
    from .serializers import BirthInput
    _advisory_lock('parentage-graph', 'global')
    mother = Animal.objects.select_for_update().get(pk=review.mother_id)
    # Operación propia del alta: la de la captura ya guarda su recepción y su acuse.
    parsed = BirthInput(data={**review.payload, 'operation_id': str(uuid4())})
    try:
        parsed.is_valid(raise_exception=True)
        values = parsed.validated_data
        # Las mismas comprobaciones que al capturar, hechas hoy (ADR-004).
        validate_mother(ranch, mother, values['fecha_efectiva'])
        resolve_person = require_responsible
        if capture is not None and capture.reviewed_capture_at is not None:
            from apps.synchronization.reviews import historical_responsible
            resolve_person = historical_responsible(capture, capture.reviewed_capture_at)
        responsible = resolve_person(ranch.pk, values['responsable_id'])
        files = capture_evidence(review.created_by, ranch.pk, values.get('evidence_ids', []), review_id=review.pk)
        # La reserva, si la hubo, se consumió al recibir la captura. El dispositivo es el de
        # quien admite: la operación del alta nace en esta petición.
        captured_at = review.captured_at
        if captured_at is None and capture is not None:
            captured_at = capture.reviewed_capture_at or capture.capture_contrastada_at
            if captured_at is None and capture.offline_authorization_id is None:
                captured_at = review.created_at
        return register_birth(review.created_by, ranch, mother, values, device_id, responsible, files,
                            operation_id=values['operation_id'], resolve_responsible=resolve_person, authority=authority,
                            captured_at=captured_at, historical_review=review.institutional_review)
    except ValidationError as exc:
        # La captura ya no puede guardarse tal como se recibió (catálogo, responsable,
        # evidencia o estancia de la madre). Los campos son de la captura, no de esta petición.
        raise StateConflict() from exc


def _snapshot(review):
    return {
        'status': review.status, 'reason': review.reason, 'decision': review.decision,
        'first_version_reviewed': review.first_version_reviewed, 'admitted_birth': review.admitted_birth_id,
        'resolved_by': review.resolved_by.public_id if review.resolved_by_id else None,
    }


@transaction.atomic
def resolve(actor, ranch_id, review_id, values, device_id, request_id, *, expected_association_id=None):
    """Decide un posible duplicado. Devuelve la revisión resuelta, con el acuse vigente de la captura."""
    authorize(actor, ranch_id, expected_association_id=expected_association_id)
    fingerprint, replay = operation_replay(actor, RESOLVE_KIND, values, str(review_id))
    ranch = lock_ranch(ranch_id)
    review = BirthReview.objects.select_for_update().filter(SUSPECTED, pk=review_id, ranch=ranch).first()
    # ADR-004: la autoridad se comprueba con el rancho bloqueado, también antes de repetir un
    # resultado (ADR-005), y aquí ya se sabe quién hizo la captura.
    affiliation = authorize(actor, ranch_id, capturer_id=review.created_by_id if review is not None else None,
        expected_association_id=expected_association_id)
    if review is None or (affiliation is not None and review.created_at < affiliation.active_from):
        raise NotFound()
    if replay is not None:
        return replay
    if review.decision:
        raise StateConflict()  # Una resolución no se reabre.
    if review.version != values['base_version']:
        raise VersionConflict()
    first_model = Parto if review.first_birth_id else BirthReview
    first = first_model.objects.select_for_update().get(pk=review.first_birth_id or review.first_review_id)
    if first.version != values['first_resource_version']:
        raise VersionConflict()
    capture = Operacion.objects.select_for_update().filter(
        kind='BIRTH_REVIEW', resource_id=review.pk, author_id=review.created_by_id).first()

    before, before_version = _snapshot(review), review.version
    body = None
    if values['decision'] == 'LINK_DUPLICATE':
        review.status = 'REJECTED'
    elif review.institutional_review:
        # Distinta, pero la asociación todavía debe revisar la excepción de 3.2/3.3: una
        # decisión sobre duplicidad no la aprueba.
        review.reason = 'INSTITUTIONAL_REVIEW'
    else:
        body, birth, _ = _admit(review, ranch, device_id, capture, actor)
        review.status, review.admitted_birth = 'CONFIRMED', birth
    review.decision = values['decision']
    review.resolution_reason = values['motivo']
    review.resolved_by, review.resolved_at = actor, timezone.now()
    review.first_version_reviewed = first.version
    review.version += 1
    review.updated_by = actor
    review.save()

    if capture is not None:
        # El resultado guardado de la captura cambia en la misma transacción que la decisión
        # (ADR-005). `Operacion.status` no tiene «en revisión» ni «evidencia pendiente»: una
        # captura recibida para revisión ya se guardaba como CONFIRMED y así sigue, salvo
        # el rechazo. El estado del acuse se lee de la revisión (`_Page.receipt`).
        if review.status == 'REJECTED':
            capture.status, capture.safe_error = 'REJECTED', {**DUPLICATE_ERROR, 'http_status': 400}
        elif review.status == 'CONFIRMED':
            capture.status, capture.safe_error = 'CONFIRMED', None
        capture.response_data = body if body is not None else _capture_body(review)
        capture.resource_version = review.version
        capture.save(update_fields=['status', 'safe_error', 'response_data', 'resource_version', 'updated_at'])

    result = reviews_data([review])[0]
    operation = confirm_operation(actor, ranch, RESOLVE_KIND, values, fingerprint, review, result)
    from apps.imports.birth_evidence import settle_birth_review
    settle_birth_review(review, actor, operation, request_id, values['motivo'])
    ContextoAuditoria(
        ambito=ambito_rancho(ranch), actor=actor, accion='RESOLVE', motivo=values['motivo'],
        operacion=operation, request_id=request_id, resolution_id=review.pk,
    ).registrar(review, antes=before, despues=_snapshot(review), version_antes=before_version, version_despues=review.version)
    return result
