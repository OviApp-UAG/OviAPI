import logging
import re
import uuid
from copy import deepcopy
from datetime import date, datetime, time
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, transaction
from django.db.models import Q
from django.contrib.auth import get_user_model
from django.core.exceptions import ValidationError as DjangoValidationError
from django.utils import timezone

from apps.auditing.services import MotivoInvalido, ambito_rancho, registrar_auditoria
from apps.synchronization.services import fingerprint_payload
from .pregnancies import episode_suggestions, events_match
from apps.core.models import (
    Animal,
    CriaParto,
    EstanciaAnimal,
    FolioEstancia,
    Medicion,
    Gestacion,
    Operacion,
    Parto,
    IdentificadorAnimal,
    Faltante,
    Ranch,
)


logger = logging.getLogger(__name__)


class BirthDomainError(Exception):
    code = "INVALID_REQUEST"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or []


class ValidationError(BirthDomainError):
    code = "VALIDATION_ERROR"


class FolioConflictError(BirthDomainError):
    code = "ANIMAL_FOLIO_CONFLICT"


class IdempotencyConflictError(BirthDomainError):
    code = "IDEMPOTENCY_CONFLICT"


class StateConflictError(BirthDomainError):
    code = "STATE_CONFLICT"


class IdentifierConflictError(BirthDomainError):
    code = "ALREADY_EXISTS"


class PersistenceError(BirthDomainError):
    code = "INTERNAL_ERROR"


def normalize_folio(value):
    from apps.core.models import normalize_folio as model_normalize_folio

    if not isinstance(value, str):
        raise ValidationError(
            "El folio tiene un formato inválido.",
            [{"field": "folio", "code": "INVALID_FORMAT", "message": "El folio debe ser texto; no se acepta null ni números."}],
        )
    try:
        return model_normalize_folio(value)
    except Exception as exc:
        raise ValidationError(
            "El folio tiene un formato inválido.",
            [{"field": "folio", "code": "INVALID_FORMAT", "message": "Usa de 1 a 20 caracteres alfanuméricos, guion o guion bajo."}],
        ) from exc


def _normalized_birth_payload(payload):
    normalized = deepcopy(payload)
    for child in normalized.get("offspring", []):
        child["folio"] = str(child.get("folio", "")).strip()
        child["folio_normalizado"] = normalize_folio(child["folio"])
    return normalized


def validate_weight_value(value):
    if isinstance(value, bool):
        raise ValidationError("Peso inválido.", [{"field": "value", "code": "INVALID_FORMAT", "message": "El peso no puede ser booleano."}])
    try:
        decimal_value = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        raise ValidationError("Peso inválido.", [{"field": "value", "code": "INVALID_FORMAT", "message": "El peso debe ser un decimal finito."}])
    if not decimal_value.is_finite():
        raise ValidationError("Peso inválido.", [{"field": "value", "code": "INVALID_FORMAT", "message": "El peso debe ser finito."}])
    if decimal_value.as_tuple().exponent < -2:
        raise ValidationError("Peso inválido.", [{"field": "value", "code": "INVALID_PRECISION", "message": "El peso admite máximo dos decimales."}])
    if decimal_value < Decimal("0.01") or decimal_value > Decimal("9999.99"):
        raise ValidationError("Peso fuera de rango.", [{"field": "value", "code": "OUT_OF_RANGE", "message": "El peso debe estar entre 0.01 y 9999.99 kg."}])
    return decimal_value


