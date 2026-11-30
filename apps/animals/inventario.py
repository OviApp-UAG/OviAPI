"""Inventario reconciliable por corte y filtros (RF-16, SRS §8.1 y §5.3; API-043).

Reglas que se respetan:
- Vivo al corte: entrada efectiva anterior o igual al corte y sin muerte,
  salida ni extravío efectivos anteriores o iguales.
- Borradores, posibles duplicados y altas anuladas no suman.
- Provisionales sí suman, pero se distinguen.
- Una transferencia pendiente no saca al animal.
- Extraviado no es muerto: sale del conteo de vivos y se muestra aparte.
- Cada total abre su lista y la conciliación cuadra:
  inicio + entradas − muertes − salidas − extravíos = final.
- Solo se ven estancias del rancho consultado; un filtro sin coincidencias
  devuelve lista vacía sin revelar otros ranchos.

La consulta real arma las estancias desde EstanciaAnimal, Animal y sus eventos.
"""

from datetime import timedelta

from .models import normalize_folio

FILTROS = ("sexo", "raza_codigo", "etapa", "condicion", "corral_id", "estado_registro", "folio")
NO_CUENTAN = {"DRAFT", "ANNULLED"}
SALIDAS = {"VENTA", "TRANSFERENCIA", "DONACION", "SACRIFICIO", "SALIDA"}


class InventoryValidationError(Exception):
    code = "VALIDATION_ERROR"

    def __init__(self, message, details=None):
        super().__init__(message)
        self.message = message
        self.details = details or []


def _counts(estancia):
    """Una estancia entra al inventario si no es borrador, anulada ni posible duplicado."""
    return estancia.get("estado_registro") not in NO_CUENTAN and not estancia.get("posible_duplicado") and estancia.get('suma_vivos', True)


def _ended_by(estancia, corte):
    """Devuelve 'MUERTE', 'SALIDA', 'EXTRAVIO' o None según lo ocurrido hasta el corte."""
    candidatos = []
    if estancia.get("muerte") and estancia["muerte"] <= corte:
        candidatos.append((estancia["muerte"], "MUERTE"))
    if estancia.get("salida") and estancia["salida"] <= corte and estancia.get("motivo_salida") in SALIDAS:
        candidatos.append((estancia["salida"], "SALIDA"))
    if estancia.get("extravio") and estancia["extravio"] <= corte:
        candidatos.append((estancia["extravio"], "EXTRAVIO"))
    return min(candidatos)[1] if candidatos else None


def alive_at(estancia, corte):
    return _counts(estancia) and estancia["entrada"] <= corte and _ended_by(estancia, corte) is None


def _validate_filters(filtros):
    desconocidos = sorted(set(filtros) - set(FILTROS))
    if desconocidos:
        raise InventoryValidationError(
            "Hay filtros no admitidos.",
            [{"field": f, "code": "INVALID_VALUE", "message": "Filtro no admitido."} for f in desconocidos],
        )
    limpios = {}
    for clave, valor in filtros.items():
        if isinstance(valor, (list, tuple, set)):
            raise InventoryValidationError(
                "Cada filtro admite un solo valor.",
                [{"field": clave, "code": "INVALID_FORMAT", "message": "Usa un solo valor."}],
            )
        if clave == "folio":
            try:
                valor = normalize_folio(valor)
            except Exception as exc:
                raise InventoryValidationError(
                    "El folio tiene un formato inválido.",
                    [{"field": "folio", "code": "INVALID_FORMAT", "message": "Usa de 1 a 20 caracteres alfanuméricos, guion o guion bajo."}],
                ) from exc
        limpios[clave] = valor
    return limpios


def _matches(estancia, filtros):
    for clave, valor in filtros.items():
        actual = estancia.get(clave)
        if clave == "folio" and actual is not None:
            actual = actual.strip().upper()
        if actual != valor:
            return False
    return True


def _unique_stays(estancias, rancho_id):
    """Una unión de consulta puede repetir filas; una estancia solo cuenta una vez.

    Reingresos en fechas distintas siguen siendo entradas distintas. Si la misma
    estancia trae datos contradictorios se informa en vez de elegir una versión.
    """
    vistas = {}
    for estancia in estancias:
        if estancia["rancho_id"] != rancho_id:
            continue
        clave = estancia.get("estancia_id") or (estancia["animal_id"], estancia["entrada"])
        if clave in vistas and vistas[clave] != estancia:
            raise InventoryValidationError("La estancia tiene datos contradictorios.")
        vistas[clave] = estancia
    return list(vistas.values())


