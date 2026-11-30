"""Genealogía y controles de filiación (RF-20, SRS §5.2; API-018).

Reglas que se respetan:
- Progenitor tipado: INTERNAL exige `animal_id` y prohíbe referencia externa;
  EXTERNAL exige referencia externa y prohíbe `animal_id`; PRESUMED exige una
  de las dos; UNKNOWN prohíbe ambas y exige motivo.
- Se rechaza ser progenitor de sí mismo o crear ciclos.
- Con fechas exactas, un progenitor no puede nacer después que su cría;
  fechas estimadas o dudosas generan revisión, no un rechazo automático.
- Madre debe ser hembra y padre macho; una incompatibilidad exige corrección
  documentada, no se corrige en silencio.
- Dos desconocidos nunca se fusionan; no se fusiona por nombre o raza.
- El árbol (3 generaciones) no abre datos privados del rancho de un ancestro.
- No se certifica parentesco, pureza ni consanguinidad.
"""

TIPOS = {"INTERNAL", "EXTERNAL", "PRESUMED", "UNKNOWN"}
ROLES = {"MADRE": "FEMALE", "PADRE": "MALE"}
PROFUNDIDAD = 3


class GenealogyValidationError(Exception):
    code = "VALIDATION_ERROR"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or []


def _error(field, code, message, general):
    return GenealogyValidationError(general, [{"field": field, "code": code, "message": message}])


def validate_parent_shape(progenitor, campo="madre"):
    """Comprueba la forma del objeto Progenitor del contrato."""
    if not isinstance(progenitor, dict):
        raise _error(campo, "INVALID_FORMAT", "Usa un objeto Progenitor.", "El progenitor es inválido.")
    tipo = progenitor.get("tipo")
    if tipo not in TIPOS:
        raise _error(f"{campo}.tipo", "INVALID_VALUE", "Usa INTERNAL, EXTERNAL, PRESUMED o UNKNOWN.", "El progenitor es inválido.")
    tiene_id = bool(progenitor.get("animal_id"))
    ref = progenitor.get("referencia_externa") or {}
    referencia_id = progenitor.get("referencia_externa_id")
    if not isinstance(ref, dict) or (ref and referencia_id):
        raise _error(campo, "INVALID_FORMAT", "Usa una sola referencia externa.", "El progenitor es inválido.")
    tiene_ref = bool(referencia_id or (ref.get("emisor") and ref.get("folio")))
    certeza = progenitor.get("certeza", "DECLARED")
    if certeza not in {"DECLARED", "DOCUMENTED", "GENETICALLY_VERIFIED"} or (tipo == "UNKNOWN" and certeza == "GENETICALLY_VERIFIED"):
        raise _error(f"{campo}.certeza", "INVALID_VALUE", "La certeza no corresponde al progenitor.", "El progenitor es inválido.")

    if tipo == "INTERNAL" and (not tiene_id or ref or referencia_id):
        raise _error(campo, "INVALID_VALUE", "INTERNAL exige animal_id y no admite referencia externa.", "El progenitor es inválido.")
    if tipo == "EXTERNAL" and (tiene_id or not tiene_ref):
        raise _error(campo, "INVALID_VALUE", "EXTERNAL exige emisor y folio externos, sin animal_id.", "El progenitor es inválido.")
    if tipo == "PRESUMED" and (tiene_id == tiene_ref or (tiene_id and ref)):
        raise _error(campo, "INVALID_VALUE", "PRESUMED exige una sola identidad: animal_id o referencia externa.", "El progenitor es inválido.")
    if tipo == "UNKNOWN":
        if tiene_id or ref or referencia_id:
            raise _error(campo, "INVALID_VALUE", "UNKNOWN no admite animal_id ni referencia.", "El progenitor es inválido.")
        if not (progenitor.get("motivo") or "").strip():
            raise _error(f"{campo}.motivo", "REQUIRED", "Explica por qué se desconoce.", "El progenitor es inválido.")
    return tipo


def _ancestors(animal_id, vinculos, limite=None):
    """Todos los ancestros internos conocidos de `animal_id`."""
    por_hijo = {}
    for v in vinculos:
        if v.get("progenitor_id"):
            por_hijo.setdefault(v["hijo_id"], []).append(v["progenitor_id"])
    vistos, pendientes = set(), [animal_id]
    while pendientes:
        actual = pendientes.pop()
        for padre in por_hijo.get(actual, []):
            if padre not in vistos:
                vistos.add(padre)
                pendientes.append(padre)
    return vistos


