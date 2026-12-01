"""Translate explicit XLSX units into the same authorized domain commands as HTTP."""
import hashlib
import json
import uuid
from datetime import date
from decimal import Decimal

from rest_framework.exceptions import ValidationError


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
    from apps.accounts.access_policy import PermissionCode
    permission, section = {"ANIMAL_ROW": (PermissionCode.ANIMAL_READ, "IDENTIFICATION"),
        "WEIGHT_ROW": (PermissionCode.MEASUREMENT_READ, "INVENTORY"), "BIRTH_UNIT": (PermissionCode.BIRTH_READ, "BIRTHS"),
        "HEALTH_ROW": (PermissionCode.HEALTH_READ, "HEALTH"), "FINANCE_ROW": (PermissionCode.FINANCE_READ, "FINANCE")}[unit.unit_type]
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


def group_birth_units(simulation, built):
    children = {unit.payload.get("id_externo"): unit for unit in built if unit.unit_type == "ANIMAL_ROW"}
    claimed = set()
    for birth in [unit for unit in built if unit.unit_type == "BIRTH_UNIT"]:
        refs = birth.payload.get("crias_refs", [])
        if isinstance(refs, str):
            try:
                refs = json.loads(refs)
            except (ValueError, TypeError):
                refs = []
        if not isinstance(refs, list) or not refs or any(not isinstance(ref, str) for ref in refs) or len(set(refs)) != len(refs):
            birth.status = "INVALID"
            birth.errors.append({"sheet": "Partos", "row": birth.row_numbers[0], "field": "crias_refs", "code": "INVALID_FORMAT", "message": "Referencias de crías únicas y no vacías requeridas."})
            birth.save(update_fields=["status", "errors", "updated_at"])
            continue
        members = [children[ref] for ref in refs if ref in children]
        weights = [unit for unit in built if unit.unit_type == "WEIGHT_ROW" and unit.payload.get("animal_ref") in refs and unit.payload.get("hito") == "NACIMIENTO"]
        errors = [error for unit in members + weights for error in unit.errors]
        if len(members) != len(refs) or claimed.intersection(refs):
            errors.append({"sheet": "Partos", "row": birth.row_numbers[0], "field": "crias_refs", "code": "INVALID_VALUE", "message": "Cada cría debe existir una sola vez y pertenecer a un solo parto del libro."})
        claimed.update(refs)
        birth.payload["crias_refs"] = refs
        birth.payload["children"] = [unit.payload for unit in members]
        birth.payload["birth_weights"] = [unit.payload for unit in weights]
        birth.errors.extend(errors)
        birth.row_numbers = sorted({*birth.row_numbers, *(row for unit in members + weights for row in unit.row_numbers)})
        if birth.errors:
            birth.status = "INVALID"
        elif birth.payload.get("nacidos_vivos", 0) and birth.payload.get("mortinatos", 0):
            birth.status = "NEEDS_REVIEW"
            birth.errors.append({"sheet": "Partos", "row": birth.row_numbers[0], "field": "crias_refs", "code": "NEEDS_REVIEW",
                "message": "La plantilla no identifica la condición individual de una camada mixta; revisa qué crías son mortinatas sin asignarlo por orden."})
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


