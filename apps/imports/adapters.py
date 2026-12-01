"""Translate explicit XLSX units into the same authorized domain commands as HTTP."""
import hashlib
import json
import uuid
from collections import Counter, defaultdict
from datetime import date
from decimal import Decimal
from functools import partial

from rest_framework.exceptions import ErrorDetail, ValidationError

from apps.accounts.access_policy import PermissionCode


RESULT_ACCESS = {
    'ANIMAL_ROW': (PermissionCode.ANIMAL_READ, 'IDENTIFICATION'),
    'WEIGHT_ROW': (PermissionCode.MEASUREMENT_READ, 'INVENTORY'),
    'BIRTH_UNIT': (PermissionCode.BIRTH_READ, 'BIRTHS'),
    'HEALTH_ROW': (PermissionCode.HEALTH_READ, 'HEALTH'),
    'FINANCE_ROW': (PermissionCode.FINANCE_VIEW, 'FINANCE'),
}
RESULT_OPERATIONS = {
    'ANIMAL_ROW': {'ANIMAL_PURCHASE', 'ANIMAL_IMPORT_UPDATE'},
    'WEIGHT_ROW': {'MEASUREMENT_CAPTURE'},
    'BIRTH_UNIT': {'BIRTH_CREATE', 'BIRTH_REVIEW'},
    'HEALTH_ROW': {'TREATMENT_CREATE'},
    'FINANCE_ROW': {'FINANCIAL_ENTRY_CREATE'},
}


def payload_fingerprint(payload):
    return hashlib.sha256(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str).encode()).hexdigest()


def stable_id(namespace, name):
    # Stable server-generated UUID represented with the UUID4 shape of DOC-002.
    return uuid.UUID(bytes=uuid.uuid5(namespace, name).bytes, version=4)


def source_row_fingerprint(payload):
    def canonical(value):
        if isinstance(value, dict):
            return {key: canonical(item) for key, item in value.items() if item is not None and item != "" and key not in {"children", "birth_weights"}}
        if isinstance(value, list):
            return [canonical(item) for item in value]
        if isinstance(value, (int, float, Decimal)) and not isinstance(value, bool):
            return {"number": str(Decimal(str(value)).normalize())}
        if isinstance(value, date):
            return value.isoformat()
        return value
    copied = dict(payload)
    if isinstance(copied.get("crias_refs"), str):
        try:
            copied["crias_refs"] = json.loads(copied["crias_refs"])
        except ValueError:
            pass
    return payload_fingerprint(canonical(copied))


def original_export_result(actor, simulation, unit):
    """Reimporting an unchanged exported event never creates that event again."""
    from .models import ImportTemplateOrigin
    context = ImportTemplateOrigin.objects.get(ranch_id=simulation.ranch_id, origin=simulation.source_origin).context
    sources = context.get("_source_rows", {})
    source = sources.get(unit.sheet_name + ":" + str(unit.payload.get("id_externo")))
    if source is None:
        return None
    from apps.core.domain import require_access
    permission, section = RESULT_ACCESS[unit.unit_type]
    require_access(actor, simulation.ranch_id, permission, section=section)
    if source_row_fingerprint(unit.payload) != source["fingerprint"]:
        if unit.unit_type == "ANIMAL_ROW":
            return None
        raise ValidationError({"version": "El evento exportado fue modificado; utiliza la corrección versionada de su dominio."})
    for sheet, rows in (("Animales", unit.payload.get("children", [])), ("Pesos", unit.payload.get("birth_weights", []))):
        for row in rows:
            expected = sources.get(sheet + ":" + str(row.get("id_externo")))
            if expected is None or expected["fingerprint"] != source_row_fingerprint(row):
                raise ValidationError({"version": "La unidad de parto exportada cambió; utiliza la solicitud de corrección."})
    unit.status = "SKIPPED_DUPLICATE"
    return uuid.UUID(source["resource_id"])


