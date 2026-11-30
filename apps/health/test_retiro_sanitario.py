"""Pruebas de API-035: vigencia y avisos de retiro sanitario."""

from datetime import date
from dataclasses import replace
from uuid import UUID

from django.test import SimpleTestCase

from apps.health.retiro_sanitario import (
    CARNE,
    CONCLUIDO,
    EN_RETIRO,
    LECHE,
    NO_VERIFICADO,
    SIN_REGISTRO,
    WithdrawalValidationError,
    acknowledge_alerts,
    build_application,
    end_date,
    movement_alerts,
    withdrawal_status,
)


def aplicacion(id_, fecha, carne=None, leche=None, producto="P1", anulada=False):
    return build_application({
        "id": id_, "animal_id": "A1", "producto_id": producto, "producto_version": 1,
        "fecha": fecha, "retiro_carne_dias": carne, "retiro_leche_dias": leche, "anulada": anulada,
    })


class FinDeRetiroTests(SimpleTestCase):
    def test_fin_es_fecha_mas_dias(self):
        a = aplicacion("1", date(2026, 11, 1), carne=28, leche=5)
        self.assertEqual(end_date(a, CARNE), date(2026, 11, 29))
        self.assertEqual(end_date(a, LECHE), date(2026, 11, 6))

    def test_retiro_desconocido_no_tiene_fin(self):
        self.assertIsNone(end_date(aplicacion("1", date(2026, 11, 1)), CARNE))

    def test_cero_explicito_se_respeta(self):
        a = aplicacion("1", date(2026, 11, 1), carne=0, leche=0)
        self.assertEqual(end_date(a, CARNE), date(2026, 11, 1))


class EstadoTests(SimpleTestCase):
    def test_nueva_version_del_producto_no_acorta_un_retiro_previo(self):
        aplicaciones = [
            aplicacion("1", date(2026, 11, 1), carne=30),
            replace(aplicacion("2", date(2026, 11, 8), carne=1), producto_version=2),
        ]
        estado = withdrawal_status(aplicaciones, date(2026, 11, 15))
        self.assertEqual(estado[CARNE]["estado"], EN_RETIRO)
        self.assertEqual(estado[CARNE]["fin"], date(2026, 12, 1))

    def test_sin_aplicaciones_no_hay_registro_ni_aptitud(self):
        estado = withdrawal_status([], date(2026, 11, 10))
        self.assertEqual(estado[CARNE]["estado"], SIN_REGISTRO)
        self.assertIsNone(estado["apto_para_consumo"])

    def test_retiro_vigente_hasta_el_dia_de_fin_inclusive(self):
        aplicaciones = [aplicacion("1", date(2026, 11, 1), carne=10, leche=3)]
        self.assertEqual(withdrawal_status(aplicaciones, date(2026, 11, 11))[CARNE]["estado"], EN_RETIRO)
        self.assertEqual(withdrawal_status(aplicaciones, date(2026, 11, 12))[CARNE]["estado"], CONCLUIDO)
        self.assertEqual(withdrawal_status(aplicaciones, date(2026, 11, 5))[LECHE]["estado"], CONCLUIDO)

    def test_dato_desconocido_es_no_verificado_nunca_cero(self):
        estado = withdrawal_status([aplicacion("1", date(2026, 1, 1), carne=None, leche=2)], date(2026, 11, 10))
        self.assertEqual(estado[CARNE]["estado"], NO_VERIFICADO)
        self.assertIsNone(estado[CARNE]["fin"])
        self.assertEqual(estado[LECHE]["estado"], CONCLUIDO)

    def test_tratamientos_concurrentes_muestran_el_fin_mas_restrictivo_por_destino(self):
        aplicaciones = [
            aplicacion("1", date(2026, 11, 1), carne=30, leche=2, producto="P1"),
            aplicacion("2", date(2026, 11, 5), carne=10, leche=7, producto="P2"),
        ]
        estado = withdrawal_status(aplicaciones, date(2026, 11, 6))
        self.assertEqual(estado[CARNE]["fin"], date(2026, 12, 1))
        self.assertEqual(estado[CARNE]["aplicacion_mas_restrictiva"], "1")
        self.assertEqual(estado[LECHE]["fin"], date(2026, 11, 12))
        self.assertEqual(estado[LECHE]["aplicacion_mas_restrictiva"], "2")

    def test_desconocido_concurrente_domina_aunque_otro_tenga_fin(self):
        aplicaciones = [
            aplicacion("1", date(2026, 11, 1), carne=30, producto="P1"),
            aplicacion("2", date(2026, 11, 2), carne=None, producto="P2"),
        ]
        estado = withdrawal_status(aplicaciones, date(2026, 11, 3))
        self.assertEqual(estado[CARNE]["estado"], NO_VERIFICADO)
        self.assertEqual(estado[CARNE]["fin"], date(2026, 12, 1))
        self.assertEqual(estado[CARNE]["sin_dato"], ["2"])

    def test_nueva_aplicacion_del_mismo_producto_actualiza_el_fin(self):
        aplicaciones = [
            aplicacion("1", date(2026, 11, 1), carne=10),
            aplicacion("2", date(2026, 11, 8), carne=10),
        ]
        estado = withdrawal_status(aplicaciones, date(2026, 11, 15))
        self.assertEqual(estado[CARNE]["fin"], date(2026, 11, 18))
        self.assertEqual(estado[CARNE]["estado"], EN_RETIRO)

    def test_aplicacion_futura_no_cuenta_todavia(self):
        aplicaciones = [
            aplicacion("1", date(2026, 11, 1), carne=10),
            aplicacion("2", date(2026, 12, 1), carne=None),
        ]
        estado = withdrawal_status(aplicaciones, date(2026, 11, 5))
        self.assertEqual(estado[CARNE]["estado"], EN_RETIRO)
        self.assertEqual(estado[CARNE]["fin"], date(2026, 11, 11))

    def test_aplicacion_anulada_no_genera_retiro(self):
        estado = withdrawal_status([aplicacion("1", date(2026, 11, 1), carne=30, anulada=True)], date(2026, 11, 2))
        self.assertEqual(estado[CARNE]["estado"], SIN_REGISTRO)