def _validate_birth_payload(payload):
    effective_time = payload.get("effective_time")
    if effective_time is not None:
        if isinstance(effective_time, bool):
            raise ValidationError("Hora efectiva inválida.", [{"field": "effective_time", "code": "INVALID_FORMAT", "message": "La hora efectiva debe incluir zona horaria."}])
        if isinstance(effective_time, str):
            if not re.fullmatch(r"^(?:[01]\d|2[0-3]):[0-5]\d:[0-5]\d(?:\.\d{1,6})?(?:Z|[+-](?:[01]\d|2[0-3]):[0-5]\d)$", effective_time):
                raise ValidationError("Hora efectiva inválida.", [{"field": "effective_time", "code": "INVALID_FORMAT", "message": "La hora efectiva debe usar HH:MM:SS seguido de Z o ±HH:MM."}])
            try:
                parsed_time = time.fromisoformat(effective_time)
            except (TypeError, ValueError):
                raise ValidationError("Hora efectiva inválida.", [{"field": "effective_time", "code": "INVALID_FORMAT", "message": "La hora efectiva debe usar una hora válida con zona."}])
        elif isinstance(effective_time, time):
            if effective_time.tzinfo is None or effective_time.tzinfo.utcoffset(None) is None:
                raise ValidationError("Hora efectiva inválida.", [{"field": "effective_time", "code": "INVALID_FORMAT", "message": "La hora efectiva debe incluir zona horaria."}])
            parsed_time = effective_time
        else:
            raise ValidationError("Hora efectiva inválida.", [{"field": "effective_time", "code": "INVALID_FORMAT", "message": "La hora efectiva debe ser texto o datetime.time con zona."}])

        try:
            effective_date = date.fromisoformat(str(payload["effective_date"]))
        except (KeyError, TypeError, ValueError):
            raise ValidationError("Fecha efectiva inválida.", [{"field": "effective_date", "code": "INVALID_FORMAT", "message": "Usa una fecha ISO AAAA-MM-DD."}])
        payload["effective_time"] = datetime.combine(effective_date, parsed_time)

    offspring = payload.get("offspring")
    if not isinstance(offspring, list) or not 1 <= len(offspring) <= 1000 or (
        len(offspring) > 10 and (not payload.get('extra_count_confirmed') or not payload.get('reason'))
    ):
        raise ValidationError("La cantidad de crías debe estar entre 1 y 10.", [{"field": "offspring", "code": "OUT_OF_RANGE", "message": "Cantidad fuera del rango permitido."}])

    seen_refs = set()
    seen_folios = set()
    for index, child in enumerate(offspring):
        field = f"offspring[{index}]"
        try:
            client_ref = uuid.UUID(str(child["client_ref"]))
        except (KeyError, TypeError, ValueError, AttributeError):
            raise ValidationError("Cada cría requiere client_ref válido.", [{"field": field + ".client_ref", "code": "INVALID_FORMAT", "message": "client_ref no es un UUID válido."}])
        if client_ref in seen_refs:
            raise ValidationError("client_ref está duplicado.", [{"field": field + ".client_ref", "code": "ALREADY_EXISTS", "message": "La referencia ya aparece en el parto."}])
        seen_refs.add(client_ref)

        folio = normalize_folio(child.get("folio", ""))
        if not 1 <= len(folio) <= 20:
            raise ValidationError("El folio debe tener entre 1 y 20 caracteres.", [{"field": field + ".folio", "code": "OUT_OF_RANGE", "message": "Folio fuera de longitud permitida."}])
        if folio in seen_folios:
            raise ValidationError("El folio está duplicado en el parto.", [{"field": field + ".folio", "code": "ALREADY_EXISTS", "message": "No repitas folios dentro del mismo parto."}])
        seen_folios.add(folio)

        if child.get("birth_condition") not in {"LIVE", "STILLBORN"}:
            raise ValidationError("Condición de nacimiento inválida.", [{"field": field + ".birth_condition", "code": "INVALID_VALUE", "message": "Usa LIVE o STILLBORN."}])

        if child.get("birth_condition") == "LIVE":
            if "birth_weight" not in child or child.get("birth_weight") is None:
                faltantes = child.get("faltantes")
                faltantes = faltantes if isinstance(faltantes, list) else []
                weight_missing = next((item for item in faltantes if isinstance(item, dict) and item.get("field") in {"birth_weight", "birth_weight_kg", "peso_nacimiento_kg", "peso"}), None)
                if weight_missing is None:
                    raise ValidationError(
                        "Peso al nacimiento requerido.",
                        [{"field": field + ".birth_weight", "code": "REQUIRED", "message": f"La cría {index + 1} ({folio}) requiere peso o un faltante declarado válido."}],
                    )
                motivo = weight_missing.get("motivo")
                responsable = weight_missing.get("responsable_id")
                if not isinstance(motivo, str) or not motivo.strip():
                    raise ValidationError("El faltante de peso requiere motivo.", [{"field": field + ".faltantes", "code": "REQUIRED", "message": f"La cría {index + 1} ({folio}) no declara un motivo válido."}])
                if responsable is None:
                    raise ValidationError("El faltante de peso requiere responsable.", [{"field": field + ".faltantes", "code": "REQUIRED", "message": f"La cría {index + 1} ({folio}) no declara un responsable válido."}])
                if isinstance(responsable, bool) or responsable is None or (isinstance(responsable, str) and not responsable.strip()) or not isinstance(responsable, (str, int)):
                    raise ValidationError("El responsable del faltante no es válido.", [{"field": field + ".faltantes.responsable_id", "code": "INVALID_FORMAT", "message": f"La cría {index + 1} ({folio}) tiene un responsable_id inválido."}])
                try:
                    responsable = get_user_model()._meta.pk.to_python(responsable)
                except (TypeError, ValueError, DjangoValidationError):
                    raise ValidationError("El responsable del faltante no es válido.", [{"field": field + ".faltantes.responsable_id", "code": "INVALID_FORMAT", "message": f"La cría {index + 1} ({folio}) tiene un responsable_id inválido."}])
            if "birth_weight" not in child or child.get("birth_weight") is None:
                continue
            try:
                validate_weight_value(child["birth_weight"])
            except ValidationError as exc:
                exc.details = [{
                    "field": field + ".birth_weight",
                    "code": detail.get("code", "INVALID_VALUE"),
                    "message": f"La cría {index + 1} ({folio}, {client_ref}) tiene peso inválido: {detail.get('message')}",
                } for detail in exc.details]
                exc.message = f"Peso inválido en la cría {index + 1} ({folio})."
                raise

    return payload