def birth_conditions(payload):
    children = payload.get("children", [])
    live, still = payload.get("nacidos_vivos"), payload.get("mortinatos")
    if type(live) is not int or type(still) is not int or min(live, still) < 0 or live + still != len(children):
        raise ValidationError({"crias_refs": "El conteo debe corresponder exactamente a las fichas individuales."})
    default = None if live and still else "LIVE" if live else "STILLBORN"
    conditions = [child.get("condicion_nacimiento", default) for child in children]
    if any(condition not in ("LIVE", "STILLBORN", None) for condition in conditions):
        raise ValidationError({"condicion_nacimiento": "Cada condición debe ser LIVE o STILLBORN."})
    if None in conditions:
        raise ValidationError({"condicion_nacimiento": ErrorDetail(
            "Indica LIVE o STILLBORN para cada cría de una camada mixta.", code="needs_review")})
    if conditions.count("LIVE") != live or conditions.count("STILLBORN") != still:
        raise ValidationError({"crias_refs": "Las condiciones individuales no coinciden con los conteos del parto."})
    return conditions


def group_birth_units(simulation, built):
    from .models import IMPORT_EVIDENCE_PENDING_CODE, ImportTemplateOrigin
    from .preview import preview_birth
    children = defaultdict(list)
    for unit in built:
        if unit.unit_type == "ANIMAL_ROW":
            children[unit.payload.get("id_externo")].append(unit)
    sources = ImportTemplateOrigin.objects.get(
        ranch_id=simulation.ranch_id, origin=simulation.source_origin,
    ).context.get("_source_rows", {})
    ownership = Counter()
    births = []
    for birth in (unit for unit in built if unit.unit_type == "BIRTH_UNIT"):
        refs = birth.payload.get("crias_refs", [])
        if isinstance(refs, str):
            try:
                refs = json.loads(refs)
            except (ValueError, TypeError):
                refs = []
        identifiable_refs = list(dict.fromkeys(ref for ref in refs if isinstance(ref, str) and ref)) if isinstance(refs, list) else []
        if not identifiable_refs or len(identifiable_refs) != len(refs):
            birth.status = "INVALID"
            birth.errors.append({"sheet": "Partos", "row": birth.row_numbers[0], "field": "crias_refs", "code": "INVALID_FORMAT", "message": "Referencias de crías únicas y no vacías requeridas."})
        ownership.update(identifiable_refs)
        births.append((birth, identifiable_refs))
    standalone = {ref for ref, units in children.items() if ref not in ownership and len(units) == 1
                  and units[0].status == "VALID" and units[0].payload.get("motivo_ingreso") != "NACIMIENTO"}
    for birth, refs in births:
        members = [member for ref in refs for member in children[ref]]
        weights = [unit for unit in built if unit.unit_type == "WEIGHT_ROW" and unit.payload.get("animal_ref") in refs and unit.payload.get("hito") == "NACIMIENTO"]
        errors = [error for unit in members + weights for error in unit.errors]
        source = sources.get("Partos:" + str(birth.payload.get("id_externo")))
        unchanged_export = source is not None and source_row_fingerprint(birth.payload) == source["fingerprint"]
        if (
            birth.payload.get("madre_ref") in refs
            or any(ownership[ref] != 1 or len(children[ref]) > 1 for ref in refs)
            or (not unchanged_export and any(not children[ref] for ref in refs))
        ):
            errors.append({"sheet": "Partos", "row": birth.row_numbers[0], "field": "crias_refs", "code": "INVALID_VALUE", "message": "Cada cría debe existir una sola vez y pertenecer a un solo parto del libro."})
        birth.payload["crias_refs"] = refs
        birth.payload["children"] = [unit.payload for unit in members]
        birth.payload["birth_weights"] = [unit.payload for unit in weights]
        birth.errors.extend(errors)
        if birth.errors:
            birth.status = "INVALID"
        elif not unchanged_export:
            try:
                birth_conditions(birth.payload)
            except ValidationError as exc:
                field, detail = next(iter(exc.detail.items()))
                review = detail.code == "needs_review"
                birth.status = "NEEDS_REVIEW" if review else "INVALID"
                birth.errors.append({"sheet": "Partos", "row": birth.row_numbers[0], "field": field,
                    "code": "NEEDS_REVIEW" if review else "INVALID_VALUE", "message": str(detail)})
            else:
                errors = preview_birth(simulation, birth, standalone)
                if errors:
                    birth.status = "NEEDS_REVIEW" if all(error["code"] == IMPORT_EVIDENCE_PENDING_CODE for error in errors) else "INVALID"
                    birth.errors.extend(errors)
        birth.row_numbers = sorted({*birth.row_numbers, *(row for unit in members + weights for row in unit.row_numbers)})
        birth.save(update_fields=["payload", "errors", "row_numbers", "status", "updated_at"])
        # A referenced child is never left available as an independent purchase.
        for member in members + weights:
            if member.pk is not None:
                member.delete()


