"""Pruebas de API-041 con el conjunto sintético D4-NUT (ACEPTACION §11.4.5)."""

from decimal import Decimal

from django.test import SimpleTestCase

from apps.nutrition.nutricion import (
    ARRIBA_MAXIMO,
    CUMPLE,
    CUMPLIMIENTO_ARITMETICO,
    DEBAJO_MINIMO,
    DESCONOCIDO,
    INCUMPLE,
    NO_EVALUABLE,
    Componente,
    Ingrediente,
    NutritionValidationError,
    build_formula,
    compare_substitution,
    compute_composition,
    evaluate_formula,
)

A1 = Ingrediente.desde_datos({
    "id": "4001", "version": 1, "materia_seca": "0.90",
    "nutrientes": {"PROTEINA": "100", "ENERGIA": "10"}, "precio_mxn_kg_tco": "6.00",
})
B1 = Ingrediente.desde_datos({
    "id": "4002", "version": 1, "materia_seca": "0.90",
    "nutrientes": {"PROTEINA": "200", "ENERGIA": "12"}, "precio_mxn_kg_tco": "10.00",
})
C1 = Ingrediente.desde_datos({
    "id": "4003", "version": 1, "materia_seca": "0.90",
    "nutrientes": {"PROTEINA": "150", "ENERGIA": "11"}, "precio_mxn_kg_tco": "8.00",
})
B2_INCOMPLETO = Ingrediente.desde_datos({
    "id": "4002", "version": 2, "materia_seca": "0.90",
    "nutrientes": {"PROTEINA": "200", "ENERGIA": None}, "precio_mxn_kg_tco": "10.00",
})
CATALOGO = [A1, B1, C1, B2_INCOMPLETO]

PERFIL_QA = {
    "id": "4201",
    "version": 1,
    "limites": [
        {"nutriente_codigo": "PROTEINA", "unidad": "g/kg", "base": "DM", "minimo": "130", "maximo": "160"},
        {"nutriente_codigo": "ENERGIA", "unidad": "MJ/kg", "base": "DM", "minimo": "10.5", "maximo": "11.5"},
    ],
}


def formula(*partes):
    return [Componente(ingrediente, Decimal(fraccion)) for ingrediente, fraccion in partes]


class ComposicionTests(SimpleTestCase):
    def test_f_ab_reproduce_los_valores_del_srs(self):
        resultado = compute_composition(formula((A1, "0.60"), (B1, "0.40")), ["PROTEINA", "ENERGIA"])
        self.assertEqual(resultado["materia_seca"], Decimal("0.90"))
        self.assertEqual(resultado["nutrientes"]["PROTEINA"], Decimal("140"))
        self.assertEqual(resultado["nutrientes"]["ENERGIA"], Decimal("10.8"))
        self.assertEqual(resultado["costo_mxn_kg_tco"], Decimal("7.60"))

    def test_f_ac_reproduce_los_valores_del_srs(self):
        resultado = compute_composition(formula((A1, "0.60"), (C1, "0.40")), ["PROTEINA", "ENERGIA"])
        self.assertEqual(resultado["nutrientes"]["PROTEINA"], Decimal("120"))
        self.assertEqual(resultado["nutrientes"]["ENERGIA"], Decimal("10.4"))
        self.assertEqual(resultado["costo_mxn_kg_tco"], Decimal("6.80"))

    def test_dato_desconocido_no_se_convierte_en_cero(self):
        resultado = compute_composition(formula((A1, "0.60"), (B2_INCOMPLETO, "0.40")), ["PROTEINA", "ENERGIA"])
        self.assertEqual(resultado["nutrientes"]["PROTEINA"], Decimal("140"))
        self.assertIsNone(resultado["nutrientes"]["ENERGIA"])
        self.assertEqual(resultado["costo_mxn_kg_tco"], Decimal("7.60"))

    def test_precio_desconocido_deja_costo_sin_calcular(self):
        sin_precio = Ingrediente.desde_datos({
            "id": "4009", "version": 1, "materia_seca": "0.90", "nutrientes": {"PROTEINA": "100"},
        })
        resultado = compute_composition(formula((A1, "0.50"), (sin_precio, "0.50")), ["PROTEINA"])
        self.assertIsNone(resultado["costo_mxn_kg_tco"])

    def test_precio_cero_conocido_si_se_admite(self):
        gratis = Ingrediente.desde_datos({
            "id": "4010", "version": 1, "materia_seca": "0.90",
            "nutrientes": {"PROTEINA": "100"}, "precio_mxn_kg_tco": "0",
        })
        resultado = compute_composition(formula((A1, "0.50"), (gratis, "0.50")), ["PROTEINA"])
        self.assertEqual(resultado["costo_mxn_kg_tco"], Decimal("3.00"))

    def test_materia_seca_cero_no_calcula_nutrientes(self):
        agua = Ingrediente.desde_datos({
            "id": "4011", "version": 1, "materia_seca": "0",
            "nutrientes": {"PROTEINA": "0"}, "precio_mxn_kg_tco": "0",
        })
        resultado = compute_composition(formula((agua, "1")), ["PROTEINA"])
        self.assertEqual(resultado["materia_seca"], Decimal("0"))
        self.assertIsNone(resultado["nutrientes"]["PROTEINA"])


