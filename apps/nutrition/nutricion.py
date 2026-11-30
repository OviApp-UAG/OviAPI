"""Evaluación aritmética de fórmulas y sustituciones (RF-09, SRS §6.3).

Este módulo solo calcula. No guarda fórmulas, no aprueba dietas y no
recomienda alimento. Toda evaluación es aritmética: nunca equivale a una
validación profesional del veterinario o asesor de nutrición.

Convenciones:
- Las fracciones de la fórmula son de alimento tal como se suministra (TCO).
- El análisis de cada ingrediente está en base materia seca (DM).
- Un dato ausente (None) es desconocido; nunca se trata como cero.
"""

from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation

TOLERANCIA_SUMA = Decimal("0.000001")
BASE_DM = "DM"
# Unidades del formato interno usado por los ejemplos D4-NUT del SRS §6.3.
UNIDADES_INTERNAS = {"PROTEINA": "g/kg", "ENERGIA": "MJ/kg"}

# Resultado de cada límite del perfil.
CUMPLE = "MEETS"
DEBAJO_MINIMO = "BELOW_MIN"
ARRIBA_MAXIMO = "ABOVE_MAX"
DESCONOCIDO = "UNKNOWN"

# Resultado global de la evaluación.
CUMPLIMIENTO_ARITMETICO = "MEETS"
INCUMPLE = "DOES_NOT_MEET"
NO_EVALUABLE = "NOT_EVALUABLE"


class NutritionValidationError(Exception):
    code = "VALIDATION_ERROR"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or []


def _decimal(value, field_name):
    if value is None:
        return None
    if isinstance(value, bool):
        raise NutritionValidationError("Un booleano no es un dato numérico.", [
            {"field": field_name, "code": "INVALID_FORMAT", "message": "Usa un número finito."},
        ])
    if isinstance(value, float):
        value = str(value)
    try:
        number = Decimal(value)
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise NutritionValidationError(
            "Un dato numérico tiene un formato inválido.",
            [{"field": field_name, "code": "INVALID_FORMAT", "message": "Usa un número finito."}],
        ) from exc
    if not number.is_finite():
        raise NutritionValidationError(
            "Un dato numérico tiene un formato inválido.",
            [{"field": field_name, "code": "INVALID_FORMAT", "message": "Usa un número finito."}],
        )
    return number


@dataclass(frozen=True)
class Ingrediente:
    """Versión concreta de un ingrediente. Nunca se modifica: otra versión es otro objeto."""

    id: str
    version: int
    materia_seca: Decimal | None
    nutrientes: dict = field(default_factory=dict)
    precio_mxn_kg_tco: Decimal | None = None
    base: str = BASE_DM
    unidades: dict = field(default_factory=dict)
    bases_nutrientes: dict = field(default_factory=dict)

    def __post_init__(self):
        for nombre, valor in (("materia_seca", self.materia_seca),
                              ("precio_mxn_kg_tco", self.precio_mxn_kg_tco)):
            numero = _decimal(valor, nombre)
            if numero is not None and (numero < 0 or (nombre == "materia_seca" and numero > 1)):
                raise NutritionValidationError("El ingrediente tiene un valor fuera de rango.", [
                    {"field": nombre, "code": "OUT_OF_RANGE", "message": "Revisa el valor del ingrediente."},
                ])
            object.__setattr__(self, nombre, numero)
        nutrientes = {codigo: _decimal(valor, f"nutrientes.{codigo}") for codigo, valor in self.nutrientes.items()}
        if any(valor is not None and valor < 0 for valor in nutrientes.values()):
            raise NutritionValidationError("Un nutriente no puede ser negativo.")
        object.__setattr__(self, "nutrientes", nutrientes)

    @classmethod
    def desde_datos(cls, datos):
        nutrientes = {
            codigo: _decimal(valor, f"nutrientes.{codigo}")
            for codigo, valor in (datos.get("nutrientes") or {}).items()
        }
        unidades, bases = {}, {}
        # El contrato público usa análisis con unidad/base explícitas. El mapa
        # interno de D4-NUT se conserva sin convertir unidades implícitamente.
        if datos.get("analisis") is not None:
            nutrientes = {}
            grouped, seen = {}, set()
            for analisis in datos["analisis"]:
                codigo = analisis['nutriente_codigo']
                key = (codigo, analisis.get('unidad'), analisis.get('base'))
                if key in seen:
                    raise NutritionValidationError('El análisis repite nutriente, unidad y base.')
                seen.add(key)
                grouped.setdefault(codigo, []).append(analisis)
            for codigo, analyses in grouped.items():
                dm = [a for a in analyses if a.get('base') == BASE_DM]
                canonical = [a for a in dm if a.get('unidad') == UNIDADES_INTERNAS.get(codigo)]
                candidates = canonical or dm or analyses
                chosen = candidates[0] if len(candidates) == 1 else None
                nutrientes[codigo] = _decimal(chosen.get('valor'), f'analisis.{codigo}.valor') if chosen else None
                unidades[codigo] = chosen.get('unidad') if chosen else None
                bases[codigo] = chosen.get('base') if chosen else None
        return cls(
            id=str(datos["id"]),
            version=int(datos["version"]),
            materia_seca=_decimal(datos.get("fraccion_ms", datos.get("materia_seca")), "fraccion_ms"),
            nutrientes=nutrientes,
            precio_mxn_kg_tco=_decimal(datos.get("precio_mxn_kg_tco"), "precio_mxn_kg_tco"),
            base=datos.get("base", BASE_DM),
            unidades=unidades,
            bases_nutrientes=bases,
        )

    @property
    def clave(self):
        return (self.id, self.version)


