"""Parto y crías por la ruta del producto: una transacción y un resultado durable (API-021)."""
from zoneinfo import ZoneInfo
from django.db import transaction
from django.db.models import Exists, OuterRef
from django.utils import timezone
from rest_framework.exceptions import APIException, ValidationError
from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import instant
from apps.accounts.services import _advisory_lock
from apps.animals.completion import UNKNOWN_CATALOG_CODES
from apps.animals.models import EstanciaAnimal, Faltante
from apps.core.domain import (
    actor_stay, metadata, json_data, ranch_today, require_access, require_responsible, evidence_for,
)
from apps.core.exceptions import IdempotencyConflict, StateConflict
from apps.ranches.services import lock_ranch, confirm_operation, audit_snapshot, base_data
from apps.synchronization.models import Operacion
from apps.synchronization.services import fingerprint_payload
from apps.synchronization.validation import monthly_cutoff_for
from apps.associations.models import Afiliacion
from apps.reproduction.models import CriaParto, Gestacion, Parto
from .services import create_birth_atomic, BirthDomainError
from .reservation_models import BirthReview
from .pregnancies import events_match

# Tipos de operación que produce esta ruta. Una identidad ya usada por otro tipo de operación
# no se puede reutilizar para un parto.
BIRTH_KINDS = {'BIRTH_CREATE': 201, 'BIRTH_REVIEW': 202}
# Nombres con los que el servicio de API-002 reconoce el faltante de peso. Lo guarda como
# `birth_weight`; hacia afuera siempre sale con su nombre público (ADR-008).
WEIGHT_FIELDS = {'birth_weight', 'birth_weight_kg', 'peso_nacimiento_kg', 'peso'}
PUBLIC_MISSING_FIELD = {'birth_weight': 'peso_nacimiento_kg'}
# Los datos de la ficha que una cría puede declarar como faltantes, y cuándo de verdad faltan.
# El de peso lo guarda el servicio; los demás, esta ruta.
DECLARABLE_MISSING = {
    'peso_nacimiento_kg': lambda child, files: (
        child['condicion_nacimiento'] == 'LIVE' and child.get('peso_nacimiento_kg') is None),
    'evidence_ids': lambda child, files: not files,
    'sexo': lambda child, files: child['sexo'] == 'UNDETERMINED',
    'padre': lambda child, files: child['padre']['tipo'] in ('UNKNOWN', 'PRESUMED'),
    'raza_codigo': lambda child, files: child['raza_codigo'] in UNKNOWN_CATALOG_CODES['raza_codigo'],
    'color_codigo': lambda child, files: child['color_codigo'] in UNKNOWN_CATALOG_CODES['color_codigo'],
}


def offspring_without_birth_evidence(birth_ids):
    from apps.animals.models import Animal
    from apps.storage.models import EvidenceLink
    linked = EvidenceLink.objects.filter(birth_id=OuterRef('birth_id'), ranch_id=OuterRef('birth__ranch_id'),
        file__ranch_id=OuterRef('birth__ranch_id'), purpose='BIRTH', file__purpose='BIRTH',
        file__status='AVAILABLE', unlinked_at__isnull=True)
    available = Animal.evidence.through.objects.filter(
        animal_id=OuterRef('animal_id'), evidencefile__purpose='BIRTH', evidencefile__status='AVAILABLE',
        evidencefile__ranch_id=OuterRef('birth__ranch_id'), evidencefile__links__isnull=True)
    return CriaParto.objects.filter(birth_id__in=birth_ids).exclude(animal__registry_status='ANNULLED').filter(
        ~Exists(linked), ~Exists(available))


def capture_evidence(actor, ranch_id, file_ids, *, import_unit_id=None, review_id=None):
    files = evidence_for(ranch_id, file_ids, ['BIRTH'])
    if any(file.uploader_id != actor.pk for file in files):
        raise ValidationError({'evidence_ids': 'La evidencia no pertenece a la captura autorizada.'})
    if files:
        from apps.imports.models import ImportBirthEvidence

        staged = ImportBirthEvidence.objects.filter(file_id__in=file_ids)
        authorized = staged.filter(unit__simulation__ranch_id=ranch_id, unit__simulation__actor=actor)
        if import_unit_id is not None:
            authorized = authorized.filter(unit_id=import_unit_id, unit__status='VALID', unit__result_resource_id__isnull=True)
        elif review_id is not None:
            authorized = authorized.filter(unit__status='NEEDS_REVIEW', unit__result_resource_id=review_id)
        else:
            authorized = authorized.none()
        if staged.exclude(pk__in=authorized.values('pk')).exists():
            raise ValidationError({'evidence_ids': 'La evidencia está asignada a otra captura.'})
    return files


