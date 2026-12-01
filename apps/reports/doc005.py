"""DOC-005 interchange rows, with an explicit account of historical coverage."""
import hashlib
import json
from datetime import datetime, time
from io import BytesIO
from zoneinfo import ZoneInfo

from django.db.models import Prefetch, Q
from openpyxl import Workbook


def export_stays_at_cut(ranch_id, cut_at, animal_ids=None):
    from apps.animals.models import EstanciaAnimal
    from apps.associations.services import valores_al_corte

    stays = EstanciaAnimal.objects.filter(ranch_id=ranch_id)
    if animal_ids is not None:
        stays = stays.filter(animal_id__in=animal_ids)
    day = cut_at.date()
    restored = []
    for stay in stays.filter(status='ANNULLED', created_at__lte=cut_at, updated_at__gt=cut_at):
        values = valores_al_corte(stay, ('status', 'entry_date'), cut_at)
        if values is not None and values['status'] != 'ANNULLED' and values['entry_date'] <= day:
            restored.append(stay.pk)
    return stays.filter((Q(entry_date__lte=day) & ~Q(status='ANNULLED')) | Q(pk__in=restored))


def _birth_children_at_cut(cut_at):
    from apps.reproduction.models import CriaParto

    return CriaParto.objects.filter(created_at__lte=cut_at).exclude(
        animal__registry_status='ANNULLED', animal__updated_at__lte=cut_at)


def _condition_at_cut(child, cut_at):
    from apps.associations.services import valores_al_corte

    data = valores_al_corte(child, ('birth_condition',), cut_at)
    return data['birth_condition'] if data is not None else None