class ValidacionTests(SimpleTestCase):
    def test_materia_seca_y_precio_invalidos_no_producen_evaluacion(self):
        for cambio in ({"materia_seca": "1.5"}, {"materia_seca": "-0.1"},
                       {"precio_mxn_kg_tco": "-1"}, {"materia_seca": True}):
            with self.subTest(cambio=cambio), self.assertRaises(NutritionValidationError):
                Ingrediente.desde_datos({"id": "x", "version": 1, **cambio})

    def test_fraccion_no_finita_lanza_error_de_dominio(self):
        with self.assertRaises(NutritionValidationError):
            compute_composition(formula((A1, "NaN")), ["PROTEINA"])

    def test_f_110_se_rechaza_por_sumar_mas_de_uno(self):
        with self.assertRaises(NutritionValidationError) as error:
            compute_composition(formula((A1, "0.60"), (B1, "0.50")), ["PROTEINA"])
        self.assertEqual(error.exception.code, "VALIDATION_ERROR")
        self.assertEqual(error.exception.details[0]["code"], "OUT_OF_RANGE")
        self.assertIn("1.1", error.exception.details[0]["message"])

    def test_suma_dentro_de_tolerancia_se_admite(self):
        resultado = compute_composition(formula((A1, "0.6000004"), (B1, "0.4")), ["PROTEINA"])
        self.assertIsNotNone(resultado["nutrientes"]["PROTEINA"])

    def test_suma_fuera_de_tolerancia_se_rechaza(self):
        with self.assertRaises(NutritionValidationError):
            compute_composition(formula((A1, "0.600002"), (B1, "0.4")), ["PROTEINA"])

    def test_fraccion_negativa_o_cero_se_rechaza(self):
        with self.assertRaises(NutritionValidationError) as error:
            compute_composition(formula((A1, "1.2"), (B1, "-0.2")), ["PROTEINA"])
        self.assertIn("ingredientes[1].fraccion", {d["field"] for d in error.exception.details})

    def test_ingrediente_y_version_repetidos_se_rechazan(self):
        with self.assertRaises(NutritionValidationError) as error:
            compute_composition(formula((A1, "0.5"), (A1, "0.5")), ["PROTEINA"])
        self.assertEqual(error.exception.details[0]["code"], "ALREADY_EXISTS")

    def test_formula_vacia_se_rechaza(self):
        with self.assertRaises(NutritionValidationError):
            compute_composition([], ["PROTEINA"])

    def test_build_formula_rechaza_version_no_disponible(self):
        with self.assertRaises(NutritionValidationError):
            build_formula([{"ingrediente_id": "4002", "version": 9, "fraccion": "1"}], CATALOGO)

    def test_build_formula_usa_la_version_pedida(self):
        componentes = build_formula([
            {"ingrediente_id": "4001", "version": 1, "fraccion": "0.6"},
            {"ingrediente_id": "4002", "version": 2, "fraccion": "0.4"},
        ], CATALOGO)
        self.assertIs(componentes[1].ingrediente, B2_INCOMPLETO)

    def test_numero_no_finito_se_rechaza(self):
        with self.assertRaises(NutritionValidationError):
            Ingrediente.desde_datos({"id": "x", "version": 1, "materia_seca": "NaN"})