def receipt_for(operation):
    """Acuse de ADR-005: la base común, sin el expediente.

    Identidad, recepción, recurso y versión son los que quedaron guardados con la operación.
    El estado dice cómo está hoy esa entrega: en revisión, confirmada o confirmada con la
    evidencia del parto todavía pendiente (alguna de sus crías no tiene evidencia de parto).
    """
    status = operation.status
    resource_id, resource_version = operation.resource_id, operation.resource_version
    birth_id = None
    if operation.kind == 'BIRTH_REVIEW':
        review = BirthReview.objects.filter(pk=operation.resource_id).first()
        status = review.status if review else 'UNDER_REVIEW'
        if review and review.admitted_birth_id:
            birth_id = resource_id = review.admitted_birth_id
            resource_version = (operation.response_data or {}).get('version', 1)
        elif review and review.decision == 'LINK_DUPLICATE' and review.first_birth_id:
            resource_id, resource_version = review.first_birth_id, review.first_version_reviewed
    elif status in ('CONFIRMED', 'EVIDENCE_PENDING'):
        birth_id = resource_id
    if birth_id is not None:
        status = 'EVIDENCE_PENDING' if offspring_without_birth_evidence([birth_id]).exists() else 'CONFIRMED'
    return {
        'operation_id': str(operation.operation_id), 'status': status,
        'received_at': instant(operation.received_at),
        'resource_id': str(resource_id) if resource_id else None,
        'resource_version': resource_version,
        **({'error': {key: value for key, value in operation.safe_error.items() if key != 'http_status'}}
           if operation.safe_error else {}),
    }


def _visible(actor, ranch_id, body):
    """Lo que el actor puede ver hoy del resultado guardado.

    ADR-005: un resultado histórico no es permiso para leer datos ya retirados. Solo quita
    campos; nunca cambia un valor. Vale igual para la primera respuesta y para cada repetición.
    """
    if 'crias' not in body:
        return body
    from apps.animals.projections import detail_visibility, permitted_detail
    try:
        require_access(actor, ranch_id, PermissionCode.ANIMAL_READ, section='IDENTIFICATION')
    except APIException as exc:
        if exc.status_code not in (403, 404):
            raise
        # Sin lectura de fichas quedan el parto, sus conteos y las identidades de sus crías.
        return {key: value for key, value in body.items() if key != 'crias'}
    visibility = detail_visibility(actor, ranch_id)
    return {**body, 'crias': [permitted_detail(actor, ranch_id, child, visibility) for child in body['crias']]}


def _replay(actor, previous, ranch, fingerprint, values):
    """Mismo `operation_id`: devuelve el resultado guardado sin volver a ejecutar ni a validar."""
    if previous.kind not in BIRTH_KINDS or previous.ranch_id != ranch.pk or previous.response_data is None:
        raise IdempotencyConflict()
    if previous.normalized_fingerprint != fingerprint:
        from apps.synchronization.idempotency import matches_sync_operation
        if not matches_sync_operation(previous, {
                'operation_id': values['operation_id'], 'ranch_id': ranch.pk, 'kind': 'BIRTH_CREATE',
                'base_version': None, 'resource_id': values['madre_id'],
                'payload': json_data({key: value for key, value in values.items() if key != 'operation_id'}),
        }):
            raise IdempotencyConflict()
    if previous.status in ('REJECTED', 'CONFLICT'):
        raise DurableBirthError(previous)
    if previous.kind == 'BIRTH_REVIEW':
        from .duplicates import capture_result
        body, status = capture_result(previous)
        return _visible(actor, ranch.pk, body), status, receipt_for(previous)
    return _visible(actor, ranch.pk, previous.response_data), BIRTH_KINDS[previous.kind], receipt_for(previous)


