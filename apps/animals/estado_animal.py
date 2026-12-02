"""Edad estimada y dimensiones de estado independientes (RF-05, RF-15, RF-16; SRS §5.1 y §5.3).

Cada dimensión se calcula por separado: inventario, etapa, aptitud,
gestación, lactancia de la madre, sanidad y corral. Un animal puede estar
gestante y en tratamiento a la vez; una dimensión no se deduce de otra.

Reglas que se respetan:
- La edad aproximada conserva su fecha de estimación y se muestra como
  estimada; nunca se convierte en una fecha de nacimiento ficticia.
- Los umbrales de etapa son agrupaciones administrativas versionadas, no
  edades de pubertad, fertilidad o descarte.
- La aptitud reproductiva solo sale de una evaluación veterinaria.
- En animales comprados no se deduce lactancia por faltar un destete
  histórico: se usa lo declarado al ingreso o queda Por confirmar.
"""

from datetime import date

# Etapas (filtro `etapa` del contrato).
LACTANTE = "SUCKLING"
RECRIA = "REARING"
JOVEN = "YOUNG"
ADULTO = "ADULT"
MAYOR = "OLDER"

UMBRALES_ETAPA = {
    "version": "1.0",
    "recria_hasta_meses": 6,
    "joven_hasta_meses": 12,
    "adulto_hasta_meses": 72,
}

# Precisión de la edad.
EXACTA = "EXACT"
ESTIMADA = "ESTIMATED"
DESCONOCIDA = "UNKNOWN"

ESTADOS_INVENTARIO = {"ACTIVE", "TRANSFER_PENDING", "EXITED", "MISSING", "DEAD", "SLAUGHTERED", "ANNULLED"}
INVENTARIO_ACTIVO = {"ACTIVE", "TRANSFER_PENDING"}
APTITUDES = {"NOT_EVALUATED", "FIT", "UNFIT", "REEVALUATION_REQUIRED"}
GESTACIONES = {"NO_DIAGNOSIS", "EXPOSED", "CONFIRMED", "ENDED_BY_BIRTH", "ENDED_BY_LOSS"}
SANIDADES = {"NO_ALERT", "IN_TREATMENT", "ISOLATED", "REINTEGRATED"}

# Lactancia de la madre.
CON_CRIAS_LACTANTES = "NURSING"
FINALIZADO_POR_DESTETE = "ENDED_BY_WEANING"
SIN_CRIAS_ACTIVAS = "NO_ACTIVE_OFFSPRING_REVIEW"
POR_CONFIRMAR = "TO_CONFIRM"
SIN_CICLO = "NO_CYCLE"
LACTANCIAS_DECLARABLES = {CON_CRIAS_LACTANTES, FINALIZADO_POR_DESTETE, SIN_CRIAS_ACTIVAS, SIN_CICLO}


class AnimalStateValidationError(Exception):
    code = "VALIDATION_ERROR"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or []


def _error(field, code, message, general="Corrige los datos del animal."):
    return AnimalStateValidationError(general, [{"field": field, "code": code, "message": message}])


def months_between(inicio, fin):
    """Meses cumplidos entre dos fechas. Un 31 cuenta el mes hasta el último día del mes siguiente."""
    meses = (fin.year - inicio.year) * 12 + (fin.month - inicio.month)
    if fin.day < inicio.day and not _is_last_day(fin):
        meses -= 1
    return max(meses, 0)


def _is_last_day(dia):
    siguiente = date.fromordinal(dia.toordinal() + 1)
    return siguiente.month != dia.month


def compute_age(fecha_consulta, fecha_nacimiento=None, edad_estimada=None):
    """Edad en meses cumplidos con su precisión.

    `edad_estimada` es `{"edad_anios", "edad_meses", "fecha_estimacion"}` y se
    aportan juntos. Si hay fecha de nacimiento se usa esa (edad exacta).
    """
    if fecha_nacimiento is not None:
        if fecha_nacimiento > fecha_consulta:
            raise _error("fecha_nacimiento", "OUT_OF_RANGE", "La fecha de nacimiento no puede ser posterior a la consulta.")
        return {
            "meses": months_between(fecha_nacimiento, fecha_consulta),
            "dias": (fecha_consulta - fecha_nacimiento).days,
            "precision": EXACTA,
            "fecha_estimacion": None,
        }

    if not edad_estimada:
        return {"meses": None, "dias": None, "precision": DESCONOCIDA, "fecha_estimacion": None}

    anios = edad_estimada.get("edad_anios")
    meses = edad_estimada.get("edad_meses")
    fecha_estimacion = edad_estimada.get("fecha_estimacion")
    if anios is None or meses is None or fecha_estimacion is None:
        raise _error("edad_estimada", "REQUIRED", "Indica años, meses y fecha de estimación juntos.")
    if isinstance(anios, bool) or not isinstance(anios, int) or anios < 0:
        raise _error("edad_estimada.edad_anios", "OUT_OF_RANGE", "Usa un entero mayor o igual a 0.")
    if isinstance(meses, bool) or not isinstance(meses, int) or not 0 <= meses <= 11:
        raise _error("edad_estimada.edad_meses", "OUT_OF_RANGE", "Usa un entero de 0 a 11.")
    if fecha_estimacion > fecha_consulta:
        raise _error("edad_estimada.fecha_estimacion", "OUT_OF_RANGE", "La fecha de estimación no puede ser posterior a la consulta.")

    return {
        "meses": anios * 12 + meses + months_between(fecha_estimacion, fecha_consulta),
        "dias": None,  # No hay un día de nacimiento real que contar.
        "precision": ESTIMADA,
        "fecha_estimacion": fecha_estimacion,
    }