def apply_additional_unit(actor, simulation, unit, request_id):
    from apps.accounts.access_policy import PermissionCode
    from apps.core.domain import write_operation
    operation_id = stable_id(simulation.ranch_id, unit.unit_key)
    payload = unit.payload
    if unit.unit_type == "BIRTH_UNIT":
        from apps.reproduction.births import submit
        from apps.reproduction.serializers import BirthInput
        children = payload.get("children", [])
        live, still = payload.get("nacidos_vivos"), payload.get("mortinatos")
        if type(live) is not int or type(still) is not int or min(live, still) < 0 or live + still != len(children):
            raise ValidationError({"crias_refs": "El conteo debe corresponder exactamente a las fichas individuales."})
        # DOC-005 has no per-child live/stillborn column. A mixed litter must be
        # reviewed explicitly rather than assigning an arbitrary child a condition.
        if live and still:
            raise ValidationError({"crias_refs": "El libro no identifica qué crías son mortinatas: completa este parto en el flujo de captura individual."})
        offspring = []
        for child in children:
            ref = child["id_externo"]
            weights = [row for row in payload.get("birth_weights", []) if row.get("animal_ref") == ref]
            if len(weights) > 1 or any(row.get("fecha_medicion") != payload["fecha_parto"] for row in weights):
                raise ValidationError({"peso_nacimiento_kg": "Cada cría admite un peso de nacimiento en la fecha del parto."})
            missing = [{"field": "evidence_ids", "motivo": "El libro no incorpora fotografías de nacimiento.", "responsable_id": str(actor.public_id)}]
            item = {"client_ref": str(stable_id(operation_id, ref)), "folio": child["folio"],
                "sexo": {"HEMBRA": "FEMALE", "MACHO": "MALE", "UNKNOWN": "UNDETERMINED"}.get(child.get("sexo"), child.get("sexo", "UNDETERMINED")),
                "raza_codigo": child.get("raza_codigo", ""), "color_codigo": child.get("color_codigo", ""),
                "padre": _parent(simulation, child.get("padre_id_o_ref")), "condicion_nacimiento": "LIVE" if live else "STILLBORN", "faltantes": missing}
            if weights:
                item["peso_nacimiento_kg"] = weights[0]["peso_kg"]
            elif live:
                missing.append({"field": "peso_nacimiento_kg", "motivo": "Peso desconocido declarado al importar el nacimiento.", "responsable_id": str(actor.public_id)})
            offspring.append(item)
        values = {"operation_id": str(operation_id), "madre_id": str(resolve_animal(simulation, payload["madre_ref"])),
            "fecha_efectiva": payload["fecha_parto"], "responsable_id": str(actor.public_id), "crias": offspring}
        if payload.get("gestacion_ref"):
            values["gestacion_id"] = payload["gestacion_ref"]
        if payload.get("motivo_historico"):
            values["motivo_historico"] = payload["motivo_historico"]
            values["motivo_sin_gestacion"] = payload["motivo_historico"]
        parsed = BirthInput(data=values)
        parsed.is_valid(raise_exception=True)
        result = submit(actor, simulation.ranch_id, parsed.validated_data, None, request_id)
        body, status = result[:2]
        if status == 202:
            unit.status = "NEEDS_REVIEW"
        else:
            from apps.reproduction.models import CriaParto
            from .models import ImportAppliedIdentity
            from .workbook import stable_key
            for child in children:
                client_ref = stable_id(operation_id, child["id_externo"])
                actual = CriaParto.objects.get(birth_id=body["id"], client_ref=client_ref)
                ImportAppliedIdentity.objects.create(ranch_id=simulation.ranch_id, origin=simulation.source_origin,
                    unit_key=stable_key(simulation.source_origin, "Animales", child["id_externo"]),
                    result_resource_id=actual.animal_id, content_fingerprint=payload_fingerprint(child))
        return uuid.UUID(body["id"])
    if unit.unit_type == "HEALTH_ROW":
        from apps.health.serializers import TreatmentInput
        from apps.health.services import create_treatment
        animal_id = resolve_animal(simulation, payload["animal_ref"])
        values = {"operation_id": str(operation_id), "fecha_efectiva": payload["fecha_aplicacion"],
            "responsable_id": payload["responsable_ref"], "producto_id": payload["producto_ref"],
            "producto_version": payload["version_producto"], "cantidad": payload["cantidad"],
            "unidad": payload["unidad"], "via": payload["via"], "motivo": payload["motivo"]}
        if payload.get("proxima_fecha"):
            values["proxima_fecha"] = payload["proxima_fecha"]
        parsed = TreatmentInput(data=values)
        parsed.is_valid(raise_exception=True)
        values = parsed.validated_data
        body = write_operation(actor, simulation.ranch_id, PermissionCode.HEALTH_CAPTURE, values,
            "TREATMENT_CREATE", str(animal_id), request_id,
            lambda ranch: create_treatment(actor, ranch, animal_id, values), section="HEALTH")
        return uuid.UUID(body["id"])
    if unit.unit_type == "FINANCE_ROW":
        from apps.finances.serializers import EntryCreate
        from apps.finances.services import create_entry
        values = {"operation_id": str(operation_id), "fecha_hecho": payload["fecha_hecho"],
            "tipo": payload["tipo"], "categoria_codigo": payload["categoria"], "descripcion": payload["descripcion"],
            "importe_mxn": payload["importe_mxn"], "estado_pago": payload["estado_pago"]}
        if payload.get("contraparte_ref"):
            raise ValidationError({"contraparte_ref": "La referencia no incluye los datos de una contraparte verificada; completa el asiento en su módulo."})
        for source, target in (("fecha_pago", "fecha_pago"), ("comprobante_ref", "comprobante_id")):
            if payload.get(source):
                values[target] = payload[source]
        if payload.get("animal_o_lote_ref"):
            values["animal_id"] = str(resolve_animal(simulation, payload["animal_o_lote_ref"]))
        parsed = EntryCreate(data=values)
        parsed.is_valid(raise_exception=True)
        body, _created = create_entry(simulation.ranch_id, actor, parsed.validated_data, request_id)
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
