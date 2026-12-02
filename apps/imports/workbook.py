"""Strict, non-executing reader for the DOC-005 XLSX v1 workbook."""
import hashlib
import json
import re
import zipfile
import zlib
from datetime import date, datetime
from io import BytesIO
from xml.etree import ElementTree

from openpyxl import load_workbook
from openpyxl.utils.cell import coordinate_from_string, column_index_from_string
from openpyxl.utils.exceptions import InvalidFileException
from rest_framework.exceptions import ValidationError
from django.utils import timezone

from .models import ImportTemplateOrigin

MAX_COMPRESSED = 10_000_000
MAX_EXPANDED = 20_000_000
MAX_ROWS = 5_000
SHEETS = {
    "Metadatos": ("campo", "valor"),
    "Animales": ("id_oviapp", "id_externo", "folio", "sexo", "raza_codigo", "color_codigo", "motivo_ingreso", "fecha_ingreso", "fecha_nacimiento", "edad_anios", "edad_meses", "fecha_estimacion", "madre_id_o_ref", "padre_id_o_ref", "certeza_filiacion", "arete", "siniiga", "chip", "criador_ref", "propietario_ref", "estado_registro"),
    "Partos": ("id_externo", "madre_ref", "gestacion_ref", "fecha_parto", "crias_refs", "nacidos_vivos", "mortinatos", "motivo_historico", "evidencia_ref"),
    "Pesos": ("id_externo", "animal_ref", "fecha_medicion", "peso_kg", "hito", "responsable_ref"),
    "Sanidad": ("id_externo", "animal_ref", "fecha_aplicacion", "producto_ref", "version_producto", "cantidad", "unidad", "via", "responsable_ref", "motivo", "proxima_fecha"),
    "Finanzas": ("id_externo", "fecha_hecho", "fecha_pago", "tipo", "categoria", "descripcion", "importe_mxn", "contraparte_ref", "animal_o_lote_ref", "comprobante_ref", "estado_pago"),
    "Movimientos": ("id_oviapp", "animal_ref", "tipo", "fecha_efectiva", "origen_ref", "destino_ref", "estado", "responsable_ref"),
    "Catalogos": ("codigo", "nombre", "version", "vigencia_desde", "vigencia_hasta", "unidad"),
    "Errores": ("hoja", "fila", "campo", "codigo", "explicacion", "severidad", "accion_requerida"),
}
CAPTURE_SHEETS = {**SHEETS, "Animales": (*SHEETS["Animales"], "condicion_nacimiento")}
REQUIRED = {
    "Animales": ("id_externo", "folio", "motivo_ingreso", "fecha_ingreso"),
    "Partos": ("id_externo", "madre_ref", "fecha_parto", "crias_refs", "nacidos_vivos", "mortinatos"),
    "Pesos": ("id_externo", "animal_ref", "fecha_medicion", "peso_kg", "responsable_ref"),
    "Sanidad": ("id_externo", "animal_ref", "fecha_aplicacion", "producto_ref", "version_producto", "cantidad", "unidad", "via", "responsable_ref", "motivo"),
    "Finanzas": ("id_externo", "fecha_hecho", "tipo", "categoria", "descripcion", "importe_mxn", "estado_pago"),
}


def _invalid(field, code, message):
    raise ValidationError({field: ValidationError(message, code=code.lower())})


def _unsafe(message):
    _invalid("file", "unsafe_workbook", message)


def _empty(value):
    return value is None or (isinstance(value, str) and not value.strip())


def _cell_value(value):
    if isinstance(value, datetime) and value.time().isoformat() == "00:00:00":
        return value.date().isoformat()
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    return value


def _row_payload(row, headers):
    return {key: _cell_value(row[index]) for index, key in enumerate(headers) if index < len(row) and not _empty(row[index])}


def _validate_package(data):
    widths = {}
    with zipfile.ZipFile(BytesIO(data)) as archive:
        files = archive.infolist()
        names = {item.filename.lower() for item in files}
        if len(names) != len(files):
            _unsafe("No se admiten partes duplicadas en el libro.")
        if sum(item.file_size for item in files) > MAX_EXPANDED:
            _unsafe("El contenido descomprimido supera 20 MB.")
        if any(item.flag_bits & 1 for item in files):
            _unsafe("No se admiten libros cifrados.")
        if any(item.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED) for item in files):
            _unsafe("El libro usa compresión ZIP no admitida.")
        if any(name.lower().startswith("xl/externallinks/") for name in names):
            _unsafe("No se admiten enlaces externos.")
        if "xl/vbaproject.bin" in names or any(name.startswith("xl/macrosheets/") for name in names):
            _unsafe("No se admiten macros.")
        if any(name.startswith(("xl/embeddings/", "xl/activex/")) for name in names):
            _unsafe("No se admiten objetos incrustados ni controles activos.")
        content_types = archive.read("[Content_Types].xml").lower()
        if any(kind in content_types for kind in (b"macroenabled", b"vbaproject", b"macrosheet")):
            _unsafe("No se admiten libros con macros.")
        for item in files:
            name = item.filename.lower()
            if not name.endswith((".xml", ".rels")):
                continue
            content = archive.read(item)
            # XLSX v1 is generated as UTF-8. Reject entity/DTD declarations before any XML parser sees them.
            xml = content.decode("utf-8-sig")
            if "\x00" in xml or re.search(r"<!\s*(?:doctype|entity)\b", xml, re.I):
                _unsafe("El libro contiene declaraciones XML no admitidas.")
            if name.endswith(".rels") and any(
                node.get("TargetMode", "").lower() == "external" for node in ElementTree.fromstring(xml)
            ):
                _unsafe("No se admiten enlaces externos.")
            if name.startswith("xl/worksheets/") and name.endswith(".xml"):
                width = 0
                for _, node in ElementTree.iterparse(BytesIO(content), events=("end",)):
                    if node.tag.endswith("}row") and not 1 <= int(node.get("r", "1")) <= 1_048_576:
                        _unsafe("Una hoja contiene filas fuera del rango de XLSX.")
                    if node.tag.endswith("}f"):
                        _unsafe("No se admiten fórmulas ejecutables.")
                    if node.tag.endswith("}c") and len(node):
                        column, row = coordinate_from_string(node.attrib["r"])
                        width = max(width, column_index_from_string(column))
                        if width > 16_384 or not 1 <= row <= 1_048_576:
                            _unsafe("Una celda está fuera del rango de XLSX.")
                    node.clear()
                widths[name] = width
    return widths


