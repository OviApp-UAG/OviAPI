"""Pruebas de API-019: edad estimada y dimensiones de estado independientes."""

from datetime import date

from django.test import SimpleTestCase

from apps.animals.estado_animal import (
    ADULTO,
    CON_CRIAS_LACTANTES,
    DESCONOCIDA,
    ESTIMADA,
    EXACTA,
    FINALIZADO_POR_DESTETE,
    JOVEN,
    LACTANTE,
    MAYOR,
    POR_CONFIRMAR,
    RECRIA,
    SIN_CICLO,
    SIN_CRIAS_ACTIVAS,
    AnimalStateValidationError,
    animal_dimensions,
    compute_age,
    compute_mother_lactation,
    compute_stage,
    latest_aptitude,
    months_between,
)

HOY = date(2026, 11, 19)


class EdadTests(SimpleTestCase):
    def test_meses_cumplidos(self):
        self.assertEqual(months_between(date(2026, 5, 19), HOY), 6)
        self.assertEqual(months_between(date(2026, 5, 20), HOY), 5)
        self.assertEqual(months_between(date(2026, 1, 31), date(2026, 2, 28)), 1)

    def test_fecha_conocida_da_edad_exacta(self):
        edad = compute_age(HOY, fecha_nacimiento=date(2025, 11, 19))
        self.assertEqual(edad["meses"], 12)
        self.assertEqual(edad["precision"], EXACTA)
        self.assertEqual(edad["dias"], 365)

    def test_edad_aproximada_conserva_fecha_de_estimacion_y_no_es_exacta(self):
        edad = compute_age(HOY, edad_estimada={"edad_anios": 2, "edad_meses": 3, "fecha_estimacion": date(2026, 5, 19)})
        self.assertEqual(edad["meses"], 33)
        self.assertEqual(edad["precision"], ESTIMADA)
        self.assertEqual(edad["fecha_estimacion"], date(2026, 5, 19))
        self.assertIsNone(edad["dias"])

    def test_sin_datos_la_edad_es_desconocida(self):
        edad = compute_age(HOY)
        self.assertIsNone(edad["meses"])
        self.assertEqual(edad["precision"], DESCONOCIDA)

    def test_fecha_de_nacimiento_futura_se_rechaza(self):
        with self.assertRaises(AnimalStateValidationError):
            compute_age(HOY, fecha_nacimiento=date(2026, 12, 1))

    def test_estimacion_incompleta_se_rechaza(self):
        with self.assertRaises(AnimalStateValidationError) as error:
            compute_age(HOY, edad_estimada={"edad_anios": 1, "edad_meses": None, "fecha_estimacion": HOY})
        self.assertEqual(error.exception.details[0]["code"], "REQUIRED")

    def test_meses_fuera_de_rango_se_rechazan(self):
        with self.assertRaises(AnimalStateValidationError):
            compute_age(HOY, edad_estimada={"edad_anios": 1, "edad_meses": 12, "fecha_estimacion": HOY})

    def test_estimacion_futura_se_rechaza(self):
        with self.assertRaises(AnimalStateValidationError):
            compute_age(HOY, edad_estimada={"edad_anios": 1, "edad_meses": 0, "fecha_estimacion": date(2027, 1, 1)})


