import codecs
import json as std_json

from rest_framework.exceptions import ParseError
from rest_framework.parsers import JSONParser, get_encoding
from rest_framework.utils import json


# Profundidad máxima de objetos y listas. Los cuerpos de auth/ son objetos planos
# (profundidad 1); el margen es amplio. El límite es explícito porque el de la
# biblioteca json depende de la versión de Python: 3.13 lanza RecursionError con
# unos miles de niveles y 3.12 interpreta 5000 sin error.
MAX_JSON_DEPTH = 32


def exceeds_depth(data, limit=MAX_JSON_DEPTH):
    """Recorre sin recursión; el nivel superior cuenta como 1."""
    pending = [(data, 1)]
    while pending:
        value, level = pending.pop()
        if isinstance(value, (dict, list)):
            if level > limit:
                return True
            children = value.values() if isinstance(value, dict) else value
            pending.extend((child, level + 1) for child in children)
    return False


def reject_duplicate_keys(pairs):
    """Construye cada objeto JSON rechazando claves repetidas en cualquier nivel."""
    result = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("JSON object contains duplicate keys")
        result[key] = value
    return result


class SafeJSONParser(JSONParser):
    """JSON para las rutas auth/: cualquier cuerpo no interpretable es 400.

    Además de lo que ya rechaza DRF, convierte en ``INVALID_REQUEST`` el
    anidamiento excesivo (más de ``MAX_JSON_DEPTH`` niveles o ``RecursionError``)
    y las cadenas con sustitutos UTF-16 sueltos, que no pueden guardarse ni
    cifrarse después.
    """

    def parse(self, stream, media_type=None, parser_context=None):
        parser_context = parser_context or {}
        try:
            decoded_stream = codecs.getreader(get_encoding(parser_context))(stream)
            parse_constant = json.strict_constant if self.strict else None
            data = json.load(
                decoded_stream,
                parse_constant=parse_constant,
                object_pairs_hook=reject_duplicate_keys,
            )
            if exceeds_depth(data):
                raise ParseError()
            std_json.dumps(data, ensure_ascii=False).encode('utf-8')
        except ParseError:
            raise
        except (RecursionError, ValueError, TypeError, UnicodeError) as exc:
            raise ParseError() from exc
        return data