def _read_sheets(workbook, widths):
    if set(workbook.sheetnames) != set(SHEETS):
        _unsafe("Las hojas deben coincidir exactamente con DOC-005 v1.")
    total_rows = 0
    contents = {}
    metadata = {}
    for sheet_name, expected in SHEETS.items():
        sheet = workbook[sheet_name]
        # In openpyxl read-only, workbook relationships resolve this archive path.
        width = widths.get(sheet._worksheet_path.lower())
        if sheet_name == "Animales" and width == len(CAPTURE_SHEETS[sheet_name]):
            expected = CAPTURE_SHEETS[sheet_name]
        if width is None or width > len(expected):
            _unsafe(f"La hoja {sheet_name} contiene columnas fuera del esquema DOC-005.")
        # Use the XML rows, rather than trusting a sheet dimension to bound or
        # hide its contents. The schema limits how many columns we materialize.
        sheet.reset_dimensions()
        rows = sheet.iter_rows(max_col=len(expected))
        header = tuple(cell.value for cell in next(rows, ()))
        if header != expected:
            _unsafe(f"Los encabezados de {sheet_name} no coinciden con DOC-005 v1.")
        records = []
        for row_num, cells in enumerate(rows, start=2):
            raw = [cell.value for cell in cells]
            if all(_empty(value) for value in raw):
                continue
            total_rows += 1
            if total_rows > MAX_ROWS:
                _unsafe("El libro supera 5,000 filas con datos.")
            if any(cell.data_type == "f" for cell in cells):
                _unsafe(f"No se admiten fórmulas (hoja {sheet_name}, fila {row_num}).")
            payload = _row_payload(raw, expected)
            text_identifiers = {"id_oviapp", "id_externo", "folio", "arete", "siniiga", "chip"}
            for field, value in payload.items():
                if (field in text_identifiers or field.endswith("_ref") or field.endswith("_id_o_ref")) and not isinstance(value, str):
                    _invalid("file", "invalid_format", f"{sheet_name}!{row_num}: {field} debe ser texto para conservar ceros.")
            if sheet_name == "Metadatos":
                if len(raw) >= 2 and not _empty(raw[0]):
                    key = str(raw[0]).strip()
                    if key in metadata:
                        _unsafe("Metadatos contiene claves duplicadas.")
                    metadata[key] = str(raw[1]).strip() if raw[1] is not None else ""
            else:
                records.append((row_num, payload))
        contents[sheet_name] = records
    return metadata, contents


def read_workbook(upload, ranch):
    if upload.size > MAX_COMPRESSED:
        _unsafe("El archivo supera 10 MB comprimidos.")
    if not upload.name.lower().endswith(".xlsx"):
        _unsafe("Se requiere un archivo XLSX.")
    data = upload.read(MAX_COMPRESSED + 1)
    if len(data) > MAX_COMPRESSED:
        _unsafe("El archivo supera 10 MB comprimidos.")
    try:
        widths = _validate_package(data)
        workbook = load_workbook(BytesIO(data), read_only=True, data_only=False, keep_links=False)
        try:
            metadata, contents = _read_sheets(workbook, widths)
        finally:
            workbook.close()
    except ValidationError:
        raise
    except (OSError, ValueError, KeyError, SyntaxError, TypeError, IndexError, InvalidFileException,
            zipfile.BadZipFile, zlib.error):
        _unsafe("El archivo no es un XLSX válido o está dañado.")
    expected_meta = {"version_plantilla", "ranch_id", "fecha_corte", "zona_horaria", "usuario_exportador", "condicion_copia", "origen", "version_conjunto", "fuente_srs", "fuente_datos"}
    if not expected_meta <= metadata.keys() or metadata.get("version_plantilla") != "1.0":
        _unsafe("Metadatos incompletos o versión de plantilla incorrecta.")
    if metadata.get("ranch_id") != str(ranch.pk):
        _invalid("file", "invalid_value", "El rancho de Metadatos no coincide con el ámbito solicitado.")
    origin = ImportTemplateOrigin.objects.filter(origin=metadata.get("origen"), ranch=ranch, template_version="1.0").first()
    if origin is None or (origin.expires_at is not None and origin.expires_at <= timezone.now()):
        _invalid("file", "invalid_value", "El origen de la plantilla no fue emitido para este rancho.")
    if not expected_meta <= origin.context.keys():
        _invalid("file", "invalid_value", "El contexto de emisión está incompleto.")
    for key, value in origin.context.items():
        if key.startswith("_"):
            continue
        if metadata.get(key) != str(value):
            _invalid("file", "invalid_value", f"Metadatos no coincide con el contexto emitido ({key}).")
    return hashlib.sha256(data).hexdigest(), metadata, contents


def stable_key(origin, sheet, natural_key):
    return hashlib.sha256(f"{origin}\0{sheet}\0{natural_key}".encode()).hexdigest()