def _missing_data(animal, declared):
    positions = {'peso_nacimiento_kg' if item['field'] in WEIGHT_FIELDS else item['field']: index
                 for index, item in enumerate(declared)}
    rows = animal.faltantes.select_related('responsable').order_by('recorded_at', 'pk')
    rows = sorted(rows, key=lambda item: positions.get(PUBLIC_MISSING_FIELD.get(item.field, item.field), len(positions)))
    return [{
        'field': PUBLIC_MISSING_FIELD.get(item.field, item.field), 'motivo': item.motivo,
        'responsable_id': str(item.responsable.public_id),
        'status': item.status, 'recorded_at': instant(item.recorded_at),
        'resolved_at': instant(item.resolved_at), 'resolution_reason': item.resolution_reason or None,
    } for item in rows]


def birth_data(actor, ranch, birth, values):
    """Resultado completo del alta, como queda guardado con la operación; `_visible` decide qué
    parte se entrega. Los conteos salen de las fichas guardadas, no de un contador."""
    from apps.animals.projections import animal_data
    order = {str(child['client_ref']): index for index, child in enumerate(values['crias'])}
    children = sorted(birth.crias.select_related('animal'), key=lambda child: order[str(child.client_ref)])
    stays = {stay.animal_id: stay for stay in EstanciaAnimal.objects.select_related('animal', 'ranch').filter(
        ranch=ranch, animal_id__in=[child.animal_id for child in children])}
    cut = ranch_today(ranch)
    offspring = []
    for child in children:
        stay = stays[child.animal_id]
        declared = values['crias'][order[str(child.client_ref)]].get('faltantes', ())
        offspring.append({
            **animal_data(stay, cut),
            'created_at': instant(child.animal.created_at), 'updated_at': instant(child.animal.updated_at),
            'fecha_ingreso': stay.entry_date, 'faltantes': _missing_data(child.animal, declared),
            'evidence_ids': sorted(str(pk) for pk in child.animal.evidence.values_list('pk', flat=True)),
        })
    return json_data({
        **base_data(birth), 'tipo': 'BIRTH', 'status': birth.status,
        'fecha_efectiva': birth.effective_date, 'hora_efectiva': values.get('hora_efectiva'),
        'responsable_id': birth.responsible.public_id, 'actor_id': actor.public_id,
        'madre_id': birth.mother_id, 'gestacion_id': birth.pregnancy_id,
        'registration_kind': birth.registration_kind, 'captured_at': instant(birth.captured_at),
        'motivo_historico': birth.historical_reason or None, 'motivo_sin_gestacion': birth.no_pregnancy_reason or None,
        'nacidos_vivos': sum(child.birth_condition == 'LIVE' for child in children),
        'mortinatos': sum(child.birth_condition == 'STILLBORN' for child in children),
        'crias': offspring,
        'client_refs': [{'client_ref': child.client_ref, 'animal_id': child.animal_id} for child in children],
    })


def validate_mother(ranch, mother, day):
    if mother.sex != 'FEMALE' or day > ranch_today(ranch):
        raise ValidationError({'madre_id': 'La madre o la fecha no corresponde al parto.'})
    if (mother.registry_status in ('ANNULLED', 'UNDER_REVIEW')
            or (mother.birth_date and mother.birth_date > day)
            or CriaParto.objects.filter(animal=mother, birth_condition='STILLBORN').exists()
            or mother.facts.filter(kind='DEATH', annulled=False, effective_date__lte=day).exists()):
        raise StateConflict()


def is_historical(values, captured_at):
    return (not values.get('gestacion_id') or bool(values.get('motivo_historico'))
            or (captured_at is not None and captured_at >= monthly_cutoff_for(values['fecha_efectiva'])))


@transaction.atomic
def _submit(actor, ranch_id, values, device_id, request_id, *, captured_at=None, import_unit_id=None):
    """Devuelve `(data, estado HTTP, acuse)`. Todo lo que escribe se confirma o se revierte junto."""
    _advisory_lock('birth-submit', f'{actor.pk}:{values["operation_id"]}')
    ranch = lock_ranch(ranch_id)
    # ADR-005: antes de repetir un resultado se revisan la cuenta y el permiso de hoy; el resto
    # (madre, responsable, catálogos, reserva) ya se validó cuando la operación se confirmó.
    require_access(actor, ranch_id, PermissionCode.BIRTH_CAPTURE, section='BIRTHS')
    # La huella es del contenido que envió el cliente: no incluye datos que resuelve el servidor.
    normalized = json_data({k: v for k, v in values.items() if k != 'operation_id'})
    fingerprint = fingerprint_payload(normalized)
    previous = Operacion.objects.filter(author=actor, operation_id=values['operation_id']).first()
    if previous is not None:
        if previous.ranch_id != ranch.pk:
            raise IdempotencyConflict()
        # API-028 shares the operation registry with the online route. A historical
        # delivery already received for review must never execute the birth twice.
        if getattr(previous, 'offline_authorization_id', None):
            from apps.synchronization.idempotency import pending_online_replay, delivery_status
            pending = pending_online_replay(previous, 'BIRTH_CREATE', values['madre_id'], values)
            if pending is not None:
                if previous.status in ('REJECTED', 'CONFLICT'):
                    raise DurableBirthError(previous)
                return pending, delivery_status(previous), dict(pending)
        return _replay(actor, previous, ranch, fingerprint, values)
    return process_birth(actor, ranch, values, device_id, request_id, captured_at=captured_at, import_unit_id=import_unit_id)