class EtapaTests(SimpleTestCase):
    def test_cria_no_destetada_no_cambia_de_etapa_solo_por_edad(self):
        resultado = self.etapa(date(2026, 4, 19), destetado=False, cria_conocida=True)
        self.assertEqual(resultado["etapa"], LACTANTE)

    def etapa(self, nacimiento, **kwargs):
        return compute_stage(compute_age(HOY, fecha_nacimiento=nacimiento), **kwargs)

    def test_cria_conocida_sin_destete_es_lactante(self):
        self.assertEqual(self.etapa(date(2026, 9, 1), destetado=False, cria_conocida=True)["etapa"], LACTANTE)

    def test_destetada_menor_de_6_meses_es_recria(self):
        self.assertEqual(self.etapa(date(2026, 8, 1), destetado=True)["etapa"], RECRIA)

    def test_umbrales_de_joven_adulto_y_mayor(self):
        self.assertEqual(self.etapa(date(2026, 5, 19))["etapa"], JOVEN)
        self.assertEqual(self.etapa(date(2025, 11, 20))["etapa"], JOVEN)
        self.assertEqual(self.etapa(date(2025, 11, 19))["etapa"], ADULTO)
        self.assertEqual(self.etapa(date(2020, 11, 20))["etapa"], ADULTO)
        self.assertEqual(self.etapa(date(2020, 11, 19))["etapa"], MAYOR)

    def test_comprado_menor_de_6_meses_sin_destete_conocido_queda_por_confirmar(self):
        etapa = self.etapa(date(2026, 8, 1), destetado=None, cria_conocida=False)
        self.assertIsNone(etapa["etapa"])
        self.assertTrue(etapa["por_confirmar"])

    def test_edad_estimada_marca_la_etapa_como_estimada(self):
        edad = compute_age(HOY, edad_estimada={"edad_anios": 3, "edad_meses": 0, "fecha_estimacion": HOY})
        etapa = compute_stage(edad)
        self.assertEqual(etapa["etapa"], ADULTO)
        self.assertTrue(etapa["estimada"])
        self.assertEqual(etapa["umbrales_version"], "1.0")

    def test_edad_desconocida_no_inventa_etapa(self):
        etapa = compute_stage(compute_age(HOY))
        self.assertIsNone(etapa["etapa"])
        self.assertTrue(etapa["por_confirmar"])

    def test_umbrales_versionados_se_pueden_cambiar(self):
        umbrales = {"version": "2.0", "recria_hasta_meses": 4, "joven_hasta_meses": 10, "adulto_hasta_meses": 60}
        etapa = compute_stage(compute_age(HOY, fecha_nacimiento=date(2026, 6, 1)), umbrales=umbrales)
        self.assertEqual(etapa["etapa"], JOVEN)
        self.assertEqual(etapa["umbrales_version"], "2.0")


class LactanciaTests(SimpleTestCase):
    def test_con_una_cria_activa_sin_destetar_esta_lactando(self):
        crias = [{"estado_inventario": "ACTIVE", "destetada": True}, {"estado_inventario": "ACTIVE", "destetada": False}]
        self.assertEqual(compute_mother_lactation(crias), CON_CRIAS_LACTANTES)

    def test_todas_las_activas_destetadas_finaliza_el_ciclo(self):
        crias = [{"estado_inventario": "ACTIVE", "destetada": True}, {"estado_inventario": "DEAD", "destetada": False}]
        self.assertEqual(compute_mother_lactation(crias), FINALIZADO_POR_DESTETE)

    def test_todas_muertas_pide_revision(self):
        crias = [{"estado_inventario": "DEAD", "destetada": False}, {"estado_inventario": "DEAD", "destetada": False}]
        self.assertEqual(compute_mother_lactation(crias), SIN_CRIAS_ACTIVAS)

    def test_comprada_sin_informacion_queda_por_confirmar(self):
        self.assertEqual(compute_mother_lactation([], {"motivo": "COMPRA", "situacion_lactancia": None}), POR_CONFIRMAR)

    def test_comprada_usa_la_situacion_declarada_al_ingreso(self):
        ingreso = {"motivo": "COMPRA", "situacion_lactancia": FINALIZADO_POR_DESTETE}
        self.assertEqual(compute_mother_lactation([], ingreso), FINALIZADO_POR_DESTETE)

    def test_situacion_declarada_desconocida_se_rechaza(self):
        with self.assertRaises(AnimalStateValidationError):
            compute_mother_lactation([], {"motivo": "COMPRA", "situacion_lactancia": "SECA"})

    def test_hembra_nacida_en_el_rancho_sin_crias_no_tiene_ciclo(self):
        self.assertEqual(compute_mother_lactation([]), SIN_CICLO)


