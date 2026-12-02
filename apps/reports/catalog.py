from dataclasses import dataclass


@dataclass(frozen=True)
class IndicatorDefinition:
    code: str
    name: str
    unit: str
    formula: str
    financial: bool = False


# Closed catalog: codes are stable public identifiers for the eleven formulas in SRS 8.1.
INDICATORS = (
    IndicatorDefinition('INVENTARIO_VIVO_CORTE', 'Inventario vivo al corte', 'animal',
                        'Identidades activas con entrada efectiva y sin muerte o salida al corte'),
    IndicatorDefinition('PRENEZ_POR_CAMPANA', 'Preñez por campaña', '%',
                        '100 × hembras con gestación confirmada / hembras únicas expuestas'),
    IndicatorDefinition('PARTO_GESTACION_CONFIRMADA', 'Parto por gestación confirmada', '%',
                        '100 × episodios concluidos en parto / gestaciones confirmadas con seguimiento concluido'),
    IndicatorDefinition('PROLIFICIDAD', 'Prolificidad', 'crias/parto',
                        'Crías nacidas identificadas / partos válidos del periodo'),
    IndicatorDefinition('MORTINATALIDAD', 'Mortinatalidad', '%',
                        '100 × mortinatos / crías nacidas de la cohorte'),
    IndicatorDefinition('MORTALIDAD_PREDESTETE', 'Mortalidad de nacidos vivos antes del destete', '%',
                        '100 × nacidos vivos fallecidos antes del destete / nacidos vivos de la cohorte'),
    IndicatorDefinition('MORTALIDAD_GENERAL_PERIODO', 'Mortalidad general del periodo', '%',
                        '100 × muertes del periodo / identidades vivas en algún momento del periodo'),
    IndicatorDefinition('GANANCIA_DIARIA_PESO', 'Ganancia diaria de peso', 'kg/dia',
                        'Cambio de peso / días reales entre mediciones del mismo animal'),
    IndicatorDefinition('TASA_DESTETE_COHORTE', 'Tasa de destete por cohorte', '%',
                        '100 × destetados / nacidos vivos de la cohorte'),
    IndicatorDefinition('SALDO_CAJA_PERIODO', 'Saldo de caja del periodo', 'MXN',
                        'Ingresos cobrados − egresos pagados', financial=True),
    IndicatorDefinition('COSTO_ALIMENTARIO_PREVISTO', 'Costo alimentario previsto', 'MXN',
                        'Cantidad diaria × precio de fórmula × animales × días', financial=True),
)
BY_CODE = {item.code: item for item in INDICATORS}
CALCULATION_VERSION = '1.1'