class EvaluacionTests(SimpleTestCase):
    def test_unidad_distinta_no_declara_cumplimiento(self):
        perfil = {"limites": [{"nutriente_codigo": "PROTEINA", "unidad": "%", "minimo": 1}]}
        resultado = evaluate_formula(formula((A1, "1")), perfil)
        self.assertEqual(resultado["resultado"], NO_EVALUABLE)
        self.assertEqual(resultado["limites"][0]["motivo"], "UNIDAD_NO_COMPARABLE")

    def test_analisis_del_contrato_con_unidades_incompatibles_no_se_mezcla(self):
        ingrediente = Ingrediente.desde_datos({
            "id": "x", "version": 1, "fraccion_ms": "0.9",
            "analisis": [{"nutriente_codigo": "PROTEINA", "valor": 10, "unidad": "%", "base": "DM"}],
        })
        resultado = evaluate_formula(formula((A1, "0.5"), (ingrediente, "0.5")), PERFIL_QA)
        self.assertEqual(resultado["resultado"], NO_EVALUABLE)
        self.assertIsNone(resultado["composicion"]["nutrientes"]["PROTEINA"])

    def test_perfil_sin_limites_conocidos_no_se_aprueba(self):
        perfil = {"limites": [{"nutriente_codigo": "PROTEINA", "unidad": "g/kg"}]}
        self.assertEqual(evaluate_formula(formula((A1, "1")), perfil)["resultado"], NO_EVALUABLE)

    def test_minimo_mayor_que_maximo_se_rechaza(self):
        perfil = {"limites": [{"nutriente_codigo": "PROTEINA", "minimo": 200, "maximo": 100}]}
        with self.assertRaises(NutritionValidationError):
            evaluate_formula(formula((A1, "1")), perfil)

    def test_f_ab_cumple_aritmeticamente_sin_aprobacion_profesional(self):
        evaluacion = evaluate_formula(formula((A1, "0.60"), (B1, "0.40")), PERFIL_QA)
        self.assertEqual(evaluacion["resultado"], CUMPLIMIENTO_ARITMETICO)
        self.assertEqual([l["resultado"] for l in evaluacion["limites"]], [CUMPLE, CUMPLE])
        self.assertFalse(evaluacion["aprobacion_profesional"])
        self.assertEqual(evaluacion["perfil"], {"id": "4201", "version": 1})

    def test_f_ac_incumple_ambos_minimos(self):
        evaluacion = evaluate_formula(formula((A1, "0.60"), (C1, "0.40")), PERFIL_QA)
        self.assertEqual(evaluacion["resultado"], INCUMPLE)
        self.assertEqual([l["resultado"] for l in evaluacion["incumplimientos"]], [DEBAJO_MINIMO, DEBAJO_MINIMO])

    def test_f_na_es_no_evaluable_aunque_la_proteina_cumpla(self):
        evaluacion = evaluate_formula(formula((A1, "0.60"), (B2_INCOMPLETO, "0.40")), PERFIL_QA)
        self.assertEqual(evaluacion["resultado"], NO_EVALUABLE)
        energia = next(l for l in evaluacion["limites"] if l["nutriente_codigo"] == "ENERGIA")
        self.assertEqual(energia["resultado"], DESCONOCIDO)
        self.assertIsNone(energia["valor"])

    def test_sin_perfil_es_no_evaluable(self):
        evaluacion = evaluate_formula(formula((A1, "0.60"), (B1, "0.40")))
        self.assertEqual(evaluacion["resultado"], NO_EVALUABLE)
        self.assertEqual(evaluacion["composicion"]["costo_mxn_kg_tco"], Decimal("7.60"))

    def test_base_no_comparable_no_declara_cumplimiento(self):
        perfil = {"id": "p", "version": 1, "limites": [
            {"nutriente_codigo": "PROTEINA", "base": "TCO", "minimo": "100"},
        ]}
        evaluacion = evaluate_formula(formula((A1, "0.60"), (B1, "0.40")), perfil)
        self.assertEqual(evaluacion["resultado"], NO_EVALUABLE)
        self.assertEqual(evaluacion["limites"][0]["motivo"], "BASE_NO_COMPARABLE")

    def test_maximo_excedido(self):
        perfil = {"id": "p", "version": 1, "limites": [{"nutriente_codigo": "PROTEINA", "base": "DM", "maximo": "130"}]}
        evaluacion = evaluate_formula(formula((A1, "0.60"), (B1, "0.40")), perfil)
        self.assertEqual(evaluacion["limites"][0]["resultado"], ARRIBA_MAXIMO)
        self.assertEqual(evaluacion["resultado"], INCUMPLE)

    def test_restriccion_de_ingrediente_se_evalua(self):
        perfil = {**PERFIL_QA, "restricciones_ingredientes": [{"ingrediente_id": "4002", "maximo_fraccion": "0.30"}]}
        evaluacion = evaluate_formula(formula((A1, "0.60"), (B1, "0.40")), perfil)
        self.assertEqual(evaluacion["resultado"], INCUMPLE)
        self.assertEqual(evaluacion["incumplimientos"][0]["ingrediente_id"], "4002")