@dataclass(frozen=True)
class Componente:
    ingrediente: Ingrediente
    fraccion: Decimal

    def __post_init__(self):
        object.__setattr__(self, "fraccion", _decimal(self.fraccion, "fraccion"))


def validate_formula(componentes):
    """Rechaza fórmulas vacías, repetidas, con fracciones no positivas o que no sumen 1."""
    detalles = []
    if not componentes:
        raise NutritionValidationError(
            "La fórmula necesita al menos un ingrediente.",
            [{"field": "ingredientes", "code": "REQUIRED", "message": "Agrega ingredientes con su fracción."}],
        )

    vistos = set()
    total = Decimal("0")
    for indice, componente in enumerate(componentes):
        campo = f"ingredientes[{indice}]"
        if componente.ingrediente.clave in vistos:
            detalles.append({"field": campo, "code": "ALREADY_EXISTS", "message": "Ingrediente y versión repetidos."})
        vistos.add(componente.ingrediente.clave)
        if componente.fraccion is None or not 0 < componente.fraccion <= 1:
            detalles.append({"field": f"{campo}.fraccion", "code": "OUT_OF_RANGE", "message": "La fracción debe ser mayor que 0 y menor o igual a 1."})
        else:
            total += componente.fraccion

    if detalles:
        raise NutritionValidationError("Corrige los ingredientes de la fórmula.", detalles)

    if abs(total - Decimal("1")) > TOLERANCIA_SUMA:
        raise NutritionValidationError(
            "Las fracciones deben sumar 1.",
            [{
                "field": "ingredientes",
                "code": "OUT_OF_RANGE",
                "message": f"La suma es {total.normalize()}; se admite 1 con tolerancia {TOLERANCIA_SUMA}.",
            }],
        )
    return total


def build_formula(entradas, ingredientes):
    """Convierte la entrada del contrato (`ingrediente_id`, `version`, `fraccion`) en componentes."""
    catalogo = {ing.clave: ing for ing in ingredientes}
    componentes = []
    for indice, entrada in enumerate(entradas):
        clave = (str(entrada["ingrediente_id"]), int(entrada["version"]))
        if clave not in catalogo:
            raise NutritionValidationError(
                "La fórmula usa un ingrediente o versión que no está disponible.",
                [{"field": f"ingredientes[{indice}]", "code": "INVALID_VALUE", "message": "Elige una versión visible del ingrediente."}],
            )
        componentes.append(Componente(catalogo[clave], _decimal(entrada["fraccion"], f"ingredientes[{indice}].fraccion")))
    validate_formula(componentes)
    return componentes


