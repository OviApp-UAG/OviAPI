"""Inspección estructural de PDF; no sustituye un análisis antimalware."""
from io import BytesIO
from .images import ImagenProcesada, ImagenRechazada, UNREADABLE_CONTENT, procesar_imagen, sha256_hex

MAX_PDF_BYTES = 10_000_000
FORBIDDEN = {'/JS', '/JavaScript', '/OpenAction', '/AA', '/EmbeddedFiles', '/EF', '/XFA', '/A'}


def procesar_documento(data):
    if not data.startswith(b'%PDF-'):
        return procesar_imagen(data)
    from pypdf import PdfReader, PdfWriter
    from pypdf.generic import IndirectObject, DictionaryObject, ArrayObject
    try:
        reader = PdfReader(BytesIO(data), strict=True, xref_stream_maximum_entries=20000,
                           xref_rebuild_maximum_entries=20000)
        if reader.is_encrypted or len(reader.pages) > 1000 or not reader.pages:
            raise ValueError('PDF no inspeccionable')
        pending, visited, inspected = [reader.trailer], set(), 0
        while pending:
            obj = pending.pop()
            inspected += 1
            if inspected > 100000:
                raise ValueError('Estructura excesiva')
            if isinstance(obj, IndirectObject):
                identity = (obj.idnum, obj.generation)
                if identity in visited:
                    continue
                visited.add(identity)
                obj = obj.get_object()
            if isinstance(obj, DictionaryObject):
                if FORBIDDEN.intersection(obj) or str(obj.get('/Type')) == '/Filespec':
                    raise ValueError('Contenido activo o adjunto')
                pending.extend(obj.values())
            elif isinstance(obj, ArrayObject):
                pending.extend(obj)
        writer = PdfWriter()
        writer.append_pages_from_reader(reader)
        output = BytesIO()
        writer.write(output)
        result = output.getvalue()
        if len(result) > MAX_PDF_BYTES:
            raise ValueError('Documento procesado excesivo')
        return ImagenProcesada('application/pdf', result, sha256_hex(result))
    except (MemoryError, KeyboardInterrupt, SystemExit):
        raise
    except Exception as exc:
        raise ImagenRechazada(UNREADABLE_CONTENT) from exc