def resolve_animal(simulation, reference):
    from apps.animals.models import EstanciaAnimal
    from .models import ImportAppliedIdentity, ImportTemplateOrigin
    from .workbook import stable_key
    prior = ImportAppliedIdentity.objects.filter(ranch_id=simulation.ranch_id, origin=simulation.source_origin,
        unit_key=stable_key(simulation.source_origin, "Animales", str(reference))).first()
    source = ImportTemplateOrigin.objects.get(ranch_id=simulation.ranch_id, origin=simulation.source_origin).context.get(
        "_source_rows", {}).get("Animales:" + str(reference))
    try:
        identity = prior.result_resource_id if prior else uuid.UUID(source["resource_id"] if source else str(reference))
    except (ValueError, TypeError, AttributeError):
        raise ValidationError({"animal_ref": "La referencia no fue confirmada en este rancho."}) from None
    if not EstanciaAnimal.objects.filter(ranch_id=simulation.ranch_id, animal_id=identity).exclude(status="ANNULLED").exists():
        raise ValidationError({"animal_ref": "La referencia no pertenece al ámbito."})
    return identity


def _parent(simulation, reference):
    if not reference:
        return {"tipo": "UNKNOWN", "certeza": "DECLARED", "motivo": "Progenitor desconocido declarado en el archivo de importación."}
    return {"tipo": "INTERNAL", "animal_id": str(resolve_animal(simulation, reference)), "certeza": "DECLARED"}


def health_row_values(payload, operation_id):
    from apps.health.serializers import TreatmentInput
    values = {"operation_id": str(operation_id), "fecha_efectiva": payload.get("fecha_aplicacion"),
        "responsable_id": payload.get("responsable_ref"), "producto_id": payload.get("producto_ref"),
        "producto_version": payload.get("version_producto"), "cantidad": payload.get("cantidad"),
        "unidad": payload.get("unidad"), "via": payload.get("via"), "motivo": payload.get("motivo")}
    if payload.get("proxima_fecha"):
        values["proxima_fecha"] = payload["proxima_fecha"]
    parsed = TreatmentInput(data=values)
    parsed.is_valid(raise_exception=True)
    return parsed.validated_data