def compute_stage(edad, destetado=None, cria_conocida=False, umbrales=UMBRALES_ETAPA):
    """Etapa administrativa según la edad y el destete real.

    - Lactante: cría conocida aún sin destete registrado, independientemente de la edad.
    - Recría: destetada y menor de `recria_hasta_meses`.
    - Joven, Adulto y Mayor: por meses cumplidos.
    Un menor de 6 meses sin destete conocido que no nació en el rancho queda Por confirmar.
    """
    meses = edad["meses"]
    resultado = {"etapa": None, "estimada": edad["precision"] == ESTIMADA, "por_confirmar": False,
                 "umbrales_version": umbrales["version"]}
    if destetado is False and cria_conocida:
        return {**resultado, "etapa": LACTANTE}
    if meses is None:
        return {**resultado, "por_confirmar": True}

    if meses < umbrales["recria_hasta_meses"]:
        if destetado is True:
            etapa = RECRIA
        elif destetado is False and cria_conocida:
            etapa = LACTANTE
        else:
            return {**resultado, "por_confirmar": True}
    elif meses < umbrales["joven_hasta_meses"]:
        etapa = JOVEN
    elif meses < umbrales["adulto_hasta_meses"]:
        etapa = ADULTO
    else:
        etapa = MAYOR
    return {**resultado, "etapa": etapa}


def compute_mother_lactation(crias, ingreso=None):
    """Lactancia de la madre a partir de sus crías registradas en el ciclo actual.

    `crias`: lista de `{"estado_inventario", "destetada"}`.
    `ingreso`: `{"motivo": "COMPRA", "situacion_lactancia": código o None}` para animales comprados.
    """
    if not crias:
        if ingreso and ingreso.get("motivo") != "NACIMIENTO":
            declarada = ingreso.get("situacion_lactancia")
            if declarada is None:
                return POR_CONFIRMAR
            if declarada not in LACTANCIAS_DECLARABLES:
                raise _error("situacion_lactancia", "INVALID_VALUE", "Usa un estado de lactancia del catálogo.")
            return declarada
        return SIN_CICLO

    activas = [c for c in crias if c["estado_inventario"] in INVENTARIO_ACTIVO]
    if any(not c.get("destetada") for c in activas):
        return CON_CRIAS_LACTANTES
    if activas or any(c.get("destetada") for c in crias):
        return FINALIZADO_POR_DESTETE
    # Todas murieron o salieron antes del destete: revisión veterinaria, sin afirmar fin de leche.
    return SIN_CRIAS_ACTIVAS


def latest_aptitude(evaluaciones, fecha_consulta=None):
    """Aptitud de la evaluación veterinaria más reciente; sin evaluación queda No evaluada."""
    validas = [e for e in evaluaciones or [] if e.get("resultado") in APTITUDES
               and not e.get("anulada") and (fecha_consulta is None or e["fecha"] <= fecha_consulta)]
    if not validas:
        return {"aptitud": "NOT_EVALUATED", "evaluacion_id": None}
    ultimo_dia = max(e["fecha"] for e in validas)
    candidatas = [e for e in validas if e["fecha"] == ultimo_dia]
    usar_hora = all(e.get("hora") is not None for e in candidatas)
    ultima = max(candidatas, key=lambda e: (
        e["hora"] if usar_hora else None, e.get("registrada") is not None, e.get("registrada"),
        e.get("version", 1), e.get("id") or "",
    ))
    return {"aptitud": ultima["resultado"], "evaluacion_id": ultima.get("id")}


def animal_dimensions(animal, fecha_consulta):
    """Arma todas las dimensiones de un animal sin mezclarlas.

    `animal` contiene: `sexo`, `estado_inventario`, `fecha_nacimiento?`,
    `edad_estimada?`, `destetado?`, `cria_conocida?`, `evaluaciones?`,
    `gestacion?`, `crias?`, `ingreso?`, `sanidad?`, `corral_id?`.
    """
    inventario = animal.get("estado_inventario")
    if inventario not in ESTADOS_INVENTARIO:
        raise _error("estado_inventario", "INVALID_VALUE", "Usa un estado de inventario del catálogo.")
    gestacion = animal.get("gestacion") or "NO_DIAGNOSIS"
    if gestacion not in GESTACIONES:
        raise _error("gestacion", "INVALID_VALUE", "Usa un estado de gestación del catálogo.")
    sanidad = animal.get("sanidad") or "NO_ALERT"
    if sanidad not in SANIDADES:
        raise _error("sanidad", "INVALID_VALUE", "Usa un estado sanitario del catálogo.")

    sexo = animal.get("sexo")
    if sexo not in {"MALE", "FEMALE", "UNDETERMINED", "UNKNOWN"}:
        raise _error("sexo", "INVALID_VALUE", "Usa el código del catálogo de sexo.")
    if sexo == "MALE" and gestacion != "NO_DIAGNOSIS":
        raise _error("gestacion", "INVALID_VALUE", "Un macho no puede tener estado de gestación.")
    if sexo == "MALE" and animal.get("crias"):
        raise _error("crias", "INVALID_VALUE", "Las crías se ligan a la madre, no a un macho.")

    edad = compute_age(fecha_consulta, animal.get("fecha_nacimiento"), animal.get("edad_estimada"))
    etapa = compute_stage(edad, animal.get("destetado"), animal.get("cria_conocida", False))

    lactancia = None
    if sexo == "FEMALE":
        lactancia = compute_mother_lactation(animal.get("crias") or [], animal.get("ingreso"))

    return {
        "estado_inventario": inventario,
        "edad": edad,
        "etapa": etapa,
        "aptitud_reproductiva": latest_aptitude(animal.get("evaluaciones"), fecha_consulta),
        "gestacion": gestacion,
        "lactancia": lactancia,
        "sanidad": sanidad,
        "corral_id": animal.get("corral_id"),
    }