def _constraint_name(exc):
    cause = exc.__cause__ or exc
    return getattr(getattr(cause, "diag", None), "constraint_name", None)


def _raise_integrity_error(exc):
    constraint = _constraint_name(exc)
    if constraint in {"uniq_folio_normalizado_ranch", "uniq_effective_folio_per_stay", "folio_allowed_characters"}:
        raise FolioConflictError(
            "El folio ya está registrado en este rancho.",
            [{"field": "folio", "code": "ALREADY_EXISTS", "message": "Elige otro folio."}],
        ) from exc
    if constraint in {"birth_pregnancy_scope_fk", "gestacion_mismatch"}:
        raise ValidationError(
            "La gestación no coincide con la madre o el rancho del parto.",
            [{"field": "pregnancy_id", "code": "INVALID_VALUE", "message": "La gestación debe pertenecer a la misma madre y rancho."}],
        )
    if constraint == "uniq_confirmed_birth_per_pregnancy":
        raise StateConflictError(
            "La gestación ya tiene un parto confirmado.",
            [{"field": "pregnancy_id", "code": "INVALID_VALUE", "message": "La gestación ya fue cerrada por un parto."}],
        ) from exc
    if constraint in {"uniq_active_siniiga", "uniq_active_official_identifier", "official_identifier_reservation_guard", "uniq_active_management_identifier_ranch"}:
        raise IdentifierConflictError(
            "El identificador ya está asignado.",
            [{"field": "valor", "code": "ALREADY_EXISTS", "message": "Usa un identificador disponible."}],
        ) from exc
    logger.exception("Error de integridad no clasificado en API-002", exc_info=exc)
    raise PersistenceError("No fue posible confirmar la operación.") from exc