class ValidacionTests(SimpleTestCase):
    def test_dias_negativos_se_rechazan(self):
        with self.assertRaises(WithdrawalValidationError) as error:
            aplicacion("1", date(2026, 11, 1), carne=-1)
        self.assertEqual(error.exception.details[0]["field"], "retiro_carne_dias")

    def test_dias_no_enteros_se_rechazan(self):
        with self.assertRaises(WithdrawalValidationError):
            aplicacion("1", date(2026, 11, 1), leche="5")

    def test_fecha_obligatoria(self):
        with self.assertRaises(WithdrawalValidationError):
            aplicacion("1", None, carne=5)


class AvisosDeMovimientoTests(SimpleTestCase):
    def test_aplicacion_de_otro_animal_no_genera_aviso(self):
        ajena = replace(aplicacion("ajena", date(2026, 11, 1), carne=30), animal_id="A2")
        self.assertEqual(movement_alerts("A1", [ajena], "VENTA", date(2026, 11, 10)), [])

    def test_nueva_aplicacion_invalida_reconocimiento_anterior(self):
        fecha = date(2026, 11, 10)
        anteriores = movement_alerts("A1", self.aplicaciones, "VENTA", fecha)
        nuevas = self.aplicaciones + [aplicacion("2", date(2026, 11, 8), carne=30)]
        actuales = movement_alerts("A1", nuevas, "VENTA", fecha)
        reconocidas = [{"alerta_id": a["alerta_id"], "version": a["version"]} for a in anteriores]
        with self.assertRaises(WithdrawalValidationError):
            acknowledge_alerts(actuales, reconocidas, "U1", "Venta")
        for aviso in actuales:
            UUID(aviso["alerta_id"])

    def setUp(self):
        self.aplicaciones = [aplicacion("1", date(2026, 11, 1), carne=30, leche=None)]

    def test_sacrificio_con_retiro_genera_avisos_por_destino(self):
        avisos = movement_alerts("A1", self.aplicaciones, "SACRIFICIO", date(2026, 11, 10))
        self.assertEqual([a["destino"] for a in avisos], [CARNE, LECHE])
        self.assertEqual(avisos[0]["estado"], EN_RETIRO)
        self.assertEqual(avisos[1]["estado"], NO_VERIFICADO)
        self.assertIn("no verificado", avisos[1]["mensaje"])

    def test_movimiento_sin_retiro_vigente_no_genera_aviso(self):
        aplicaciones = [aplicacion("1", date(2026, 1, 1), carne=10, leche=2)]
        self.assertEqual(movement_alerts("A1", aplicaciones, "VENTA", date(2026, 11, 10)), [])

    def test_otro_tipo_de_evento_no_genera_aviso(self):
        self.assertEqual(movement_alerts("A1", self.aplicaciones, "PESAJE", date(2026, 11, 10)), [])

    def test_reconocer_todos_los_avisos_deja_constancia_sin_autorizar(self):
        avisos = movement_alerts("A1", self.aplicaciones, "VENTA", date(2026, 11, 10))
        constancia = acknowledge_alerts(
            avisos,
            [{"alerta_id": a["alerta_id"], "version": a["version"]} for a in avisos],
            responsable_id="U1",
            motivo="Venta pactada antes del tratamiento",
            documentos=["doc-1"],
        )
        self.assertFalse(constancia["autorizacion_sanitaria"])
        self.assertEqual(constancia["responsable_id"], "U1")
        self.assertEqual(constancia["documentos"], ["doc-1"])

    def test_falta_reconocer_un_aviso(self):
        avisos = movement_alerts("A1", self.aplicaciones, "VENTA", date(2026, 11, 10))
        with self.assertRaises(WithdrawalValidationError) as error:
            acknowledge_alerts(avisos, [{"alerta_id": avisos[0]["alerta_id"], "version": avisos[0]["version"]}], "U1", "Venta")
        self.assertEqual(error.exception.details[0]["code"], "REQUIRED")

    def test_aviso_con_version_vieja_se_rechaza(self):
        avisos = movement_alerts("A1", self.aplicaciones, "VENTA", date(2026, 11, 10))
        reconocidas = [{"alerta_id": a["alerta_id"], "version": a["version"] + 1} for a in avisos]
        with self.assertRaises(WithdrawalValidationError):
            acknowledge_alerts(avisos, reconocidas, "U1", "Venta")

    def test_responsable_y_motivo_obligatorios_si_hay_avisos(self):
        avisos = movement_alerts("A1", self.aplicaciones, "VENTA", date(2026, 11, 10))
        reconocidas = [{"alerta_id": a["alerta_id"], "version": a["version"]} for a in avisos]
        with self.assertRaises(WithdrawalValidationError) as error:
            acknowledge_alerts(avisos, reconocidas, None, "  ")
        self.assertEqual({d["field"] for d in error.exception.details}, {"responsable_id", "motivo"})

    def test_sin_avisos_la_lista_vacia_es_valida(self):
        constancia = acknowledge_alerts([], [], None, "")
        self.assertEqual(constancia["avisos"], [])
        self.assertFalse(constancia["autorizacion_sanitaria"])