def inventory_at(estancias, rancho_id, corte, filtros=None):
    """Vivos al corte en el rancho, con sus listas y separaciones."""
    filtros = _validate_filters(filtros or {})
    propias = _unique_stays(estancias, rancho_id)
    vivos = [e for e in propias if alive_at(e, corte) and _matches(e, filtros)]
    vistos = [e for e in propias if _matches(e, filtros) and e["entrada"] <= corte]

    def ids(lista):
        return sorted(e["animal_id"] for e in lista)

    return {
        "rancho_id": rancho_id,
        "corte": corte,
        "filtros": filtros,
        "vivos": len(vivos),
        "animales": ids(vivos),
        "provisionales": ids(e for e in vivos if e.get("estado_registro") != "COMPLETE"),
        "transferencia_pendiente": ids(e for e in vivos if e.get("transferencia_pendiente")),
        "extraviados": ids(e for e in vistos if _counts(e) and _ended_by(e, corte) == "EXTRAVIO"),
        "muertos": ids(e for e in vistos if _counts(e) and _ended_by(e, corte) == "MUERTE"),
        "salidos": ids(e for e in vistos if _counts(e) and _ended_by(e, corte) == "SALIDA"),
        "no_cuentan": {
            "posibles_duplicados": ids(e for e in vistos if e.get("posible_duplicado")),
            "anulados_o_borradores": ids(e for e in vistos if e.get("estado_registro") in NO_CUENTAN),
        },
    }


def reconcile(estancias, rancho_id, desde, hasta, filtros=None):
    """Conciliación del periodo: inicio + entradas − muertes − salidas − extravíos = final.

    También devuelve las identidades que estuvieron vivas en algún momento del
    periodo (denominador de la mortalidad general).
    """
    if hasta < desde:
        raise InventoryValidationError(
            "El periodo está invertido.",
            [{"field": "fecha_hasta", "code": "OUT_OF_RANGE", "message": "La fecha final debe ser igual o posterior a la inicial."}],
        )
    filtros = _validate_filters(filtros or {})
    propias = [e for e in _unique_stays(estancias, rancho_id) if _counts(e) and _matches(e, filtros)]
    vispera = desde - timedelta(days=1)

    inicio = [e for e in propias if alive_at(e, vispera)]
    entradas = [e for e in propias if desde <= e["entrada"] <= hasta]
    en_periodo = inicio + entradas

    def terminaron(tipo):
        return [e for e in en_periodo if _ended_by(e, hasta) == tipo and _ended_by(e, vispera) is None]

    muertes, salidas, extravios = terminaron("MUERTE"), terminaron("SALIDA"), terminaron("EXTRAVIO")
    final = [e for e in propias if alive_at(e, hasta)]

    por_motivo = {}
    for e in entradas:
        por_motivo[e.get("motivo_entrada", "OTRO")] = por_motivo.get(e.get("motivo_entrada", "OTRO"), 0) + 1

    calculado = len(inicio) + len(entradas) - len(muertes) - len(salidas) - len(extravios)
    if calculado != len(final):
        # No debería pasar; si pasa, se informa en lugar de ocultar la diferencia.
        raise InventoryValidationError(
            "La conciliación no cuadra.",
            [{"field": None, "code": "INVALID_VALUE", "message": f"Calculado {calculado}, contado {len(final)}."}],
        )

    return {
        "rancho_id": rancho_id,
        "desde": desde,
        "hasta": hasta,
        "inicio": len(inicio),
        "entradas": len(entradas),
        "entradas_por_motivo": dict(sorted(por_motivo.items())),
        "muertes": len(muertes),
        "salidas": len(salidas),
        "extravios": len(extravios),
        "final": len(final),
        "en_riesgo": len({e["animal_id"] for e in en_periodo}),
        "listas": {
            "muertes": sorted(e["animal_id"] for e in muertes),
            "salidas": sorted(e["animal_id"] for e in salidas),
            "extravios": sorted(e["animal_id"] for e in extravios),
        },
    }