def create_birth_atomic(*, author, device_id, ranch, mother, payload, operation_id, base_version=None, reservation_id=None,
                        fingerprint=None, pending_operation=None, authority=None):
    """Confirma parto, crías, estancias, folios y mediciones como una sola unidad.

    ``fingerprint`` es la huella del contenido que envió el cliente, cuando quien llama ya la
    calculó (API-021). Sin ella se usa la huella de ``payload``; ese ``payload`` puede traer
    datos que resolvió el servidor (responsable, custodio), que cambian sin que cambie la
    captura, así que una ruta del producto debe pasar la suya.
    """
    payload = _normalized_birth_payload(payload)
    _validate_birth_payload(payload)
    if fingerprint is None:
        complete_intent = {
            "payload": payload,
            "mother_id": str(mother.pk),
            "ranch_id": str(ranch.pk),
        }
        if reservation_id is not None:
            complete_intent['reservation_id'] = str(reservation_id)
        fingerprint = fingerprint_payload(complete_intent)

    with transaction.atomic():
        operation, created = Operacion.objects.get_or_create(
            operation_id=operation_id,
            author=author,
            defaults={
                "author": author,
                "device_id": device_id,
                "ranch": ranch,
                "kind": "BIRTH_CREATE",
                "normalized_fingerprint": fingerprint,
                "status": "RECEIVED",
                "received_at": timezone.now(),
                "base_version": base_version,
                "created_by": author,
                "created_by_type": "USER",
                "created_by_rule": "create_birth_atomic",
                "updated_by": author,
            },
        )
        existing = Operacion.objects.select_for_update().get(pk=operation.pk)
        resuming = pending_operation is not None and pending_operation.pk == existing.pk
        if pending_operation is not None and (not resuming or existing.status != 'UNDER_REVIEW'
                or existing.kind != 'BIRTH_CREATE' or existing.ranch_id != ranch.pk
                or existing.resource_id != mother.pk or existing.offline_authorization_id is None):
            raise StateConflictError('La captura no está pendiente de adjudicación.')
        if not created:
            if existing.author_id != author.pk:
                raise IdempotencyConflictError("La operación pertenece a otra cuenta.")
            if not resuming and existing.normalized_fingerprint != fingerprint:
                raise IdempotencyConflictError("La operación fue reutilizada con contenido diferente.", [{"field": None, "code": "ALREADY_EXISTS", "message": "La operación conserva su primer resultado."}])
            if existing.resource_id is not None and not resuming:
                return existing.resource_id, existing.resource_version, existing

        from apps.accounts.services import _advisory_lock
        _advisory_lock('parentage-graph', 'global')
        mother = Animal.objects.select_for_update().select_related().get(pk=mother.pk)
        from apps.animals.identities import canonical_id
        if canonical_id(mother.pk) != mother.pk:
            raise StateConflictError('La madre tiene una identidad canónica consolidada.')

        effective_date = payload.get("effective_date")
        if effective_date is not None:
            try:
                effective_date = date.fromisoformat(str(effective_date))
            except (TypeError, ValueError):
                raise ValidationError("Fecha efectiva inválida.", [{"field": "effective_date", "code": "INVALID_FORMAT", "message": "Usa una fecha ISO AAAA-MM-DD."}])
        else:
            raise ValidationError("La fecha efectiva es obligatoria.", [{"field": "effective_date", "code": "REQUIRED", "message": "Captura la fecha del parto."}])

        belonged = mother.estancias.filter(
            ranch=ranch,
            status__in=["OPEN", "CLOSED"],
            entry_date__lte=effective_date,
        ).filter(Q(exit_date__isnull=True) | Q(exit_date__gte=effective_date)).exists()
        if not belonged:
            raise ValidationError(
                "La madre no pertenecía al rancho en la fecha del parto.",
                [{"field": "mother_id", "code": "INVALID_VALUE", "message": "La madre no tenía una estancia compatible con este rancho en la fecha efectiva."}],
            )

        # La segunda comprobación ocurre después de esperar el lock de la madre.
        existing.refresh_from_db()
        if existing.resource_id is not None and not resuming:
            return existing.resource_id, existing.resource_version, existing

        if reservation_id is not None:
            from .reservations import consume_for_birth
            consume_for_birth(author, ranch.pk, mother.pk, reservation_id, device_id)

        if payload.get("mother_id") not in (None, str(mother.pk)):
            raise ValidationError("La madre no coincide con la operación.", [{"field": "mother_id", "code": "INVALID_VALUE", "message": "Selecciona la madre indicada."}])

        if payload.get("ranch_id") not in (None, str(ranch.pk)):
            raise ValidationError("El rancho no coincide con la operación.", [{"field": "ranch_id", "code": "INVALID_VALUE", "message": "Selecciona el rancho indicado."}])

        pregnancy = None
        pregnancy_id = payload.get("pregnancy_id")
        if pregnancy_id is not None:
            pregnancy = Gestacion.objects.select_for_update(of=('self',)).select_related(
                'breeding_event', 'diagnosis_event').filter(pk=pregnancy_id, mother=mother, ranch=ranch).first()
            if pregnancy is None:
                raise ValidationError(
                    "La gestación no coincide con la madre o el rancho del parto.",
                    [{"field": "pregnancy_id", "code": "INVALID_VALUE", "message": "La gestación debe pertenecer a la misma madre y rancho."}],
                )
            if not events_match(pregnancy, effective_date):
                raise ValidationError("La gestación no corresponde al parto.", [
                    {"field": "pregnancy_id", "code": "INVALID_VALUE", "message": "Revisa el ámbito y la fecha de la gestación."}])
            if pregnancy.status != "CONFIRMED":
                raise StateConflictError(
                    "La gestación no está apta para confirmar un parto.",
                    [{"field": "pregnancy_id", "code": "STATE_CONFLICT", "message": f"La gestación tiene estado {pregnancy.status}; solo CONFIRMED admite parto."}],
                )

        suggested_father = episode_suggestions([pregnancy], ranch.pk)[pregnancy.pk] if pregnancy else None
        for child in payload["offspring"]:
            folio = normalize_folio(child["folio"])
            if FolioEstancia.objects.filter(ranch=ranch, folio_normalizado=folio).exists():
                raise FolioConflictError("El folio ya está registrado en este rancho.", [{"field": "folio", "code": "ALREADY_EXISTS", "message": "Elige otro folio."}])

        try:
            effective_date = payload["effective_date"]
            effective_time = payload.get("effective_time")
            birth = Parto.objects.create(
                mother=mother,
                ranch=ranch,
                effective_date=effective_date,
                effective_time=effective_time,
                responsible=payload.get("responsible", author),
                registration_kind=payload.get("registration_kind", "CURRENT"),
                captured_at=payload.get("captured_at"),
                historical_reason=payload.get("historical_reason", ""),
                no_pregnancy_reason=payload.get("no_pregnancy_reason", ""),
                status="CONFIRMED",
                pregnancy_id=payload.get("pregnancy_id"),
                created_by=author,
                created_by_type="USER",
                created_by_rule="create_birth_atomic",
                updated_by=author,
            )

            for child in payload["offspring"]:
                folio = normalize_folio(child["folio"])
                missing_weight_declared = child.get("birth_condition") == "LIVE" and (child.get("birth_weight") is None)
                sex = child.get("sex")
                if sex not in {"MALE", "FEMALE"}:
                    sex = "UNKNOWN"
                required_complete = (
                    sex in {"MALE", "FEMALE"}
                    and child.get("breed_code") not in {None, "", "UNKNOWN", "NO_IDENTIFICADA"}
                    and child.get("color_code") not in {None, "", "UNKNOWN", "NO_IDENTIFICADO"}
                    and child.get("birth_condition") in {"LIVE", "STILLBORN"}
                    and (child.get("birth_condition") == "STILLBORN" or child.get("birth_weight") is not None)
                )
                if missing_weight_declared:
                    registry_status = "PROVISIONAL"
                elif not required_complete:
                    registry_status = "PROVISIONAL"
                elif payload.get("evidence_pending", True):
                    registry_status = "EVIDENCE_PENDING"
                else:
                    registry_status = "COMPLETE"
                animal = Animal.objects.create(
                    sex=sex,
                    breed_code=child.get("breed_code", "NO_IDENTIFICADA"),
                    breed_catalog_version=child.get("breed_catalog_version", "1.0"),
                    color_code=child.get("color_code", "NO_IDENTIFICADO"),
                    color_catalog_version=child.get("color_catalog_version", "1.0"),
                    registry_status=registry_status,
                    registered_at=timezone.now(),
                    birth_date=effective_date,
                    created_by=author,
                    created_by_type="USER",
                    created_by_rule="create_birth_atomic",
                    updated_by=author,
                )

                stay = EstanciaAnimal.objects.create(
                    animal=animal,
                    ranch=ranch,
                    entry_date=effective_date,
                    entry_reason="NACIMIENTO",
                    custodian=payload.get("custodian", author),
                    status="OPEN",
                    created_by=author,
                    created_by_type="USER",
                    created_by_rule="create_birth_atomic",
                    updated_by=author,
                )

                FolioEstancia.objects.create(
                    estancia=stay,
                    ranch=ranch,
                    folio=child["folio"],
                    folio_normalizado=folio,
                    valid_from=timezone.now(),
                    status="EFFECTIVE",
                    created_by=author,
                    created_by_type="USER",
                    created_by_rule="create_birth_atomic",
                    updated_by=author,
                )

                CriaParto.objects.create(
                    birth=birth,
                    animal=animal,
                    client_ref=uuid.UUID(str(child["client_ref"])),
                    birth_condition=child["birth_condition"],
                    created_by=author,
                    created_by_type="USER",
                    created_by_rule="create_birth_atomic",
                    updated_by=author,
                )

                # La filiación materna es el mismo hecho registrado por el parto,
                # no una segunda captura independiente ni un animal duplicado.
                from apps.animals.domain_models import Parentage
                Parentage.objects.create(
                    animal=animal, ranch=ranch, role='MOTHER', kind='INTERNAL',
                    parent=mother, certainty='DECLARED', created_by=author,
                    created_by_type='USER', updated_by=author,
                )
                if child.get('father'):
                    from apps.animals.parentage import store_parentage
                    father = child['father']
                    from_episode = suggested_father and father.get('animal_id') == suggested_father['animal_id']
                    store_parentage(author, ranch, animal, 'FATHER', father, initial=True, authority=authority,
                                    source_pregnancy=pregnancy if from_episode else None)

                if child.get("birth_condition") == "LIVE" and child.get("birth_weight") is None:
                    weight_missing = next(
                        item for item in (child.get("faltantes") or [])
                        if isinstance(item, dict) and item.get("field") in {"birth_weight", "birth_weight_kg", "peso_nacimiento_kg", "peso"}
                    )
                    responsable_id = weight_missing["responsable_id"]
                    responsable = author.__class__.objects.filter(pk=responsable_id).first()
                    if responsable is None:
                        raise ValidationError(
                            "Responsable inválido.",
                            [{"field": f"offspring[{payload['offspring'].index(child)}].faltantes.responsable_id", "code": "INVALID_VALUE", "message": "El responsable del faltante no existe."}],
                        )
                    Faltante.objects.create(
                        animal=animal,
                        field="birth_weight",
                        motivo=weight_missing["motivo"].strip(),
                        responsable=responsable,
                        status="PENDING",
                        created_by=author,
                        created_by_type="USER",
                        created_by_rule="create_birth_atomic",
                        updated_by=author,
                    )

                if child.get("birth_condition") == "LIVE" and child.get("birth_weight") is not None:
                    Medicion.objects.create(
                        animal=animal,
                        stay=stay,
                        type="WEIGHT",
                        value=Decimal(str(child["birth_weight"])),
                        unit="kg",
                        effective_date=effective_date,
                        responsible=payload.get("responsible", author),
                        created_by=author,
                        created_by_type="USER",
                        created_by_rule="create_birth_atomic",
                        updated_by=author,
                    )

            operation.resource_id = birth.id
            operation.resource_version = birth.version
            operation.status = "CONFIRMED"
            operation.accepted_at = timezone.now()
            operation.save(update_fields=["resource_id", "resource_version", "status", "accepted_at", "updated_at"])

            # API-055: el servicio único escribe el evento en esta misma transacción. Un alta
            # factual no lleva motivo inventado: solo el que haya escrito la persona. La hora
            # efectiva es el mismo instante con zona que quedó en el parto, ya validado por
            # _validate_birth_payload; si no se conoce, también queda ausente en la bitácora.
            registrar_auditoria(
                ambito=ambito_rancho(ranch),
                recurso=birth,
                accion="BIRTH_CREATED",
                actor=author,
                responsable=birth.responsible if birth.responsible_id != author.pk else None,
                version_despues=birth.version,
                motivo=payload.get("reason") or "",
                fecha_efectiva=date.fromisoformat(str(birth.effective_date)),
                hora_efectiva=birth.effective_time,
                operacion=operation,
                antes={},
                despues={
                    "mother": mother.pk,
                    "effective_date": date.fromisoformat(str(birth.effective_date)),
                    "effective_time": birth.effective_time,
                    "registration_kind": birth.registration_kind,
                    "status": birth.status,
                    "pregnancy": birth.pregnancy_id,
                    "crias": sorted(str(a) for a in birth.crias.values_list("animal_id", flat=True)),
                },
            )

        except IntegrityError as exc:
            _raise_integrity_error(exc)
        except MotivoInvalido as exc:
            raise ValidationError(
                "El motivo no es válido.",
                [{"field": "reason", "code": exc.code, "message": str(exc)}],
            ) from exc

    return birth.id, birth.version, operation