def finance_row_values(payload, operation_id):
    from apps.finances.serializers import EntryCreate
    values = {"operation_id": str(operation_id), "fecha_hecho": payload.get("fecha_hecho"),
        "tipo": payload.get("tipo"), "categoria_codigo": payload.get("categoria"), "descripcion": payload.get("descripcion"),
        "importe_mxn": payload.get("importe_mxn"), "estado_pago": payload.get("estado_pago")}
    for source, target in (("fecha_pago", "fecha_pago"), ("comprobante_ref", "comprobante_id")):
        if payload.get(source):
            values[target] = payload[source]
    if payload.get("contraparte_ref"):
        try:
            counterparty = json.loads(payload["contraparte_ref"])
        except (ValueError, TypeError):
            counterparty = None
        if (not isinstance(counterparty, dict) or set(counterparty) - {"nombre", "referencia"}
                or not isinstance(counterparty.get("nombre"), str)
                or ("referencia" in counterparty and not isinstance(counterparty["referencia"], str))):
            raise ValidationError({"contraparte_ref": "Indica una contraparte JSON con nombre y referencia opcional, sin datos de contacto."})
        values["contraparte"] = counterparty
    parsed = EntryCreate(data=values)
    parsed.is_valid(raise_exception=True)
    return parsed.validated_data


def finance_row_reference(simulation, reference):
    from apps.animals.domain_models import AnimalFact

    try:
        animal_id = resolve_animal(simulation, reference)
    except ValidationError:
        animal_id = None
    try:
        lot_id = uuid.UUID(str(reference))
    except ValueError:
        lot_id = None
    if lot_id is not None and not AnimalFact.objects.filter(group_id=lot_id, stay__ranch_id=simulation.ranch_id,
                                                            annulled=False).exists():
        lot_id = None
    if animal_id and lot_id:
        raise ValidationError({"animal_o_lote_ref": "La referencia coincide con un animal y un lote; usa el flujo financiero."})
    if animal_id:
        return {"animal_id": animal_id}
    if lot_id:
        return {"lote_id": lot_id}
    raise ValidationError({"animal_o_lote_ref": "La referencia no está disponible en el ámbito autorizado."})


def validate_finance_evidence(actor, ranch_id, file_id):
    from rest_framework.exceptions import NotFound, PermissionDenied
    from apps.storage.models import EvidenceFile
    from apps.storage.services import consultar_archivo
    if EvidenceFile.objects.filter(pk=file_id, ranch_id=ranch_id, status="AVAILABLE", import_birth_evidence__isnull=True).exists():
        try:
            consultar_archivo(actor, file_id)
        except (NotFound, PermissionDenied):
            pass
        else:
            return
    raise ValidationError({"comprobante_ref": "El comprobante no está disponible en el ámbito autorizado."})


def birth_row_values(payload, operation_id, actor, resolve_reference, *, evidence_id=None):
    from apps.reproduction.serializers import BirthInput

    mother = resolve_reference(payload["madre_ref"])
    offspring = []
    for child, condition in zip(payload.get("children", []), birth_conditions(payload)):
        ref = child["id_externo"]
        if child.get("fecha_nacimiento") and child["fecha_nacimiento"] != payload["fecha_parto"]:
            raise ValidationError({"fecha_nacimiento": "La fecha de nacimiento de la cría debe coincidir con la del parto."})
        mother_ref = child.get("madre_id_o_ref")
        if mother_ref and resolve_reference(mother_ref) != mother:
            raise ValidationError({"madre_id_o_ref": "La madre declarada en la ficha debe coincidir con la del parto."})
        weights = [row for row in payload.get("birth_weights", []) if row.get("animal_ref") == ref]
        if len(weights) > 1 or any(row.get("fecha_medicion") != payload["fecha_parto"] for row in weights):
            raise ValidationError({"peso_nacimiento_kg": "Cada cría admite un peso de nacimiento en la fecha del parto."})
        missing = []
        if evidence_id is None:
            missing.append({"field": "evidence_ids", "motivo": "El libro no incorpora fotografías de nacimiento.",
                            "responsable_id": str(actor.public_id)})
        father_ref = child.get("padre_id_o_ref")
        father = ({"tipo": "INTERNAL", "animal_id": str(resolve_reference(father_ref)), "certeza": "DECLARED"}
                  if father_ref else {"tipo": "UNKNOWN", "certeza": "DECLARED",
                                     "motivo": "Progenitor desconocido declarado en el archivo de importación."})
        item = {"client_ref": str(stable_id(operation_id, ref)), "folio": child["folio"],
            "sexo": {"HEMBRA": "FEMALE", "MACHO": "MALE", "UNKNOWN": "UNDETERMINED"}.get(child.get("sexo"), child.get("sexo", "UNDETERMINED")),
            "raza_codigo": child.get("raza_codigo", ""), "color_codigo": child.get("color_codigo", ""),
            "padre": father, "condicion_nacimiento": condition, "faltantes": missing}
        if weights:
            item["peso_nacimiento_kg"] = weights[0]["peso_kg"]
        elif condition == "LIVE":
            missing.append({"field": "peso_nacimiento_kg", "motivo": "Peso desconocido declarado al importar el nacimiento.", "responsable_id": str(actor.public_id)})
        offspring.append(item)
    values = {"operation_id": str(operation_id), "madre_id": str(mother),
        "fecha_efectiva": payload["fecha_parto"], "responsable_id": str(actor.public_id), "crias": offspring}
    if evidence_id is not None:
        values["evidence_ids"] = [str(evidence_id)]
    if payload.get("gestacion_ref"):
        values["gestacion_id"] = payload["gestacion_ref"]
    if payload.get("motivo_historico"):
        values["motivo_historico"] = payload["motivo_historico"]
        values["motivo_sin_gestacion"] = payload["motivo_historico"]
    parsed = BirthInput(data=values)
    parsed.is_valid(raise_exception=True)
    return parsed.validated_data