def compute_composition(componentes, nutrientes):
    """Calcula materia seca, nutrientes en base MS y costo por kg TCO.

    D = suma(x × d); nutriente = suma(x × d × p) / D; costo = suma(x × precio).
    Si falta un dato para cualquier ingrediente, ese resultado queda en None.
    """
    validate_formula(componentes)

    if any(c.ingrediente.materia_seca is None for c in componentes):
        materia_seca = None
    else:
        materia_seca = sum((c.fraccion * c.ingrediente.materia_seca for c in componentes), Decimal("0"))

    resultado_nutrientes = {}
    for codigo in nutrientes:
        valores = [c.ingrediente.nutrientes.get(codigo) for c in componentes]
        unidades = {c.ingrediente.unidades.get(codigo, UNIDADES_INTERNAS.get(codigo)) for c in componentes}
        comparable = all(c.ingrediente.bases_nutrientes.get(codigo, c.ingrediente.base) == BASE_DM for c in componentes)
        comparable = comparable and len(unidades) == 1 and None not in unidades
        if not materia_seca or not comparable or any(v is None for v in valores):
            resultado_nutrientes[codigo] = None
            continue
        aporte = sum(
            (c.fraccion * c.ingrediente.materia_seca * valor for c, valor in zip(componentes, valores)),
            Decimal("0"),
        )
        resultado_nutrientes[codigo] = aporte / materia_seca

    if any(c.ingrediente.precio_mxn_kg_tco is None for c in componentes):
        costo = None
    else:
        costo = sum((c.fraccion * c.ingrediente.precio_mxn_kg_tco for c in componentes), Decimal("0"))

    return {
        "materia_seca": materia_seca,
        "nutrientes": resultado_nutrientes,
        "costo_mxn_kg_tco": costo,
    }


def _evaluate_limit(limite, valor, unidad_composicion):
    minimo = _decimal(limite.get("minimo"), "minimo")
    maximo = _decimal(limite.get("maximo"), "maximo")
    if minimo is not None and maximo is not None and minimo > maximo:
        raise NutritionValidationError("El mínimo del perfil no puede superar su máximo.")
    base = limite.get("base", BASE_DM)
    respuesta = {
        "nutriente_codigo": limite["nutriente_codigo"],
        "unidad": limite.get("unidad", ""),
        "base": base,
        "minimo": minimo,
        "maximo": maximo,
        "valor": valor,
    }
    if base != BASE_DM:
        return {**respuesta, "valor": None, "resultado": DESCONOCIDO, "motivo": "BASE_NO_COMPARABLE"}
    if unidad_composicion is None or limite.get("unidad", unidad_composicion) != unidad_composicion:
        return {**respuesta, "valor": None, "resultado": DESCONOCIDO, "motivo": "UNIDAD_NO_COMPARABLE"}
    if minimo is None and maximo is None:
        return {**respuesta, "resultado": DESCONOCIDO, "motivo": "LIMITES_DESCONOCIDOS"}
    if valor is None:
        return {**respuesta, "resultado": DESCONOCIDO, "motivo": "DATO_DESCONOCIDO"}
    if minimo is not None and valor < minimo:
        return {**respuesta, "resultado": DEBAJO_MINIMO}
    if maximo is not None and valor > maximo:
        return {**respuesta, "resultado": ARRIBA_MAXIMO}
    return {**respuesta, "resultado": CUMPLE}


def _evaluate_restrictions(componentes, restricciones):
    fracciones = {}
    for componente in componentes:
        fracciones[componente.ingrediente.id] = fracciones.get(componente.ingrediente.id, Decimal("0")) + componente.fraccion

    resultados = []
    for restriccion in restricciones or []:
        fraccion = fracciones.get(str(restriccion["ingrediente_id"]), Decimal("0"))
        minimo = _decimal(restriccion.get("minimo_fraccion"), "minimo_fraccion")
        maximo = _decimal(restriccion.get("maximo_fraccion"), "maximo_fraccion")
        if minimo is not None and fraccion < minimo:
            resultado = DEBAJO_MINIMO
        elif maximo is not None and fraccion > maximo:
            resultado = ARRIBA_MAXIMO
        else:
            resultado = CUMPLE
        resultados.append({
            "ingrediente_id": str(restriccion["ingrediente_id"]),
            "fraccion": fraccion,
            "minimo_fraccion": minimo,
            "maximo_fraccion": maximo,
            "resultado": resultado,
        })
    return resultados