def _auditar_alta(author, ranch, registro, campos):
    """API-055: evento CREATE en el mismo bloque atómico que el alta, sin motivo inventado."""
    registrar_auditoria(
        ambito=ambito_rancho(ranch),
        recurso=registro,
        accion="CREATE",
        actor=author,
        version_despues=registro.version,
        antes={},
        despues={campo: getattr(registro, campo + "_id" if registro._meta.get_field(campo).is_relation else campo)
                 for campo in campos},
    )


def create_folio_for_stay(*, author, stay, ranch, folio, **kwargs):
    """Crea un folio únicamente cuando el rancho coincide con la estancia."""
    if stay.ranch_id != ranch.pk:
        raise ValidationError(
            "La estancia no pertenece al rancho indicado.",
            [{"field": "ranch_id", "code": "INVALID_VALUE", "message": "El rancho no coincide con la estancia."}],
        )
    normalized = normalize_folio(folio)
    with transaction.atomic():  # API-055: el folio y su auditoría juntos.
        creado = FolioEstancia.objects.create(
            estancia=stay,
            ranch=ranch,
            folio=str(folio).strip(),
            folio_normalizado=normalized,
            created_by=author,
            created_by_type="USER",
            updated_by=author,
            **kwargs,
        )
        _auditar_alta(author, ranch, creado, ("estancia", "folio", "folio_normalizado", "status", "valid_from"))
    return creado


