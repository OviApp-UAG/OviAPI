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
from django.db.models import Q
from django.utils import timezone
from rest_framework.exceptions import ErrorDetail, NotAuthenticated, NotFound, PermissionDenied, ValidationError
from rest_framework.settings import api_settings

from apps.accounts.access_policy import PermissionCode, evaluate_access
from apps.accounts.credentials import DatabaseAccreditationReader
from apps.accounts.sensitive_action_policy import Scope, ScopeKind
from apps.accounts.serializers import instant
from apps.accounts.services import _advisory_lock
from apps.animals.models import Animal, FolioEstancia, Medicion
from apps.associations.models import Afiliacion
from apps.auditing.services import ContextoAuditoria, ambito_rancho
from apps.core.domain import evidence_for, json_data, require_responsible
from apps.core.exceptions import ERRORS, ISSUES, StateConflict, VersionConflict
from apps.ranches.services import (
    CURRENT_AFFILIATIONS, base_data, confirm_operation, lock_ranch, operation_replay, require_ranch_access,
)
from apps.synchronization.models import Operacion

from .models import CriaParto, Parto
from .reservation_models import BirthReview

RESOLVE_KIND = 'BIRTH_DUPLICATE_RESOLVE'
#: Estado público de la revisión de duplicado, según su decisión.
PUBLIC_STATUS = {'': 'UNDER_REVIEW', 'LINK_DUPLICATE': 'LINKED_DUPLICATE', 'ADMIT_DISTINCT': 'ADMITTED_DISTINCT'}
DECISION_OF = {status: decision for decision, status in PUBLIC_STATUS.items()}
SUSPECTED = Q(first_birth__isnull=False) | Q(first_review__isnull=False)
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
        if birth is not None:
            return birth, None, basis
    for basis, candidates in (('PREGNANCY', by_pregnancy), ('MOTHER_DATE', by_date)):
        if candidates is None:
            continue
        review = candidates[1].first()
        if review is not None:
            return None, review, basis
    return None, None, ''


# --- Autoridad ---------------------------------------------------------------------------


def authorize(actor, ranch_id, *, capturer_id=None, section='BIRTHS'):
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
    if not Afiliacion.objects.filter(ranch_id=ranch_id).filter(q_viva(timezone.now())).exists():
        require_ranch_access(actor, ranch_id, PermissionCode.ANIMAL_EDIT_DIRECT, owner=True)
        return
    decision = evaluate_access(
        actor, Scope(ScopeKind.RANCH, ranch_id), PermissionCode.CORRECTION_RESOLVE, section=section,
        requester_id=capturer_id, accreditation_reader=DatabaseAccreditationReader(),
    )
    if not decision.allowed:
        if decision.http_status == 404:
            raise NotFound()
        if decision.http_status == 401:
            raise NotAuthenticated()
        raise PermissionDenied()


# --- Lectura -----------------------------------------------------------------------------


def suspected_reviews(ranch_id):
    return BirthReview.objects.filter(SUSPECTED, ranch_id=ranch_id).select_related('created_by', 'resolved_by')


def _instant_of(day, value):
    """El instante del parto que se capturó, para compararlo con el del primer envío."""
    try:
        return instant(datetime.combine(datetime.fromisoformat(day).date(), time.fromisoformat(value)))
    except (TypeError, ValueError):
        return None


def _capture_data(review, receipt=None):
    payload = review.payload if isinstance(review.payload, dict) else {}
    return {
        **({'receipt': receipt} if receipt is not None else {}),
        'status': review.status, 'motivo_revision': review.reason,
        'revision_institucional': review.institutional_review,
        'actor_id': review.created_by.public_id if review.created_by_id else None,
        'fecha_efectiva': payload.get('fecha_efectiva'),
        'instante_efectivo': _instant_of(payload.get('fecha_efectiva'), payload.get('hora_efectiva')),
        'gestacion_id': payload.get('gestacion_id'), 'responsable_id': payload.get('responsable_id'),
        'evidence_ids': list(payload.get('evidence_ids') or []),
        'parto_id': review.admitted_birth_id,
        'crias': [{field: child.get(field) for field in OFFSPRING_FIELDS}
                  for child in payload.get('crias') or [] if isinstance(child, dict)],
    }


