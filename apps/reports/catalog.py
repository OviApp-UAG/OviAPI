from dataclasses import dataclass


@dataclass(frozen=True)
class IndicatorDefinition:
    code: str
    name: str
    unit: str
    financial: bool = False


# Closed catalog: codes are stable public identifiers for the eleven formulas in SRS 8.1.
INDICATORS = (
    IndicatorDefinition('INVENTARIO_VIVO_CORTE', 'Inventario vivo al corte', 'animal'),
    IndicatorDefinition('PRENEZ_POR_CAMPANA', 'Preñez por campaña', '%'),
    IndicatorDefinition('PARTO_GESTACION_CONFIRMADA', 'Parto por gestación confirmada', '%'),
    IndicatorDefinition('PROLIFICIDAD', 'Prolificidad', 'crias/parto'),
    IndicatorDefinition('MORTINATALIDAD', 'Mortinatalidad', '%'),
    IndicatorDefinition('MORTALIDAD_PREDESTETE', 'Mortalidad de nacidos vivos antes del destete', '%'),
    IndicatorDefinition('MORTALIDAD_GENERAL_PERIODO', 'Mortalidad general del periodo', '%'),
    IndicatorDefinition('GANANCIA_DIARIA_PESO', 'Ganancia diaria de peso', 'kg/dia'),
    IndicatorDefinition('TASA_DESTETE_COHORTE', 'Tasa de destete por cohorte', '%'),
    IndicatorDefinition('SALDO_CAJA_PERIODO', 'Saldo de caja del periodo', 'MXN', financial=True),
    IndicatorDefinition('COSTO_ALIMENTARIO_PREVISTO', 'Costo alimentario previsto', 'MXN', financial=True),
)
BY_CODE = {item.code: item for item in INDICATORS}
CALCULATION_VERSION = '1.0'
