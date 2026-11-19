import hashlib
import json
import uuid
from datetime import date, datetime
from decimal import Decimal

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
    Operacion,
    Parto,
)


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


def normalize_folio(value):
    return "".join(str(value).strip().upper().split())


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
            try:
                weight = Decimal(str(child["birth_weight"]))
            except (KeyError, TypeError, ValueError):
                raise ValidationError("Peso al nacimiento inválido.", [{"field": field + ".birth_weight", "code": "INVALID_FORMAT", "message": "Peso inválido."}])
            if weight <= 0:
                raise ValidationError("El peso al nacimiento debe ser positivo.", [{"field": field + ".birth_weight", "code": "OUT_OF_RANGE", "message": "El peso debe ser mayor que cero."}])


def create_birth_atomic(*, author, device_id, ranch, mother, payload, operation_id, base_version=None):
    """Confirma parto, crías, estancias, folios y mediciones como una sola unidad."""
    _validate_birth_payload(payload)
    fingerprint = fingerprint_payload(payload)

    with transaction.atomic():
        existing = Operacion.objects.select_for_update().filter(author=author, operation_id=operation_id).first()
        if existing:
            if existing.normalized_fingerprint != fingerprint:
                raise IdempotencyConflictError("La operación fue reutilizada con contenido diferente.", [{"field": None, "code": "ALREADY_EXISTS", "message": "La operación conserva su primer resultado."}])
            return existing.resource_id, existing.resource_version, existing

        mother = Animal.objects.select_for_update().select_related().get(pk=mother.pk)

        if payload.get("mother_id") not in (None, str(mother.pk)):
            raise ValidationError("La madre no coincide con la operación.", [{"field": "mother_id", "code": "INVALID_VALUE", "message": "Selecciona la madre indicada."}])

        if payload.get("ranch_id") not in (None, str(ranch.pk)):
            raise ValidationError("El rancho no coincide con la operación.", [{"field": "ranch_id", "code": "INVALID_VALUE", "message": "Selecciona el rancho indicado."}])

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
                animal = Animal.objects.create(
                    sex=child.get("sex", "UNKNOWN"),
                    breed_code=child.get("breed_code", "NO_IDENTIFICADA"),
                    breed_catalog_version=child.get("breed_catalog_version", "1.0"),
                    color_code=child.get("color_code", "NO_IDENTIFICADO"),
                    color_catalog_version=child.get("color_catalog_version", "1.0"),
                    registry_status="EVIDENCE_PENDING" if payload.get("evidence_pending", True) else "PROVISIONAL",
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

            operation = Operacion.objects.create(
                operation_id=operation_id,
                author=author,
                device_id=device_id,
                ranch=ranch,
                kind="BIRTH_CREATE",
                normalized_fingerprint=fingerprint,
                status="CONFIRMED",
                received_at=timezone.now(),
                base_version=base_version,
                resource_id=birth.id,
                resource_version=birth.version,
                created_by=author,
                created_by_type="USER",
                created_by_rule="create_birth_atomic",
                updated_by=author,
            )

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
            raise FolioConflictError("Existe un conflicto de unicidad al guardar el parto.", [{"field": None, "code": "ALREADY_EXISTS", "message": "Una identidad o folio ya está registrado."}]) from exc

    return birth.id, birth.version, operation