def check_parentage(hijo_id, rol, progenitor, animales, vinculos):
    """Valida asignar `progenitor` como `rol` de `hijo_id`.

    `animales`: id → `{"sexo", "fecha_nacimiento", "nacimiento_exacto": bool}`.
    `vinculos`: filiaciones vigentes `{"hijo_id", "rol", "progenitor_id"}`.
    Devuelve `{"resultado": "OK" | "REVIEW", "motivos": [...]}` o lanza error.
    """
    if rol not in ROLES:
        raise _error("rol", "INVALID_VALUE", "Usa MADRE o PADRE.", "El rol es inválido.")
    campo = rol.lower()
    validate_parent_shape(progenitor, campo)
    padre_id = progenitor.get("animal_id")
    if not padre_id:
        return {"resultado": "OK", "motivos": []}

    if padre_id == hijo_id:
        raise _error(campo, "INVALID_VALUE", "Un animal no puede ser su propio progenitor.", "La filiación es inválida.")
    if hijo_id in _ancestors(padre_id, vinculos):
        raise _error(campo, "INVALID_VALUE", "Ese animal es descendiente de la cría; se formaría un ciclo.", "La filiación es inválida.")

    hijo, padre = animales.get(hijo_id), animales.get(padre_id)
    if padre is None:
        raise _error(f"{campo}.animal_id", "INVALID_VALUE", "El progenitor no existe o no es visible.", "La filiación es inválida.")

    motivos = []
    sexo_esperado = ROLES[rol]
    if padre.get("sexo") not in (sexo_esperado, None, "UNDETERMINED", "UNKNOWN"):
        raise GenealogyValidationError(
            "El sexo del progenitor no corresponde al rol.",
            [{"field": campo, "code": "INVALID_VALUE",
              "message": "Requiere una corrección documentada del sexo o de la filiación."}],
        )
    if padre.get("sexo") in (None, "UNDETERMINED", "UNKNOWN"):
        motivos.append("Sexo del progenitor sin determinar.")

    fecha_hijo, fecha_padre = (hijo or {}).get("fecha_nacimiento"), padre.get("fecha_nacimiento")
    if fecha_hijo and fecha_padre and fecha_padre >= fecha_hijo:
        exactas = (hijo or {}).get("nacimiento_exacto") and padre.get("nacimiento_exacto")
        if exactas:
            raise _error(campo, "OUT_OF_RANGE", "El progenitor nació después o el mismo día que la cría.", "La filiación es inválida.")
        motivos.append("Fechas estimadas incompatibles; requiere revisión.")

    return {"resultado": "REVIEW" if motivos else "OK", "motivos": motivos}


def pedigree(animal_id, animales, vinculos, ambito_ranchos, profundidad=PROFUNDIDAD):
    """Árbol para `GET A/genealogy/` en el formato que consume el móvil.

    `animales`: id → `{"folio", "nombre"?, "rancho_id", "externo"?}`.
    `vinculos`: `{"hijo_id", "rol", "progenitor_id"?, "certeza"}`.
    Los ancestros fuera de `ambito_ranchos` solo muestran su existencia y, si es
    externo documentado, emisor y folio externos; nunca datos de su rancho.
    """
    if type(profundidad) is not int or not 1 <= profundidad <= PROFUNDIDAD:
        raise _error("profundidad", "OUT_OF_RANGE", "Consulta de una a tres generaciones.", "La profundidad es inválida.")
    por_hijo = {}
    for v in vinculos:
        por_hijo[(v["hijo_id"], v["rol"])] = v

    nodos, enlaces = {}, []

    def visitar(hijo_id, nivel, linea):
        if nivel > profundidad:
            return
        for rol in ("MADRE", "PADRE"):
            v = por_hijo.get((hijo_id, rol))
            if v is None:
                continue
            padre_id = v.get("progenitor_id")
            if padre_id in linea:
                continue  # Ciclo en datos históricos: se corta sin repetir.
            enlaces.append({"hijo_id": hijo_id, "rol": rol, "progenitor_id": padre_id, "certeza": v.get("certeza", "UNKNOWN")})
            if padre_id and padre_id not in nodos:
                nodos[padre_id] = _public_node(padre_id, animales.get(padre_id, {}), ambito_ranchos)
            # La existencia del ancestro no autoriza consultar su filiación privada.
            if padre_id and nodos[padre_id]["accesible"]:
                visitar(padre_id, nivel + 1, linea | {padre_id})

    visitar(animal_id, 1, {animal_id})
    return {
        "animal_id": animal_id,
        "profundidad": profundidad,
        "nodos": list(nodos.values()),
        "vinculos": enlaces,
        "aviso": "Registro del rancho; no certifica parentesco, pureza ni consanguinidad.",
    }


def _public_node(animal_id, datos, ambito_ranchos):
    accesible = datos.get("rancho_id") in ambito_ranchos
    nodo = {"id": animal_id, "accesible": accesible}
    if accesible:
        nodo["folio"] = datos.get("folio")
        if datos.get("nombre"):
            nodo["nombre"] = datos["nombre"]
    if datos.get("externo"):
        nodo["externo"] = {"emisor": datos["externo"].get("emisor"), "folio": datos["externo"].get("folio")}
    return nodo