class AptitudTests(SimpleTestCase):
    def test_corte_no_usa_evaluaciones_futuras_ni_anuladas(self):
        evaluaciones = [
            {"id": "previa", "fecha": date(2026, 1, 1), "resultado": "UNFIT"},
            {"id": "anulada", "fecha": date(2026, 5, 1), "resultado": "FIT", "anulada": True},
            {"id": "futura", "fecha": date(2027, 1, 1), "resultado": "FIT"},
        ]
        self.assertEqual(latest_aptitude(evaluaciones, HOY), {"aptitud": "UNFIT", "evaluacion_id": "previa"})

    def test_sin_evaluacion_es_no_evaluada_aunque_tenga_edad(self):
        self.assertEqual(latest_aptitude([])["aptitud"], "NOT_EVALUATED")

    def test_usa_la_evaluacion_mas_reciente(self):
        evaluaciones = [
            {"id": "e1", "fecha": date(2026, 1, 1), "resultado": "FIT"},
            {"id": "e2", "fecha": date(2026, 6, 1), "resultado": "REEVALUATION_REQUIRED"},
        ]
        self.assertEqual(latest_aptitude(evaluaciones), {"aptitud": "REEVALUATION_REQUIRED", "evaluacion_id": "e2"})


class DimensionesTests(SimpleTestCase):
    def test_dimensiones_independientes_gestante_y_en_tratamiento(self):
        dimensiones = animal_dimensions({
            "sexo": "FEMALE",
            "estado_inventario": "ACTIVE",
            "fecha_nacimiento": date(2023, 3, 10),
            "gestacion": "CONFIRMED",
            "sanidad": "IN_TREATMENT",
            "crias": [{"estado_inventario": "ACTIVE", "destetada": True}],
            "corral_id": "corral-2",
        }, HOY)
        self.assertEqual(dimensiones["etapa"]["etapa"], ADULTO)
        self.assertEqual(dimensiones["gestacion"], "CONFIRMED")
        self.assertEqual(dimensiones["sanidad"], "IN_TREATMENT")
        self.assertEqual(dimensiones["lactancia"], FINALIZADO_POR_DESTETE)
        self.assertEqual(dimensiones["aptitud_reproductiva"]["aptitud"], "NOT_EVALUATED")
        self.assertEqual(dimensiones["corral_id"], "corral-2")

    def test_valores_por_defecto_no_inventan_estados(self):
        dimensiones = animal_dimensions({"sexo": "MALE", "estado_inventario": "ACTIVE"}, HOY)
        self.assertEqual(dimensiones["gestacion"], "NO_DIAGNOSIS")
        self.assertEqual(dimensiones["sanidad"], "NO_ALERT")
        self.assertIsNone(dimensiones["lactancia"])
        self.assertIsNone(dimensiones["corral_id"])
        self.assertIsNone(dimensiones["etapa"]["etapa"])

    def test_macho_gestante_es_combinacion_imposible(self):
        with self.assertRaises(AnimalStateValidationError):
            animal_dimensions({"sexo": "MALE", "estado_inventario": "ACTIVE", "gestacion": "CONFIRMED"}, HOY)

    def test_macho_con_crias_es_combinacion_imposible(self):
        with self.assertRaises(AnimalStateValidationError):
            animal_dimensions({"sexo": "MALE", "estado_inventario": "ACTIVE",
                               "crias": [{"estado_inventario": "ACTIVE", "destetada": False}]}, HOY)

    def test_estado_de_inventario_fuera_de_catalogo_se_rechaza(self):
        with self.assertRaises(AnimalStateValidationError):
            animal_dimensions({"sexo": "FEMALE", "estado_inventario": "VENDIDO"}, HOY)

    def test_muerto_conserva_las_demas_dimensiones_sin_mezclarlas(self):
        dimensiones = animal_dimensions({
            "sexo": "FEMALE", "estado_inventario": "DEAD", "sanidad": "ISOLATED",
            "fecha_nacimiento": date(2024, 1, 1),
        }, HOY)
        self.assertEqual(dimensiones["estado_inventario"], "DEAD")
        self.assertEqual(dimensiones["sanidad"], "ISOLATED")