class _Page:
    """Lo que una página de revisiones necesita de otras tablas, en un número fijo de consultas."""

    def __init__(self, reviews):
        # Primer envío de cada revisión: un parto guardado o una captura todavía en revisión.
        births = Parto.objects.select_related('created_by', 'responsible').in_bulk(
            {review.first_birth_id for review in reviews if review.first_birth_id})
        self.births = births
        self.reviews = BirthReview.objects.select_related('created_by').in_bulk(
            {review.first_review_id for review in reviews if review.first_review_id})
        self.children = defaultdict(list)
        children = list(CriaParto.objects.filter(birth_id__in=births).select_related('animal').order_by('created_at', 'pk'))
        for child in children:
            self.children[child.birth_id].append(child)
        animals = [child.animal_id for child in children]
        self.folios, self.weights, self.evidence = {}, {}, defaultdict(set)
        ranches = {birth.ranch_id for birth in births.values()}
        for folio in FolioEstancia.objects.filter(
                ranch_id__in=ranches, estancia__animal_id__in=animals,
        ).exclude(status='ANNULLED').select_related('estancia').order_by('valid_from', 'pk'):
            self.folios.setdefault(folio.estancia.animal_id, folio.folio)
        for weight in Medicion.objects.filter(animal_id__in=animals, type='WEIGHT').order_by('effective_date', 'created_at', 'pk'):
            self.weights.setdefault(weight.animal_id, weight)
        for animal_id, file_id in Animal.evidence.through.objects.filter(animal_id__in=animals).values_list('animal_id', 'evidencefile_id'):
            self.evidence[animal_id].add(str(file_id))
        # Acuse de cada captura: su operación, su parto admitido y si a este le falta evidencia.
        self.captures = {resource: (operation, received) for resource, operation, received in Operacion.objects.filter(
            kind='BIRTH_REVIEW', resource_id__in=[review.pk for review in reviews],
        ).values_list('resource_id', 'operation_id', 'received_at')}
        self.admitted = Parto.objects.in_bulk({review.admitted_birth_id for review in reviews if review.admitted_birth_id})
        offspring = CriaParto.objects.filter(birth_id__in=self.admitted)
        with_offspring = set(offspring.values_list('birth_id', flat=True))
        without_evidence = set(offspring.exclude(animal__evidence__purpose='BIRTH').values_list('birth_id', flat=True))
        self.evidence_pending = (set(self.admitted) - with_offspring) | without_evidence

    def first(self, review):
        if review.first_birth_id:
            return self._birth(self.births[review.first_birth_id])
        first = self.reviews[review.first_review_id]
        return {'tipo': 'REVIEW', **base_data(first), **_capture_data(first)}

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
        operation_id, received = self.captures.get(review.pk, (None, review.created_at))
        return {
            'operation_id': operation_id, 'status': status, 'received_at': instant(received),
            'resource_id': resource.pk, 'resource_version': resource.version,
            **({'error': DUPLICATE_ERROR} if status == 'REJECTED' else {}),
        }

    def _birth(self, birth):
        children = self.children[birth.pk]
        offspring = []
        for child in children:
            weight = self.weights.get(child.animal_id)
            offspring.append({
                'animal_id': child.animal_id, 'client_ref': child.client_ref, 'folio': self.folios.get(child.animal_id),
                'sexo': 'UNDETERMINED' if child.animal.sex == 'UNKNOWN' else child.animal.sex,
                'condicion_nacimiento': child.birth_condition,
                'raza_codigo': child.animal.breed_code, 'color_codigo': child.animal.color_code,
                # Solo el peso del día del parto es peso al nacimiento.
                'peso_nacimiento_kg': weight.value if weight is not None and weight.effective_date == birth.effective_date else None,
            })
        return {
            'tipo': 'BIRTH', **base_data(birth), 'status': birth.status,
            'actor_id': birth.created_by.public_id if birth.created_by_id else None,
            'fecha_efectiva': birth.effective_date, 'instante_efectivo': instant(birth.effective_time),
            'gestacion_id': birth.pregnancy_id, 'responsable_id': birth.responsible.public_id,
            'evidence_ids': sorted(set().union(*(self.evidence[child.animal_id] for child in children))),
            'crias': offspring,
        }


