import hashlib
import json
import logging
import uuid
from copy import deepcopy
from datetime import date, datetime
from decimal import Decimal, InvalidOperation

from django.db import IntegrityError, models, transaction
from django.db.models import Q
from django.utils import timezone

from .models import (
    Animal,
    Auditoria,
    CriaParto,
    EstanciaAnimal,
    FolioEstancia,
    Medicion,
    Gestacion,
    Operacion,
    Parto,
    IdentificadorAnimal,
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
    code = "IDENTIFIER_CONFLICT"


class PersistenceError(BirthDomainError):
    code = "INTERNAL_ERROR"


def normalize_folio(value):
    from .models import normalize_folio as model_normalize_folio

    try:
        return model_normalize_folio(value)
    except Exception as exc:
        raise ValidationError(
            "El folio tiene un formato inválido.",
            [{"field": "folio", "code": "INVALID_FORMAT", "message": "Usa de 1 a 20 caracteres alfanuméricos, guion o guion bajo."}],
        ) from exc


def _json_default(value):
    if isinstance(value, models.Model):
        return str(value.pk)
    if isinstance(value, uuid.UUID):
        return str(value)
    if isinstance(value, Decimal):
        return str(value.normalize())
    if isinstance(value, (datetime, date)):
        return value.isoformat()
    raise TypeError(f"Object of type {type(value).__name__} is not JSON serializable")


def fingerprint_payload(payload):
    canonical = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=_json_default,
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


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
    offspring = payload.get("offspring")
    if not isinstance(offspring, list) or not 1 <= len(offspring) <= 10:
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
            missing_declared = (
                child.get("registry_status") == "PROVISIONAL"
                or child.get("provisional") is True
                or any(
                    isinstance(item, dict)
                    and item.get("field") in {"birth_weight", "birth_weight_kg", "peso_nacimiento_kg", "peso"}
                    for item in (child.get("faltantes") or [])
                )
            )
            if "birth_weight" not in child or child.get("birth_weight") is None:
                if missing_declared:
                    continue
                raise ValidationError(
                    "Peso al nacimiento requerido.",
                    [{"field": field + ".birth_weight", "code": "REQUIRED", "message": f"La cría {index + 1} ({folio}) requiere peso o un faltante provisional explícito."}],
                )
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
    if constraint in {"uniq_active_official_identifier", "official_identifier_reservation_guard", "uniq_active_management_identifier_ranch"}:
        raise IdentifierConflictError(
            "El identificador ya está asignado.",
            [{"field": "valor", "code": "ALREADY_EXISTS", "message": "Usa un identificador disponible."}],
        ) from exc
    logger.exception("Error de integridad no clasificado en API-002", exc_info=exc)
    raise PersistenceError("No fue posible confirmar la operación.") from exc

def create_birth_atomic(*, author, device_id, ranch, mother, payload, operation_id, base_version=None):
    """Confirma parto, crías, estancias, folios y mediciones como una sola unidad."""
    payload = _normalized_birth_payload(payload)
    _validate_birth_payload(payload)
    complete_intent = {
        "payload": payload,
        "mother_id": str(mother.pk),
        "ranch_id": str(ranch.pk),
    }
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
        if not created:
            if existing.author_id != author.pk:
                raise IdempotencyConflictError("La operación pertenece a otra cuenta.")
            if existing.normalized_fingerprint != fingerprint:
                raise IdempotencyConflictError("La operación fue reutilizada con contenido diferente.", [{"field": None, "code": "ALREADY_EXISTS", "message": "La operación conserva su primer resultado."}])
            if existing.resource_id is not None:
                return existing.resource_id, existing.resource_version, existing

        mother = Animal.objects.select_for_update().select_related().get(pk=mother.pk)

        # La segunda comprobación ocurre después de esperar el lock de la madre.
        existing.refresh_from_db()
        if existing.resource_id is not None:
            return existing.resource_id, existing.resource_version, existing

        if payload.get("mother_id") not in (None, str(mother.pk)):
            raise ValidationError("La madre no coincide con la operación.", [{"field": "mother_id", "code": "INVALID_VALUE", "message": "Selecciona la madre indicada."}])

        if payload.get("ranch_id") not in (None, str(ranch.pk)):
            raise ValidationError("El rancho no coincide con la operación.", [{"field": "ranch_id", "code": "INVALID_VALUE", "message": "Selecciona el rancho indicado."}])

        pregnancy = None
        pregnancy_id = payload.get("pregnancy_id")
        if pregnancy_id is not None:
            pregnancy = Gestacion.objects.select_for_update().filter(pk=pregnancy_id).first()
            if pregnancy is None:
                raise ValidationError("La gestación no existe.", [{"field": "pregnancy_id", "code": "INVALID_VALUE", "message": "Selecciona una gestación existente."}])
            if pregnancy.mother_id != mother.pk or pregnancy.ranch_id != ranch.pk:
                raise ValidationError(
                    "La gestación no coincide con la madre o el rancho del parto.",
                    [{"field": "pregnancy_id", "code": "INVALID_VALUE", "message": "La gestación debe pertenecer a la misma madre y rancho."}],
                )
            if pregnancy.status != "CONFIRMED":
                raise StateConflictError(
                    "La gestación no está apta para confirmar un parto.",
                    [{"field": "pregnancy_id", "code": "STATE_CONFLICT", "message": f"La gestación tiene estado {pregnancy.status}; solo CONFIRMED admite parto."}],
                )

        for child in payload["offspring"]:
            folio = normalize_folio(child["folio"])
            if FolioEstancia.objects.filter(ranch=ranch, folio_normalizado=folio).exclude(status="ANNULLED").exists():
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
                status="CONFIRMED",
                pregnancy_id=payload.get("pregnancy_id"),
                created_by=author,
                created_by_type="USER",
                created_by_rule="create_birth_atomic",
                updated_by=author,
            )

            for child in payload["offspring"]:
                folio = normalize_folio(child["folio"])
                missing_weight_declared = (
                    child.get("registry_status") == "PROVISIONAL"
                    or child.get("provisional") is True
                    or any(
                        isinstance(item, dict)
                        and item.get("field") in {"birth_weight", "birth_weight_kg", "peso_nacimiento_kg", "peso"}
                        for item in (child.get("faltantes") or [])
                    )
                )
                animal = Animal.objects.create(
                    sex=child.get("sex", "UNKNOWN"),
                    breed_code=child.get("breed_code", "NO_IDENTIFICADA"),
                    breed_catalog_version=child.get("breed_catalog_version", "1.0"),
                    color_code=child.get("color_code", "NO_IDENTIFICADO"),
                    color_catalog_version=child.get("color_catalog_version", "1.0"),
                    registry_status=(
                        "PROVISIONAL"
                        if missing_weight_declared
                        else (
                            child.get("registry_status")
                            if child.get("registry_status") in {"PROVISIONAL", "EVIDENCE_PENDING", "COMPLETE"}
                            else ("EVIDENCE_PENDING" if payload.get("evidence_pending", True) else "PROVISIONAL")
                        )
                    ),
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
            operation.save(update_fields=["resource_id", "resource_version", "status", "updated_at"])

            Auditoria.objects.create(
                scope=f"ranch:{ranch.id}",
                resource_type="Parto",
                resource_id=birth.id,
                action="BIRTH_CREATED",
                actor_type="USER",
                actor=author,
                recorded_at=timezone.now(),
                after_version=birth.version,
                reason=payload.get("reason", "Registro de parto"),
                operation=operation,
                created_by=author,
                created_by_type="USER",
                created_by_rule="create_birth_atomic",
                updated_by=author,
            )

        except IntegrityError as exc:
            _raise_integrity_error(exc)

    return birth.id, birth.version, operation


def create_folio_for_stay(*, author, stay, ranch, folio, **kwargs):
    """Crea un folio únicamente cuando el rancho coincide con la estancia."""
    if stay.ranch_id != ranch.pk:
        raise ValidationError(
            "La estancia no pertenece al rancho indicado.",
            [{"field": "ranch_id", "code": "INVALID_VALUE", "message": "El rancho no coincide con la estancia."}],
        )
    normalized = normalize_folio(folio)
    return FolioEstancia.objects.create(
        estancia=stay,
        ranch=ranch,
        folio=str(folio).strip(),
        folio_normalizado=normalized,
        created_by=author,
        updated_by=author,
        **kwargs,
    )


def create_measurement(*, author, animal, stay, **kwargs):
    """Crea una medición solo para el animal de la estancia indicada."""
    if "value" in kwargs:
        validate_weight_value(kwargs["value"])
    if stay.animal_id != animal.pk:
        raise ValidationError(
            "El animal no coincide con la estancia.",
            [{"field": "animal_id", "code": "INVALID_VALUE", "message": "La medición no pertenece a ese animal."}],
        )
    return Medicion.objects.create(
        animal=animal,
        stay=stay,
        created_by=author,
        updated_by=author,
        **kwargs,
    )


def create_identifier(*, author, animal, ranch, tipo, valor, emisor="", **kwargs):
    """Crea un identificador preservando ceros y aplicando unicidad por tipo/ámbito."""
    if not str(valor):
        raise ValidationError("El identificador no puede estar vacío.", [{"field": "valor", "code": "REQUIRED", "message": "Captura un identificador."}])
    if not animal.estancias.filter(ranch=ranch, status="OPEN").exists():
        raise ValidationError(
            "El animal no pertenece al rancho indicado.",
            [{"field": "ranch_id", "code": "INVALID_VALUE", "message": "El ámbito no coincide con la estancia vigente."}],
        )
    if tipo in {"SINIIGA", "OFFICIAL"}:
        same_animal = IdentificadorAnimal.objects.filter(tipo=tipo, valor=str(valor), emisor=emisor)
        active_owner = same_animal.filter(status="ACTIVE").values_list("animal_id", flat=True).first()
        if active_owner is not None and active_owner != animal.pk:
            raise IdentifierConflictError("El identificador ya está asignado.", [{"field": "valor", "code": "ALREADY_EXISTS", "message": "Usa un identificador disponible."}])

    try:
        with transaction.atomic():
            if tipo in {"SINIIGA", "OFFICIAL"}:
                IdentificadorAnimal.objects.select_for_update().filter(tipo=tipo, valor=str(valor), emisor=emisor).first()
                reserved = IdentificadorAnimal.objects.filter(tipo=tipo, valor=str(valor), emisor=emisor).exclude(status="ANNULLED").first()
                if reserved is not None:
                    if reserved.status == "ACTIVE" and reserved.animal_id != animal.pk:
                        raise IdentifierConflictError("El identificador ya está asignado.", [{"field": "valor", "code": "ALREADY_EXISTS", "message": "Usa un identificador disponible."}])
                    if reserved.status == "RETIRED":
                        if reserved.animal_id != animal.pk:
                            raise IdentifierConflictError("El identificador está reservado para otro animal.", [{"field": "valor", "code": "ALREADY_EXISTS", "message": "El identificador retirado no puede asignarse a otra ficha."}])
            return IdentificadorAnimal.objects.create(
                animal=animal,
                ranch=ranch,
                tipo=tipo,
                valor=str(valor),
                emisor=emisor,
                created_by=author,
                updated_by=author,
                **kwargs,
            )
    except IntegrityError as exc:
        _raise_integrity_error(exc)