def create_measurement(*, author, animal, stay, **kwargs):
    """Crea una medición solo para el animal de la estancia indicada."""
    if "value" in kwargs:
        validate_weight_value(kwargs["value"])
    if stay.animal_id != animal.pk:
        raise ValidationError(
            "El animal no coincide con la estancia.",
            [{"field": "animal_id", "code": "INVALID_VALUE", "message": "La medición no pertenece a ese animal."}],
        )
    with transaction.atomic():  # API-055: la medición y su auditoría juntas.
        creada = Medicion.objects.create(
            animal=animal,
            stay=stay,
            created_by=author,
            created_by_type="USER",
            updated_by=author,
            **kwargs,
        )
        _auditar_alta(author, stay.ranch_id, creada, ("animal", "stay", "type", "value", "unit", "effective_date", "responsible"))
    return creada


def _official_identifier_key(tipo, valor, emisor):
    """Clave de unicidad de un identificador oficial: el SINIIGA completo no depende del emisor (5.1)."""
    key = {"tipo": tipo, "valor": str(valor)}
    if tipo != "SINIIGA":
        key["emisor"] = emisor
    return key


def create_identifier(*, author, animal, ranch, tipo, valor, emisor="", **kwargs):
    """Crea un identificador preservando ceros y aplicando unicidad por tipo/ámbito."""
    if not isinstance(valor, str) or not valor.strip():
        raise ValidationError("El identificador no puede estar vacío.", [{"field": "valor", "code": "REQUIRED", "message": "Captura un identificador textual no vacío."}])
    valor = valor.strip()
    if any(name in kwargs for name in ("verification_status", "verified_at", "verified_by")):
        raise ValidationError(
            "Un identificador nuevo se registra como declarado.",
            [{"field": "verification_status", "code": "INVALID_VALUE", "message": "La verificación la realiza un revisor competente."}],
        )
    if not animal.estancias.filter(ranch=ranch, status="OPEN").exists():
        raise ValidationError(
            "El animal no pertenece al rancho indicado.",
            [{"field": "ranch_id", "code": "INVALID_VALUE", "message": "El ámbito no coincide con la estancia vigente."}],
        )
    if tipo in {"SINIIGA", "OFFICIAL"}:
        same_animal = IdentificadorAnimal.objects.filter(**_official_identifier_key(tipo, valor, emisor))
        active_owner = same_animal.filter(status="ACTIVE").values_list("animal_id", flat=True).first()
        if active_owner is not None and active_owner != animal.pk:
            raise IdentifierConflictError("El identificador ya está asignado.", [{"field": "valor", "code": "ALREADY_EXISTS", "message": "Usa un identificador disponible."}])

    try:
        with transaction.atomic():
            if tipo in {"SINIIGA", "OFFICIAL"}:
                IdentificadorAnimal.objects.select_for_update().filter(**_official_identifier_key(tipo, valor, emisor)).first()
                reserved = IdentificadorAnimal.objects.filter(**_official_identifier_key(tipo, valor, emisor)).exclude(status="ANNULLED").first()
                if reserved is not None:
                    if reserved.status == "ACTIVE" and reserved.animal_id != animal.pk:
                        raise IdentifierConflictError("El identificador ya está asignado.", [{"field": "valor", "code": "ALREADY_EXISTS", "message": "Usa un identificador disponible."}])
                    if reserved.status == "RETIRED":
                        if reserved.animal_id != animal.pk:
                            raise IdentifierConflictError("El identificador está reservado para otro animal.", [{"field": "valor", "code": "ALREADY_EXISTS", "message": "El identificador retirado no puede asignarse a otra ficha."}])
            creado = IdentificadorAnimal.objects.create(
                animal=animal,
                ranch=ranch,
                tipo=tipo,
                valor=str(valor),
                emisor=emisor,
                created_by=author,
                created_by_type="USER",
                updated_by=author,
                **kwargs,
            )
            _auditar_alta(author, ranch, creado, ("animal", "tipo", "valor", "emisor", "status", "valid_from"))
            return creado
    except IntegrityError as exc:
        _raise_integrity_error(exc)