def reviews_data(reviews):
    """Cada posible duplicado con lo que RF-19 pide ver: propuesta, original, evidencia y tiempos."""
    reviews = list(reviews)
    page = _Page(reviews)
    return [json_data({
        **base_data(review), 'ranch_id': review.ranch_id, 'madre_id': review.mother_id,
        'status': PUBLIC_STATUS[review.decision], 'coincidencia': review.match_basis,
        'captura': _capture_data(review, page.receipt(review)),
        'primer_envio': page.first(review),
        'resolucion': None if not review.decision else {
            'decision': review.decision, 'motivo': review.resolution_reason,
            'resolved_by': review.resolved_by.public_id, 'resolved_at': instant(review.resolved_at),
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
def resolve_institutional(actor, ranch_id, review_id, values, device_id, request_id):
    """Finish the independent institutional review after duplicate admission, or
    after withdrawal remits that capture to the current ranch owner."""
    authorize(actor, ranch_id)
    fingerprint, replay = operation_replay(actor, 'BIRTH_INSTITUTIONAL_RESOLVE', values, str(review_id))
    ranch = lock_ranch(ranch_id)
    review = BirthReview.objects.select_for_update().filter(pk=review_id, ranch=ranch).first()
    if review is None:
        raise NotFound()
    authorize(actor, ranch_id, capturer_id=review.created_by_id)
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
        body, birth, _ = _admit(review, ranch, device_id)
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
    ContextoAuditoria(ambito=ambito_rancho(ranch), actor=actor, accion='RESOLVE', motivo=values['motivo'],
        operacion=operation, request_id=request_id, resolution_id=review.pk).registrar(
            review, antes=before, despues=_snapshot(review), version_antes=version_before, version_despues=review.version)
    return result


# --- Resolución --------------------------------------------------------------------------


def _admit(review, ranch, device_id):
    """Guarda como parto la captura conservada, con su autor y por el mismo paso que la ruta."""
    from .births import register_birth
    from .serializers import BirthInput
    _advisory_lock('parentage-graph', 'global')
    mother = Animal.objects.select_for_update().get(pk=review.mother_id)
    # Operación propia del alta: la de la captura ya guarda su recepción y su acuse.
    parsed = BirthInput(data={**review.payload, 'operation_id': str(uuid4())})
    try:
        parsed.is_valid(raise_exception=True)
        values = parsed.validated_data
        # Las mismas comprobaciones que al capturar, hechas hoy (ADR-004).
        responsible = require_responsible(ranch.pk, values['responsable_id'])
        files = evidence_for(ranch.pk, values.get('evidence_ids', []), ['BIRTH'])
        # La reserva, si la hubo, se consumió al recibir la captura. El dispositivo es el de
        # quien admite: la operación del alta nace en esta petición.
        return register_birth(review.created_by, ranch, mother, values, device_id, responsible, files,
                              operation_id=values['operation_id'])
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
def resolve(actor, ranch_id, review_id, values, device_id, request_id):
    """Decide un posible duplicado. Devuelve la revisión resuelta, con el acuse vigente de la captura."""
    authorize(actor, ranch_id)
    fingerprint, replay = operation_replay(actor, RESOLVE_KIND, values, str(review_id))
    ranch = lock_ranch(ranch_id)
    review = BirthReview.objects.select_for_update().filter(SUSPECTED, pk=review_id, ranch=ranch).first()
    # ADR-004: la autoridad se comprueba con el rancho bloqueado, también antes de repetir un
    # resultado (ADR-005), y aquí ya se sabe quién hizo la captura.
    authorize(actor, ranch_id, capturer_id=review.created_by_id if review is not None else None)
    if replay is not None:
        return replay
    if review is None:
        raise NotFound()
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
        body, birth, _ = _admit(review, ranch, device_id)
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
        capture.response_data = body if body is not None else _capture_body(review)
        capture.resource_version = review.version
        capture.save(update_fields=['status', 'safe_error', 'response_data', 'resource_version', 'updated_at'])

    result = reviews_data([review])[0]
    operation = confirm_operation(actor, ranch, RESOLVE_KIND, values, fingerprint, review, result)
    ContextoAuditoria(
        ambito=ambito_rancho(ranch), actor=actor, accion='RESOLVE', motivo=values['motivo'],
        operacion=operation, request_id=request_id, resolution_id=review.pk,
    ).registrar(review, antes=before, despues=_snapshot(review), version_antes=before_version, version_despues=review.version)
    return result