def process_birth(actor, ranch, values, device_id, request_id, *, authority=None,
                  resolve_responsible=require_responsible, pending_operation=None, captured_at=None, import_unit_id=None):
    """Called inside the authorized, ranch-locked write or historical review transaction."""
    ranch_id = ranch.pk
    normalized = json_data({k: v for k, v in values.items() if k != 'operation_id'})
    _advisory_lock('parentage-graph', 'global')
    stay = actor_stay(authority or actor, ranch_id, values['madre_id'], PermissionCode.BIRTH_CAPTURE, on=values['fecha_efectiva'], lock=True, section='BIRTHS')
    validate_mother(ranch, stay.animal, values['fecha_efectiva'])
    responsible = resolve_responsible(ranch_id, values['responsable_id'])
    files = capture_evidence(actor, ranch_id, values.get('evidence_ids', []), import_unit_id=import_unit_id)
    captured_at = captured_at or timezone.now()
    capture_day = captured_at.astimezone(ZoneInfo(ranch.timezone)).date()
    if values['fecha_efectiva'] > capture_day:
        raise ValidationError({'fecha_efectiva': 'El parto no podía haber ocurrido al capturar.'})
    from apps.associations.services import q_viva
    affiliated = Afiliacion.objects.filter(ranch=ranch).filter(q_viva(timezone.now())).exists()
    from .duplicates import find_first
    first_birth, first_review, basis = find_first(ranch, stay.animal, values['fecha_efectiva'], values.get('gestacion_id'))
    institutional = affiliated and is_historical(values, captured_at)
    reason = 'POSSIBLE_DUPLICATE' if basis else ('INSTITUTIONAL_REVIEW' if institutional else None)
    if reason:
        if values.get('gestacion_id'):
            episode = Gestacion.objects.select_for_update(of=('self',)).select_related('breeding_event', 'diagnosis_event').filter(
                pk=values['gestacion_id'], mother=stay.animal, ranch=ranch).first()
            if not events_match(episode, values['fecha_efectiva']):
                raise ValidationError({'gestacion_id': 'La gestación no corresponde a la madre, el rancho o la fecha.'})
            matching_birth = basis == 'PREGNANCY' and first_birth is not None and episode.status == 'ENDED_BY_BIRTH'
            if episode.status != 'CONFIRMED' and not matching_birth:
                raise StateConflict()
        if values.get('reservation_id'):
            from .reservations import consume_for_birth
            consume_for_birth(actor, ranch_id, stay.animal_id, values['reservation_id'], device_id)
        review = BirthReview.objects.create(**metadata(actor), ranch=ranch, mother=stay.animal, reason=reason, payload=normalized, captured_at=captured_at,
            first_birth=first_birth, first_review=first_review, match_basis=basis, institutional_review=institutional)
        body = {'id': str(review.pk), 'version': review.version, 'status': 'UNDER_REVIEW', 'motivo_revision': reason}
        if pending_operation is None:
            op = confirm_operation(actor, ranch, 'BIRTH_REVIEW', values, fingerprint_payload(normalized), review, body)
        else:
            op = pending_operation
            op.kind, op.resource_id, op.resource_version = 'BIRTH_REVIEW', review.pk, review.version
            op.save(update_fields=['kind', 'resource_id', 'resource_version', 'updated_at'])
        audit_snapshot(review, 'CREATE', actor, ranch, op, request_id, {'status': review.status, 'reason': reason})
        return body, 202, receipt_for(op)
    body, birth, op = register_birth(actor, ranch, stay.animal, values, device_id, responsible, files,
        operation_id=values['operation_id'], reservation_id=values.get('reservation_id'),
        resolve_responsible=resolve_responsible, pending_operation=pending_operation, authority=authority, captured_at=captured_at)
    return _visible(authority or actor, ranch.pk, body), 201, receipt_for(op)


