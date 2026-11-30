"""Pruebas de API-043 con D4-INV (ACEPTACION §11.4.3)."""

from datetime import date

from django.test import SimpleTestCase

from apps.animals.inventario import InventoryValidationError, inventory_at, reconcile

A, B = "rancho-A", "rancho-B"
DESDE, HASTA = date(2026, 11, 1), date(2026, 11, 15)


def estancia(n, rancho=A, **extra):
    base = {
        "animal_id": f"U{n}", "rancho_id": rancho, "folio": f"QA-A-{n - 1000:03d}",
        "entrada": date(2026, 10, 1), "motivo_entrada": "INICIAL", "estado_registro": "PROVISIONAL",
        "sexo": "FEMALE", "raza_codigo": "PELIBUEY", "corral_id": "c1",
    }
    base.update(extra)
    return base


def d4_inv():
    filas = [estancia(n) for n in range(1001, 1101)]
    filas += [estancia(n, entrada=date(2026, 11, 2), motivo_entrada="NACIMIENTO") for n in range(1101, 1111)]
    filas += [estancia(n, entrada=date(2026, 11, 3), motivo_entrada="COMPRA") for n in range(1111, 1116)]
    for fila in filas:
        if fila["animal_id"] in ("U1010", "U1101"):
            fila["muerte"] = date(2026, 11, 10)
        if fila["animal_id"] in ("U1020", "U1021", "U1022"):
            fila["salida"], fila["motivo_salida"] = date(2026, 11, 12), "DONACION"
    filas.append(estancia(1201, rancho=B, folio="QA-B-001"))
    return filas


class InventarioTests(SimpleTestCase):
    def test_filas_repetidas_no_duplican_animales_ni_conciliacion(self):
        filas = d4_inv()
        filas.append(dict(filas[0]))
        self.assertEqual(inventory_at(filas, A, HASTA)["vivos"], 110)
        self.assertEqual(reconcile(filas, A, DESDE, HASTA)["inicio"], 100)

    def test_d4_inv_da_110_vivos_al_corte(self):
        r = inventory_at(d4_inv(), A, HASTA)
        self.assertEqual(r["vivos"], 110)
        self.assertEqual(len(r["animales"]), 110)
        self.assertEqual(r["muertos"], ["U1010", "U1101"])
        self.assertEqual(r["salidos"], ["U1020", "U1021", "U1022"])

    def test_rancho_b_solo_ve_lo_suyo(self):
        r = inventory_at(d4_inv(), B, HASTA)
        self.assertEqual(r["animales"], ["U1201"])

    def test_evento_futuro_no_cambia_el_corte(self):
        filas = d4_inv()
        filas[10]["muerte"] = date(2026, 11, 16)  # U1011
        self.assertEqual(inventory_at(filas, A, HASTA)["vivos"], 110)
        self.assertEqual(inventory_at(filas, A, date(2026, 11, 16))["vivos"], 109)

    def test_duplicado_anulado_y_borrador_no_suman(self):
        filas = d4_inv() + [
            estancia(1900, posible_duplicado=True, estado_registro="UNDER_REVIEW"),
            estancia(1901, estado_registro="ANNULLED"),
            estancia(1902, estado_registro="DRAFT"),
        ]
        r = inventory_at(filas, A, HASTA)
        self.assertEqual(r["vivos"], 110)
        self.assertEqual(r["no_cuentan"]["posibles_duplicados"], ["U1900"])
        self.assertEqual(r["no_cuentan"]["anulados_o_borradores"], ["U1901", "U1902"])

    def test_transferencia_pendiente_no_saca(self):
        filas = d4_inv()
        filas[50]["transferencia_pendiente"] = True
        r = inventory_at(filas, A, HASTA)
        self.assertEqual(r["vivos"], 110)
        self.assertEqual(r["transferencia_pendiente"], ["U1051"])

    def test_extraviado_no_es_muerto_y_se_muestra_aparte(self):
        filas = d4_inv()
        filas[30]["extravio"] = date(2026, 11, 14)
        r = inventory_at(filas, A, HASTA)
        self.assertEqual(r["vivos"], 109)
        self.assertEqual(r["extraviados"], ["U1031"])
        self.assertNotIn("U1031", r["muertos"])

    def test_provisionales_suman_pero_se_distinguen(self):
        filas = d4_inv()
        for fila in filas[:40]:
            fila["estado_registro"] = "COMPLETE"
        r = inventory_at(filas, A, HASTA)
        self.assertEqual(r["vivos"], 110)
        # 40 completos, de los cuales U1010 murió y U1020–U1022 salieron: 36 vivos completos.
        self.assertEqual(len(r["provisionales"]), 110 - 36)

    def test_filtros_de_igualdad_y_folio_normalizado(self):
        filas = d4_inv()
        filas[0]["corral_id"] = "c9"
        self.assertEqual(inventory_at(filas, A, HASTA, {"corral_id": "c9"})["animales"], ["U1001"])
        self.assertEqual(inventory_at(filas, A, HASTA, {"folio": " qa-a-002 "})["animales"], ["U1002"])
        self.assertEqual(inventory_at(filas, A, HASTA, {"folio": "QA-B-001"})["animales"], [])

    def test_filtro_desconocido_o_con_varios_valores_se_rechaza(self):
        with self.assertRaises(InventoryValidationError):
            inventory_at(d4_inv(), A, HASTA, {"estado": "ACTIVE"})
        with self.assertRaises(InventoryValidationError):
            inventory_at(d4_inv(), A, HASTA, {"sexo": ["FEMALE", "MALE"]})
        with self.assertRaises(InventoryValidationError):
            inventory_at(d4_inv(), A, HASTA, {"folio": "con espacio"})


class ConciliacionTests(SimpleTestCase):
    def test_reingreso_no_duplica_vivos_pero_si_cuenta_otra_entrada(self):
        salida = estancia(1001, salida=date(2026, 11, 5), motivo_salida="TRANSFERENCIA")
        reingreso = estancia(1001, entrada=date(2026, 11, 10), motivo_entrada="TRANSFERENCIA")
        filas = [salida, reingreso]
        self.assertEqual(inventory_at(filas, A, HASTA)["vivos"], 1)
        r = reconcile(filas, A, DESDE, HASTA)
        self.assertEqual((r["inicio"], r["entradas"], r["salidas"], r["final"], r["en_riesgo"]), (1, 1, 1, 1, 1))

    def test_100_mas_10_mas_5_menos_2_menos_3(self):
        r = reconcile(d4_inv(), A, DESDE, HASTA)
        self.assertEqual((r["inicio"], r["entradas"], r["muertes"], r["salidas"], r["extravios"], r["final"]),
                         (100, 15, 2, 3, 0, 110))
        self.assertEqual(r["entradas_por_motivo"], {"COMPRA": 5, "NACIMIENTO": 10})
        self.assertEqual(r["en_riesgo"], 115)
        self.assertEqual(r["listas"]["salidas"], ["U1020", "U1021", "U1022"])

    def test_conciliacion_con_extravio(self):
        filas = d4_inv()
        filas[30]["extravio"] = date(2026, 11, 14)
        r = reconcile(filas, A, DESDE, HASTA)
        self.assertEqual((r["extravios"], r["final"]), (1, 109))

    def test_periodo_invertido(self):
        with self.assertRaises(InventoryValidationError):
            reconcile(d4_inv(), A, HASTA, DESDE)