def record_birth_children(simulation, unit, operation_id, birth_id):
    from apps.core.exceptions import StateConflict
    from apps.reproduction.models import CriaParto
    from .models import ImportAppliedIdentity
    from .workbook import stable_key

    children = dict(CriaParto.objects.filter(birth_id=birth_id).values_list("client_ref", "animal_id"))
    for child in unit.payload.get("children", []):
        external = child["id_externo"]
        animal_id = children.get(stable_id(operation_id, external))
        if animal_id is None:
            raise StateConflict()
        fingerprint = payload_fingerprint(child)
        identity, _ = ImportAppliedIdentity.objects.get_or_create(ranch_id=simulation.ranch_id,
            origin=simulation.source_origin, unit_key=stable_key(simulation.source_origin, "Animales", external),
            defaults={"result_resource_id": animal_id, "content_fingerprint": fingerprint})
        if identity.result_resource_id != animal_id or identity.content_fingerprint != fingerprint:
            raise StateConflict()


def apply_additional_unit(actor, simulation, unit, request_id, *, device_id):
    from apps.accounts.access_policy import PermissionCode
    from apps.core.domain import write_operation
    operation_id = stable_id(simulation.ranch_id, unit.unit_key)
    payload = unit.payload
    if unit.unit_type == "BIRTH_UNIT":
        from apps.reproduction.births import submit
        evidence_id = None
        if payload.get("evidencia_ref"):
            from .models import ImportBirthEvidence
            from apps.core.domain import require_access

            require_access(actor, simulation.ranch_id, PermissionCode.BIRTH_ATTACH_EVIDENCE, section="BIRTHS")
            evidence_id = ImportBirthEvidence.objects.filter(unit=unit, unit__simulation__actor=actor,
                file_id=payload["evidencia_ref"], file__ranch_id=simulation.ranch_id, file__uploader=actor,
                file__purpose="BIRTH", file__status="AVAILABLE").values_list("file_id", flat=True).first()
            if evidence_id is None:
                raise ValidationError({"evidencia_ref": "La evidencia necesita un vínculo verificable con la captura de este parto."})
        values = birth_row_values(payload, operation_id, actor, partial(resolve_animal, simulation), evidence_id=evidence_id)
        result = submit(actor, simulation.ranch_id, values, device_id, request_id, import_unit_id=unit.pk if evidence_id else None)
        body, status = result[:2]
        if status == 202:
            unit.status = "NEEDS_REVIEW"
        else:
            record_birth_children(simulation, unit, operation_id, body["id"])
        return uuid.UUID(body["id"])
    if unit.unit_type == "HEALTH_ROW":
        from apps.health.services import create_treatment
        animal_id = resolve_animal(simulation, payload["animal_ref"])
        values = health_row_values(payload, operation_id)
        body = write_operation(actor, simulation.ranch_id, PermissionCode.HEALTH_CAPTURE, values,
            "TREATMENT_CREATE", str(animal_id), request_id,
            lambda ranch: create_treatment(actor, ranch, animal_id, values), section="HEALTH")
        return uuid.UUID(body["id"])
    if unit.unit_type == "FINANCE_ROW":
        from rest_framework.exceptions import APIException
        from apps.core.domain import require_access
        from apps.finances.services import create_entry
        from apps.synchronization.idempotency import PendingReplay
        require_access(actor, simulation.ranch_id, PermissionCode.FINANCE_CAPTURE, section="FINANCE")
        values = finance_row_values(payload, operation_id)
        if payload.get("animal_o_lote_ref"):
            values.update(finance_row_reference(simulation, payload["animal_o_lote_ref"]))
        if values.get("comprobante_id"):
            validate_finance_evidence(actor, simulation.ranch_id, values["comprobante_id"])
        body, _created = create_entry(simulation.ranch_id, actor, values, request_id)
        if isinstance(body, PendingReplay):
            raise ValidationError({"operation_id": "El asiento tiene una entrega previa pendiente de resolución."})
        if "_financial_error" in body:
            error = APIException()
            error.status_code = body["_status"]
            error.safe_error = body["_financial_error"]
            raise error
        return uuid.UUID(body["id"])
    raise ValidationError({"unit": "La unidad no tiene un adaptador de dominio autorizado."})