def register_birth(actor, ranch, mother, values, device_id, responsible, files, *, operation_id, reservation_id=None,
                   resolve_responsible=require_responsible, pending_operation=None, authority=None, captured_at=None,
                   historical_review=False):
    """Single atomic admission path for initial capture and authorized review resolution."""
    ranch_id = ranch.pk
    fingerprint = fingerprint_payload(json_data({k: v for k, v in values.items() if k != 'operation_id'}))
    offspring, declared = [], {}
    for index, child in enumerate(values['crias']):
        from apps.animals.registration import check_catalogs
        check_catalogs(child)
        missing, fields = [], set()
        for item in child.get('faltantes', []):
            person = resolve_responsible(ranch_id, item['responsable_id'])
            missing.append({**item, 'responsable_id': person.pk})
            # Un faltante declarado se guarda o se rechaza: no se acepta para después perderlo.
            field = 'peso_nacimiento_kg' if item['field'] in WEIGHT_FIELDS else item['field']
            applies = DECLARABLE_MISSING.get(field)
            if field in fields or applies is None or not applies(child, files):
                raise ValidationError({'crias': {index: {
                    'faltantes': 'El faltante se repite o no corresponde a un dato pendiente de la ficha.'}}})
            fields.add(field)
            if field != 'peso_nacimiento_kg':
                declared.setdefault(str(child['client_ref']), []).append((field, item['motivo'], person))
        offspring.append({'client_ref': str(child['client_ref']), 'folio': child['folio'],
            'sex': child['sexo'], 'breed_code': child['raza_codigo'], 'color_code': child['color_codigo'],
            'birth_condition': child['condicion_nacimiento'], 'birth_weight': child.get('peso_nacimiento_kg'),
            'father': child['padre'], 'faltantes': missing})
    payload = {'effective_date': values['fecha_efectiva'], 'effective_time': values.get('hora_efectiva'),
        'captured_at': captured_at, 'registration_kind': 'HISTORICAL' if historical_review or is_historical(values, captured_at) else 'CURRENT',
        'historical_reason': values.get('motivo_historico', ''), 'no_pregnancy_reason': values.get('motivo_sin_gestacion', ''),
        'pregnancy_id': values.get('gestacion_id'), 'responsible': responsible, 'custodian': ranch.official_owner,
        'offspring': offspring, 'evidence_pending': not bool(files),
        'extra_count_confirmed': values.get('cantidad_extra_confirmada', False),
        'reason': values.get('motivo') or values.get('motivo_sin_gestacion') or values.get('motivo_historico') or ''}
    try:
        birth_id, version, op = create_birth_atomic(author=actor, device_id=device_id, ranch=ranch, mother=mother,
            payload=payload, operation_id=operation_id, reservation_id=reservation_id,
            fingerprint=fingerprint, pending_operation=pending_operation, authority=authority)
    except BirthDomainError as exc:
        from apps.core.exceptions import AnimalFolioConflict, StateConflict
        if exc.code == 'ANIMAL_FOLIO_CONFLICT':
            raise AnimalFolioConflict() from exc
        if exc.code == 'IDEMPOTENCY_CONFLICT':
            raise IdempotencyConflict() from exc
        if exc.code == 'STATE_CONFLICT':
            raise StateConflict() from exc
        from apps.core.domain import domain_error
        domain_error(exc)
    birth = Parto.objects.select_related('responsible').get(pk=birth_id)
    if files:
        from apps.storage.models import EvidenceLink
        EvidenceLink.objects.bulk_create([EvidenceLink(**metadata(actor), file=file, ranch=ranch,
            purpose='BIRTH', birth=birth, linked_at=op.received_at) for file in files])
    for child in birth.crias.select_related('animal'):
        child.animal.evidence.add(*files)
        for field, motive, person in declared.get(str(child.client_ref), []):
            Faltante.objects.create(**metadata(actor), animal=child.animal, field=field, motivo=motive, responsable=person)
    # El resultado se guarda con la operación en esta misma transacción: un reintento lo
    # devuelve tal cual, aunque después cambien el parto, sus crías o el rancho.
    body = birth_data(actor, ranch, birth, values)
    op.response_data = body
    op.save(update_fields=['response_data', 'updated_at'])
    return body, birth, op