class SustitucionTests(SimpleTestCase):
    def test_cambiar_b_por_c_muestra_ambas_versiones_y_la_diferencia(self):
        actual = formula((A1, "0.60"), (B1, "0.40"))
        comparacion = compare_substitution(actual, [{
            "ingrediente_origen_id": "4002", "version_origen": 1,
            "ingrediente_destino_id": "4003", "version_destino": 1, "fraccion": "0.40",
        }], CATALOGO, PERFIL_QA)

        self.assertEqual(comparacion["actual"]["resultado"], CUMPLIMIENTO_ARITMETICO)
        self.assertEqual(comparacion["propuesta"]["resultado"], INCUMPLE)
        self.assertEqual(comparacion["diferencia_costo_mxn_kg_tco"], Decimal("-0.80"))
        # La fórmula original se conserva intacta.
        self.assertIs(actual[1].ingrediente, B1)

    def test_sustitucion_que_rompe_la_suma_se_rechaza(self):
        with self.assertRaises(NutritionValidationError):
            compare_substitution(formula((A1, "0.60"), (B1, "0.40")), [{
                "ingrediente_origen_id": "4002", "version_origen": 1,
                "ingrediente_destino_id": "4003", "version_destino": 1, "fraccion": "0.50",
            }], CATALOGO, PERFIL_QA)

    def test_sustitucion_de_ingrediente_ausente_se_rechaza(self):
        with self.assertRaises(NutritionValidationError):
            compare_substitution(formula((A1, "0.60"), (B1, "0.40")), [{
                "ingrediente_origen_id": "4003", "version_origen": 1,
                "ingrediente_destino_id": "4002", "version_destino": 1, "fraccion": "0.40",
            }], CATALOGO, PERFIL_QA)

    def test_costo_desconocido_no_da_diferencia(self):
        sin_precio = Ingrediente.desde_datos({
            "id": "4012", "version": 1, "materia_seca": "0.90", "nutrientes": {"PROTEINA": "150", "ENERGIA": "11"},
        })
        comparacion = compare_substitution(formula((A1, "0.60"), (B1, "0.40")), [{
            "ingrediente_origen_id": "4002", "version_origen": 1,
            "ingrediente_destino_id": "4012", "version_destino": 1, "fraccion": "0.40",
        }], CATALOGO + [sin_precio], PERFIL_QA)
        self.assertIsNone(comparacion["diferencia_costo_mxn_kg_tco"])