def update_animal(actor, simulation, unit, request_id):
    from apps.accounts.access_policy import PermissionCode
    from apps.animals.models import Animal, FolioEstancia
    from apps.animals.registration import check_catalogs
    from apps.animals.estado_animal import compute_age, AnimalStateValidationError
    from apps.associations.services import requiere_correccion_animal
    from apps.core.domain import actor_stay, write_operation, ranch_today
    from apps.core.exceptions import StateConflict, VersionConflict
    from .models import ImportTemplateOrigin
    payload = unit.payload
    animal_id = uuid.UUID(str(payload["id_oviapp"]))
    origin = ImportTemplateOrigin.objects.get(origin=simulation.source_origin, ranch_id=simulation.ranch_id)
    base_version = origin.context.get("_resource_versions", {}).get(str(animal_id))
    if type(base_version) is not int or base_version < 1:
        raise ValidationError({"id_oviapp": "La plantilla emitida no contiene la versión base de esta ficha; descarga una copia actual para compararla."})
    values = {"operation_id": stable_id(simulation.ranch_id, unit.unit_key), "base_version": base_version,
        "row": payload, "motivo": "Actualización de ficha seleccionada expresamente en la importación."}
    def change(ranch):
        stay = actor_stay(actor, ranch.pk, animal_id, PermissionCode.ANIMAL_EDIT_DIRECT, lock=True)
        animal = Animal.objects.select_for_update().get(pk=animal_id)
        if animal.version != base_version:
            raise VersionConflict()
        if animal.registry_status in ("ANNULLED", "UNDER_REVIEW") or requiere_correccion_animal(ranch.pk, animal):
            raise StateConflict()
        folio = FolioEstancia.objects.filter(estancia=stay, status="EFFECTIVE").first()
        if folio is None or payload["folio"].strip().upper() != folio.folio_normalizado:
            raise ValidationError({"folio": "La rectificación de folio requiere su trámite específico y no se sobrescribe al importar."})
        check_catalogs(payload)
        from apps.animals.models import IdentificadorAnimal
        from apps.animals.domain_models import Parentage
        for field, kind in (("arete", "TAG"), ("siniiga", "SINIIGA"), ("chip", "CHIP")):
            if payload.get(field) and not IdentificadorAnimal.objects.filter(animal=animal, ranch=ranch, tipo=kind,
                valor=payload[field], status="ACTIVE").exists():
                raise ValidationError({field: "El cambio de identificación requiere su trámite con trazabilidad."})
        for field, role in (("madre_id_o_ref", "MOTHER"), ("padre_id_o_ref", "FATHER")):
            if payload.get(field):
                parent_id = resolve_animal(simulation, payload[field])
                if not Parentage.objects.filter(animal=animal, role=role, active=True, parent_id=parent_id).exists():
                    raise ValidationError({field: "La corrección de filiación requiere el flujo de revisión y evidencia."})
        sex = {"HEMBRA": "FEMALE", "MACHO": "MALE", "INDETERMINADO": "UNKNOWN", "UNDETERMINED": "UNKNOWN"}.get(payload.get("sexo"), payload.get("sexo"))
        if sex not in {"FEMALE", "MALE", "UNKNOWN"}:
            raise ValidationError({"sexo": "Sexo no admitido."})
        proposed = {"sex": sex, "breed_code": payload["raza_codigo"], "color_code": payload["color_codigo"],
            "birth_date": date.fromisoformat(payload["fecha_nacimiento"]) if payload.get("fecha_nacimiento") else None,
            "estimated_age_years": payload.get("edad_anios"), "estimated_age_months": payload.get("edad_meses"),
            "estimation_date": date.fromisoformat(payload["fecha_estimacion"]) if payload.get("fecha_estimacion") else None}
        estimated = None
        if proposed["estimation_date"]:
            estimated = {"edad_anios": proposed["estimated_age_years"], "edad_meses": proposed["estimated_age_months"], "fecha_estimacion": proposed["estimation_date"]}
        try:
            compute_age(stay.entry_date, proposed["birth_date"], estimated)
        except (AnimalStateValidationError, ValueError, TypeError):
            raise ValidationError({"fecha_nacimiento": "La edad y fechas no son compatibles."}) from None
        before = {field: getattr(animal, field) for field in proposed}
        changed = [field for field, value in proposed.items() if getattr(animal, field) != value]
        if changed:
            for field, value in proposed.items():
                setattr(animal, field, value)
            animal.version += 1
            animal.updated_by = actor
            animal.save(update_fields=[*changed, "version", "updated_by", "updated_at"])
        return animal, {"id": str(animal.pk), "version": animal.version}, {"action": "UPDATE", "before": before, "after": proposed, "skip": not changed}
    result = write_operation(actor, simulation.ranch_id, PermissionCode.ANIMAL_EDIT_DIRECT, values, "ANIMAL_IMPORT_UPDATE", str(animal_id), request_id, change)
    return uuid.UUID(result["id"])


def purchase_from_row(actor, ranch, values, payload):
    from django.utils import timezone
    from apps.animals.models import IdentificadorAnimal
    from apps.animals.registration import register_purchase
    from apps.core.domain import metadata
    if payload.get("certeza_filiacion") not in (None, "", "DECLARED"):
        raise ValidationError({"certeza_filiacion": "El libro no acredita filiación documentada/genética: utiliza la revisión con evidencia."})
    animal, result = register_purchase(actor, ranch, values)
    for source, kind in (("arete", "TAG"), ("siniiga", "SINIIGA"), ("chip", "CHIP")):
        value = payload.get(source)
        if value:
            if not isinstance(value, str) or len(value) > 64:
                raise ValidationError({source: "El identificador debe ser texto de hasta 64 caracteres."})
            IdentificadorAnimal.objects.create(**metadata(actor), animal=animal, ranch=ranch, tipo=kind,
                valor=value.strip(), valid_from=timezone.now())
    return animal, result