class DurableBirthError(APIException):
    """A known rejected outcome, committed separately from the rolled-back birth."""

    def __init__(self, operation):
        self.operation = operation
        from apps.core.exceptions import ERRORS
        self.status_code = operation.safe_error.get('http_status', ERRORS[operation.safe_error['code']][0])
        self.default_code = operation.safe_error['code']
        super().__init__(detail=operation.safe_error['message'], code=self.default_code)


def submit(actor, ranch_id, values, device_id, request_id, *, captured_at=None, import_unit_id=None):
    """Keep known failures durable; unexpected failures still roll back all writes.

    The inner savepoint contains the whole birth. Only after its rollback can an
    authorized, interpretable request consume its identity with a safe rejection.
    """
    rejected = None
    with transaction.atomic():
        _advisory_lock('business-operation', f'{actor.pk}:{values["operation_id"]}')
        ranch = lock_ranch(ranch_id)
        require_access(actor, ranch_id, PermissionCode.BIRTH_CAPTURE, section='BIRTHS')
        try:
            return _submit(actor, ranch_id, values, device_id, request_id,
                           captured_at=captured_at, import_unit_id=import_unit_id)
        except DurableBirthError:
            raise
        except APIException as exc:
            if exc.status_code not in (400, 409) or isinstance(exc, IdempotencyConflict):
                raise
            from apps.core.exceptions import api_exception_handler
            response = api_exception_handler(exc, {'request': None})
            if response is None or 'error' not in response.data:
                raise
            safe = {**response.data['error'], 'http_status': response.status_code}
            fingerprint = fingerprint_payload(json_data({k: v for k, v in values.items() if k != 'operation_id'}))
            # Never replace a previously consumed identity, including an operation
            # from another module. Such a collision is an idempotency conflict.
            if Operacion.objects.filter(author=actor, operation_id=values['operation_id']).exists():
                raise IdempotencyConflict() from exc
            rejected = Operacion.objects.create(
                **metadata(actor), author=actor, ranch=ranch, device_id=device_id,
                operation_id=values['operation_id'], kind='BIRTH_CREATE',
                normalized_fingerprint=fingerprint, received_at=timezone.now(),
                status='CONFLICT' if exc.status_code == 409 else 'REJECTED',
                safe_error=safe, response_data={'error': response.data['error']},
            )
            # The rejected capture has no business resource, but its receipt is
            # itself a durable record and is audited in the same transaction.
            from apps.auditing.services import ContextoAuditoria, ambito_rancho
            ContextoAuditoria(ambito=ambito_rancho(ranch), actor=actor, accion='CREATE',
                operacion=rejected, request_id=request_id).registrar(rejected,
                    antes=None, version_antes=None,
                    despues={'kind': rejected.kind, 'status': rejected.status, 'error_code': safe['code']},
                    version_despues=rejected.version)
    # Raise outside this transaction: the HTTP error must not undo its receipt.
    raise DurableBirthError(rejected)


def birth_payload(ranch, values, responsible, *, evidence_pending, resolve_person, validate_catalogs=True):
    """Compatibility builder for identities written before API-021 (API-028)."""
    offspring = []
    for child in values['crias']:
        if validate_catalogs:
            from apps.animals.registration import check_catalogs
            check_catalogs(child)
        missing = [{**item, 'responsable_id': resolve_person(item['responsable_id']).pk}
                   for item in child.get('faltantes', [])]
        offspring.append({'client_ref': str(child['client_ref']), 'folio': child['folio'],
            'sex': child['sexo'], 'breed_code': child['raza_codigo'], 'color_code': child['color_codigo'],
            'birth_condition': child['condicion_nacimiento'], 'birth_weight': child.get('peso_nacimiento_kg'),
            'father': child['padre'], 'faltantes': missing})
    return {'effective_date': values['fecha_efectiva'], 'effective_time': values.get('hora_efectiva'),
        'pregnancy_id': values.get('gestacion_id'), 'responsible': responsible, 'custodian': ranch.official_owner,
        'offspring': offspring, 'evidence_pending': evidence_pending,
        'extra_count_confirmed': values.get('cantidad_extra_confirmada', False),
        'reason': values.get('motivo') or values.get('motivo_sin_gestacion') or values.get('motivo_historico') or '',
        'request_fields': json_data({k: v for k, v in values.items() if k != 'operation_id'})}