def rows_for_group(ranch_id, cut, dates, animal_ids, sections, **options):
    from apps.imports.workbook import SHEETS
    from apps.animals.models import FolioEstancia, IdentificadorAnimal, Medicion
    from apps.animals.domain_models import AnimalCatalogValue, Parentage
    from apps.reproduction.models import Parto
    rows = {name: [] for name in SHEETS if name != "Metadatos"}
    cut_at = options["cut_at"]
    scope_ids = options["scope_animal_ids"]
    evidence = options["evidence"]
    def append(sheet, values):
        rows[sheet].append([values.get(field) for field in SHEETS[sheet]])
    stays = list(export_stays_at_cut(ranch_id, cut_at, animal_ids).select_related('animal', 'custodian'))
    selected_stays = {}
    for stay in sorted(stays, key=lambda row: (row.entry_date, row.created_at, str(row.pk))):
        selected_stays[stay.animal_id] = stay
    animals = {stay.animal_id: stay.animal for stay in selected_stays.values()}
    if "ANIMALS" in sections:
        catalog_keys = set()
        for identity, animal in sorted(animals.items(), key=lambda pair: str(pair[0])):
            stay = selected_stays[identity]
            folio = FolioEstancia.objects.filter(estancia=stay, valid_from__lte=cut_at).exclude(status="ANNULLED").filter(
                Q(valid_until__isnull=True) | Q(valid_until__gt=cut_at)).order_by("-valid_from").first()
            data = {"id_oviapp": str(identity), "id_externo": "OVI-" + str(identity), "folio": folio.folio if folio else None,
                "sexo": "UNDETERMINED" if animal.sex == "UNKNOWN" else animal.sex, "raza_codigo": animal.breed_code,
                "color_codigo": animal.color_code, "motivo_ingreso": {"PURCHASE": "COMPRA", "BIRTH": "NACIMIENTO"}.get(stay.entry_reason, stay.entry_reason),
                "fecha_ingreso": stay.entry_date, "fecha_nacimiento": animal.birth_date, "edad_anios": animal.estimated_age_years,
                "edad_meses": animal.estimated_age_months, "fecha_estimacion": animal.estimation_date,
                "propietario_ref": str(stay.custodian.public_id), "estado_registro": animal.registry_status}
            parentage = Parentage.objects.filter(animal=animal, ranch_id=ranch_id, created_at__lte=cut_at).filter(
                Q(retired_at__isnull=True) | Q(retired_at__gt=cut_at),
            )
            for link in parentage:
                if link.kind == "INTERNAL" and link.parent_id in scope_ids:
                    data["madre_id_o_ref" if link.role == "MOTHER" else "padre_id_o_ref"] = str(link.parent_id)
                data["certeza_filiacion"] = link.certainty
            for identifier in IdentificadorAnimal.objects.filter(animal=animal, ranch_id=ranch_id,
                valid_from__lte=cut_at).exclude(status="ANNULLED").filter(Q(retired_at__isnull=True) | Q(retired_at__gt=cut_at)):
                column = {"SINIIGA": "siniiga", "OFFICIAL": "siniiga", "TAG": "arete", "MANAGEMENT": "arete", "CHIP": "chip"}.get(identifier.tipo)
                if column:
                    data[column] = identifier.valor
            if animal.version > 1 and animal.updated_at > cut_at:
                unavailable = ("sexo", "raza_codigo", "color_codigo", "fecha_nacimiento", "edad_anios", "edad_meses", "fecha_estimacion", "estado_registro")
                for column in unavailable:
                    data[column] = None
                append("Errores", {"hoja": "Animales", "fila": len(rows["Animales"]) + 2, "campo": ",".join(unavailable),
                    "codigo": "HISTORICAL_VALUE_UNAVAILABLE", "explicacion": "La ficha cambió después del corte y no se conserva un snapshot íntegro del valor anterior.",
                    "severidad": "WARNING", "accion_requerida": "Consultar el historial permitido; no interpretar la celda vacía como cero o valor confirmado."})
            if data['raza_codigo'] is not None:
                catalog_keys.add(('BREED', data['raza_codigo'], animal.breed_catalog_version))
            if data['color_codigo'] is not None:
                catalog_keys.add(('COLOR', data['color_codigo'], animal.color_catalog_version))
            append("Animales", data)
        for item in AnimalCatalogValue.objects.all().order_by("kind", "code", "version"):
            if (item.kind, item.code, item.version) in catalog_keys:
                append("Catalogos", {"codigo": item.code, "nombre": item.label, "version": item.version})
    if "MEASUREMENTS" in sections:
        measurements = Medicion.objects.filter(stay_id__in=[stay.pk for stay in stays], effective_date__lte=cut, type="WEIGHT")
        if dates[0]: measurements = measurements.filter(effective_date__gte=dates[0])
        if dates[1]: measurements = measurements.filter(effective_date__lte=dates[1])
        for item in measurements.select_related("responsible", "weightcapture").order_by("effective_date", "pk"):
            capture = getattr(item, "weightcapture", None)
            append("Pesos", {"id_externo": "OVI-W-" + str(item.pk), "animal_ref": str(item.animal_id),
                "fecha_medicion": item.effective_date, "peso_kg": item.value,
                "hito": capture.milestone_id if capture else None, "responsable_ref": str(item.responsible.public_id)})
    if "REPRODUCTION" in sections:
        births = Parto.objects.filter(ranch_id=ranch_id, mother_id__in=animal_ids,
            effective_date__lte=cut, created_at__lte=cut_at, status="CONFIRMED")
        if dates[0]: births = births.filter(effective_date__gte=dates[0])
        if dates[1]: births = births.filter(effective_date__lte=dates[1])
        child_rows = _birth_children_at_cut(cut_at).order_by('animal_id')
        for birth in births.prefetch_related(Prefetch('crias', queryset=child_rows, to_attr='export_children')).order_by(
                "effective_date", "pk"):
            children = birth.export_children
            conditions = [_condition_at_cut(child, cut_at) for child in children]
            if None in conditions:
                append('Errores', {'hoja': 'Partos', 'fila': len(rows['Partos']) + 2,
                    'campo': 'nacidos_vivos,mortinatos', 'codigo': 'HISTORICAL_VALUE_UNAVAILABLE',
                    'explicacion': 'No se pudo comprobar la condición de todas las crías al corte.',
                    'severidad': 'WARNING', 'accion_requerida': 'Consulta el historial permitido.'})
            append("Partos", {"id_externo": "OVI-B-" + str(birth.pk), "madre_ref": str(birth.mother_id),
                "gestacion_ref": str(birth.pregnancy_id) if birth.pregnancy_id else None, "fecha_parto": birth.effective_date,
                "crias_refs": json.dumps(["OVI-" + str(child.animal_id) for child in children if child.animal_id in scope_ids]),
                "nacidos_vivos": conditions.count('LIVE') if None not in conditions else None,
                "mortinatos": conditions.count('STILLBORN') if None not in conditions else None,
                "evidencia_ref": evidence.get(("BIRTH", str(birth.pk)))})
    if "HEALTH" in sections:
        from apps.health.models import HealthApplication
        applications = HealthApplication.objects.filter(stay_id__in=[stay.pk for stay in stays], effective_date__lte=cut, annulled=False)
        if dates[0]: applications = applications.filter(effective_date__gte=dates[0])
        if dates[1]: applications = applications.filter(effective_date__lte=dates[1])
        for item in applications.select_related("product", "responsible").order_by("effective_date", "pk"):
            append("Sanidad", {"id_externo": "OVI-H-" + str(item.pk), "animal_ref": str(item.animal_id), "fecha_aplicacion": item.effective_date,
                "producto_ref": str(item.product.identity), "version_producto": item.product.revision, "cantidad": item.amount,
                "unidad": item.unit, "via": item.route, "responsable_ref": str(item.responsible.public_id), "motivo": item.reason, "proxima_fecha": item.next_date})
    if "FINANCES" in sections:
        from apps.finances.models import FinancialEntry
        entries = FinancialEntry.objects.filter(ranch_id=ranch_id, fecha_hecho__lte=cut)
        if dates[0]: entries = entries.filter(fecha_hecho__gte=dates[0])
        if dates[1]: entries = entries.filter(fecha_hecho__lte=dates[1])
        if options.get("selected_only"): entries = entries.filter(animal_id__in=animal_ids)
        elif not options.get("include_ranch_events", True): entries = entries.none()
        for item in entries.order_by("fecha_hecho", "pk"):
            payments = list(item.payments.filter(fecha_pago__lte=cut).order_by("fecha_pago"))
            paid = sum(payment.importe_mxn for payment in payments)
            payment_status = "PAID" if paid >= item.importe_mxn else "PENDING"
            append("Finanzas", {"id_externo": "OVI-F-" + str(item.pk), "fecha_hecho": item.fecha_hecho, "fecha_pago": payments[-1].fecha_pago if payments and payment_status == "PAID" else None,
                "tipo": item.tipo, "categoria": item.categoria_codigo, "descripcion": item.descripcion, "importe_mxn": item.importe_mxn,
                "animal_o_lote_ref": str(item.animal_id or item.lote_id or ""), "estado_pago": payment_status})
    if "STAYS" in sections:
        for stay in stays:
            if not dates[0] or stay.entry_date >= dates[0]:
                if not dates[1] or stay.entry_date <= dates[1]:
                    append("Movimientos", {"id_oviapp": str(stay.pk), "animal_ref": str(stay.animal_id), "tipo": stay.entry_reason,
                        "fecha_efectiva": stay.entry_date, "estado": "CONFIRMED", "destino_ref": str(ranch_id),
                        "responsable_ref": str(stay.custodian.public_id)})
            if stay.exit_date and stay.exit_date <= cut:
                if (not dates[0] or stay.exit_date >= dates[0]) and (not dates[1] or stay.exit_date <= dates[1]):
                    append("Movimientos", {"id_oviapp": str(stay.pk), "animal_ref": str(stay.animal_id), "tipo": "STAY_EXIT",
                        "fecha_efectiva": stay.exit_date, "estado": "CONFIRMED", "origen_ref": str(ranch_id)})
    return rows