def evaluate_formula(componentes, perfil=None):
    """Evalúa una fórmula contra un perfil de requerimientos.

    Sin perfil, o con algún límite desconocido, el resultado global es
    No evaluable: no se declara cumplimiento validando solo lo que tiene datos.
    `aprobacion_profesional` siempre es False; aprobar es una acción del profesional.
    """
    limites = (perfil or {}).get("limites") or []
    composicion = compute_composition(componentes, [limite["nutriente_codigo"] for limite in limites])

    evaluados = []
    for limite in limites:
        codigo = limite["nutriente_codigo"]
        unidades = {c.ingrediente.unidades.get(codigo, UNIDADES_INTERNAS.get(codigo)) for c in componentes}
        unidad = next(iter(unidades)) if len(unidades) == 1 else None
        evaluados.append(_evaluate_limit(limite, composicion["nutrientes"].get(codigo), unidad))
    restricciones = _evaluate_restrictions(componentes, (perfil or {}).get("restricciones_ingredientes"))
    todos = evaluados + restricciones

    if not limites:
        global_ = NO_EVALUABLE
    elif any(r["resultado"] == DESCONOCIDO for r in todos):
        global_ = NO_EVALUABLE
    elif all(r["resultado"] == CUMPLE for r in todos):
        global_ = CUMPLIMIENTO_ARITMETICO
    else:
        global_ = INCUMPLE

    return {
        "ingredientes": [
            {"ingrediente_id": c.ingrediente.id, "version": c.ingrediente.version, "fraccion": c.fraccion}
            for c in componentes
        ],
        "perfil": {"id": perfil.get("id"), "version": perfil.get("version")} if perfil else None,
        "composicion": composicion,
        "limites": evaluados,
        "restricciones_ingredientes": restricciones,
        "incumplimientos": [r for r in todos if r["resultado"] in (DEBAJO_MINIMO, ARRIBA_MAXIMO)],
        "resultado": global_,
        "aprobacion_profesional": False,
    }


def apply_substitutions(componentes, sustituciones, ingredientes):
    """Devuelve una propuesta nueva; la fórmula original no se modifica."""
    catalogo = {ing.clave: ing for ing in ingredientes}
    propuesta = list(componentes)

    for indice, sustitucion in enumerate(sustituciones):
        campo = f"sustituciones[{indice}]"
        origen = (str(sustitucion["ingrediente_origen_id"]), int(sustitucion["version_origen"]))
        destino = (str(sustitucion["ingrediente_destino_id"]), int(sustitucion["version_destino"]))
        posicion = next((i for i, c in enumerate(propuesta) if c.ingrediente.clave == origen), None)
        if posicion is None:
            raise NutritionValidationError(
                "La sustitución refiere un ingrediente que no está en la fórmula.",
                [{"field": f"{campo}.ingrediente_origen_id", "code": "INVALID_VALUE", "message": "Elige un ingrediente y versión de la fórmula."}],
            )
        if destino not in catalogo:
            raise NutritionValidationError(
                "La sustitución usa un ingrediente o versión que no está disponible.",
                [{"field": f"{campo}.ingrediente_destino_id", "code": "INVALID_VALUE", "message": "Elige una versión visible del ingrediente."}],
            )
        fraccion = _decimal(sustitucion["fraccion"], f"{campo}.fraccion")
        propuesta[posicion] = Componente(catalogo[destino], fraccion)

    validate_formula(propuesta)
    return propuesta


def compare_substitution(componentes, sustituciones, ingredientes, perfil=None):
    """Evalúa la fórmula actual y la propuesta, y muestra la diferencia de costo."""
    actual = evaluate_formula(componentes, perfil)
    propuesta = evaluate_formula(apply_substitutions(componentes, sustituciones, ingredientes), perfil)

    costo_actual = actual["composicion"]["costo_mxn_kg_tco"]
    costo_propuesta = propuesta["composicion"]["costo_mxn_kg_tco"]
    diferencia = None if costo_actual is None or costo_propuesta is None else costo_propuesta - costo_actual

    return {
        "actual": actual,
        "propuesta": propuesta,
        "diferencia_costo_mxn_kg_tco": diferencia,
    }