def build_workbook(metadata, rows):
    from apps.imports.workbook import SHEETS
    digest = hashlib.sha256(json.dumps(rows, ensure_ascii=False, separators=(",", ":"), sort_keys=True, default=str).encode()).hexdigest()
    meta = {**metadata, "schema_version": "DOC-005-1.0", "data_sha256": digest,
        "conteos": {name: len(items) for name, items in rows.items()}}
    workbook = Workbook()
    workbook.remove(workbook.active)
    for name, headers in SHEETS.items():
        sheet = workbook.create_sheet(name)
        sheet.append(headers)
        if name == "Metadatos":
            for key, value in meta.items():
                if not key.startswith("_"):
                    sheet.append([key, json.dumps(value, ensure_ascii=False, default=str) if isinstance(value, (dict, list)) else value])
            sheet.sheet_state = "veryHidden"
            sheet.protection.sheet = True
        else:
            for row in rows.get(name, []):
                sheet.append(row)
                for cell in sheet[sheet.max_row]:
                    if isinstance(cell.value, str):
                        cell.data_type = "s"
                    elif isinstance(cell.value, (datetime,)):
                        cell.number_format = "yyyy-mm-dd"
                    elif hasattr(cell.value, "year"):
                        cell.number_format = "yyyy-mm-dd"
            sheet.freeze_panes = "A2"
    workbook.active = workbook.sheetnames.index("Animales")
    workbook.security.lockStructure = True
    stream = BytesIO()
    workbook.save(stream)
    return stream.getvalue(), digest, meta


def remember_source_rows(context, rows):
    from apps.imports.workbook import SHEETS
    from apps.imports.adapters import source_row_fingerprint
    sources = context.setdefault("_source_rows", {})
    for sheet in ("Animales", "Pesos", "Partos", "Sanidad", "Finanzas"):
        for values in rows.get(sheet, []):
            payload = dict(zip(SHEETS[sheet], values))
            external = payload.get("id_externo")
            identity = payload.get("id_oviapp")
            if identity is None and external:
                prefix = {"Pesos": "OVI-W-", "Partos": "OVI-B-", "Sanidad": "OVI-H-", "Finanzas": "OVI-F-"}.get(sheet)
                identity = external[len(prefix):] if prefix and external.startswith(prefix) else None
            if identity and external:
                sources[sheet + ":" + external] = {"resource_id": identity, "fingerprint": source_row_fingerprint(payload)}


def complementary_manifest(ranch_id, animal_ids, sections, cut, timezone_name, selected_only, *, start=None, end=None):
    from apps.imports.workbook import SHEETS
    from apps.auditing.history import freeze_business_history, animal_resources
    from apps.auditing.models import Auditoria
    from apps.animals.domain_models import Parentage
    section_map = {"ANIMALS": {"IDENTIFICATION", "INVENTORY", "FILIATION"}, "STAYS": {"INVENTORY"},
        "MEASUREMENTS": {"INVENTORY"}, "REPRODUCTION": {"BIRTHS", "REPRODUCTION"}, "HEALTH": {"HEALTH"}, "FINANCES": {"FINANCE"}}
    allowed_sections = set().union(*(section_map[section] for section in sections))
    type_map = {"ANIMALS": {"ANIMAL", "FOLIOESTANCIA", "PARENTAGE"},
        "STAYS": {"ESTANCIAANIMAL", "ANIMALFACT"}, "MEASUREMENTS": {"MEDICION"},
        "REPRODUCTION": {"PARTO", "CRIAPARTO", "GESTACION", "EVENTOREPRODUCTIVO", "REPRODUCTIVEASSESSMENT"},
        "HEALTH": {"HEALTHAPPLICATION", "WITHDRAWALALERT"},
        "FINANCES": {"FINANCIALENTRY", "FINANCIALPAYMENT", "FINANCIALPERIOD"}}
    allowed_types = set().union(*(type_map[section] for section in sections))
    cut_at = datetime.combine(cut, time.max, ZoneInfo(timezone_name))
    history = freeze_business_history(ranch_id, cut_at, allowed_sections, resource_types=allowed_types)
    if selected_only:
        predicate = Q(pk__in=[])
        for identity in animal_ids:
            predicate |= animal_resources(ranch_id, identity)
        allowed = {str(value) for value in Auditoria.objects.filter(scope=f"ranch:{ranch_id}").filter(predicate).values_list("pk", flat=True)}
        history = [event for event in history if event["id"] in allowed]
    relationships = []
    if "ANIMALS" in sections:
        relationships = [{"animal_id": str(item.animal_id), "role": item.role, "kind": item.kind,
            "parent_id": str(item.parent_id) if item.parent_id in animal_ids else None,
            "external_parent_id": str(item.external_parent_id) if item.external_parent_id else None,
            "certainty": item.certainty, "version": item.version,
            "active_at_cut": item.retired_at is None or item.retired_at > cut_at,
            } for item in Parentage.objects.filter(ranch_id=ranch_id, animal_id__in=animal_ids, created_at__lte=cut_at).order_by('animal_id', 'role', 'created_at', 'pk')]
    extra = {}
    if "REPRODUCTION" in sections:
        from apps.reproduction.models import EventoReproductivo, Gestacion
        births = _birth_children_at_cut(cut_at).filter(birth__ranch_id=ranch_id, birth__mother_id__in=animal_ids,
            birth__effective_date__lte=cut, birth__created_at__lte=cut_at, birth__status='CONFIRMED', animal_id__in=animal_ids)
        if start:
            births = births.filter(birth__effective_date__gte=start)
        if end:
            births = births.filter(birth__effective_date__lte=end)
        extra['crias_parto'] = [
            {'birth_id': str(child.birth_id), 'animal_id': str(child.animal_id),
             'birth_ref': 'OVI-B-' + str(child.birth_id), 'animal_ref': 'OVI-' + str(child.animal_id),
             'condicion_nacimiento': _condition_at_cut(child, cut_at)}
            for child in births.order_by('birth_id', 'animal_id')
        ]
        pregnancies = Gestacion.objects.filter(ranch_id=ranch_id, mother_id__in=animal_ids, created_at__lte=cut_at)
        events = EventoReproductivo.objects.filter(ranch_id=ranch_id, effective_date__lte=cut)
        if start:
            events = events.filter(effective_date__gte=start)
        if end:
            events = events.filter(effective_date__lte=end)
        if selected_only:
            event_ids = set(pregnancies.values_list("breeding_event_id", flat=True)) | set(pregnancies.values_list("diagnosis_event_id", flat=True))
            events = events.filter(pk__in=event_ids)
        extra["eventos_reproductivos"] = [{"id": str(item.pk), "version": item.version,
            "tipo": item.type if item.version == 1 or item.updated_at <= cut_at else None,
            "fecha_efectiva": item.effective_date.isoformat()} for item in events.order_by("effective_date", "pk")]
        extra["gestaciones"] = [{"id": str(item.pk), "mother_id": str(item.mother_id), "version": item.version,
            "status": item.status if item.version == 1 or item.updated_at <= cut_at else None,
            "breeding_event_id": str(item.breeding_event_id) if item.breeding_event_id else None,
            "diagnosis_event_id": str(item.diagnosis_event_id) if item.diagnosis_event_id else None}
            for item in pregnancies.order_by("created_at", "pk")]
    if "FINANCES" in sections:
        from apps.finances.models import FinancialPayment
        payments = FinancialPayment.objects.filter(entry__ranch_id=ranch_id, fecha_pago__lte=cut)
        if start:
            payments = payments.filter(entry__fecha_hecho__gte=start)
        if end:
            payments = payments.filter(entry__fecha_hecho__lte=end)
        if selected_only:
            payments = payments.filter(entry__animal_id__in=animal_ids)
        extra["pagos_financieros"] = [{"id": str(item.pk), "entry_id": str(item.entry_id),
            "fecha_pago": item.fecha_pago.isoformat(), "importe_mxn": str(item.importe_mxn)} for item in payments.order_by("fecha_pago", "pk")]
    return {**extra, "diccionario": {sheet: [{"campo": column, "tipo": "date" if column.startswith("fecha") else "number" if column in {
        "peso_kg", "importe_mxn", "cantidad", "edad_anios", "edad_meses", "nacidos_vivos", "mortinatos", "version_producto"} else "text"} for column in headers]
        for sheet, headers in SHEETS.items()}, "historial": history, "relaciones": relationships,
        "cobertura": {"historial": "Eventos permitidos registrados y efectivos hasta el corte; sin campos sensibles.",
            "escalares": "Las fichas modificadas después del corte con versión >1 dejan escalares no_disponible y advertencia por campo, sin inventar valores anteriores."}}
