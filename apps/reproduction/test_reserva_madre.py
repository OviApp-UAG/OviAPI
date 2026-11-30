"""Pruebas de API-023: reserva de madre con latido y liberación por vencimiento."""

import threading
from uuid import uuid4
from datetime import datetime, timedelta, timezone

from django.test import SimpleTestCase

from apps.reproduction.reserva_madre import (
    ACTIVA,
    VENCIDA,
    BirthReservationService,
    InMemoryReservationStore,
    Poseedor,
    ReservationConflict,
    ReservationForbidden,
    ReservationNotFound,
)

INICIO = datetime(2026, 11, 19, 12, 0, 0, tzinfo=timezone.utc)
CAPTURISTA = Poseedor("cuenta-4", "telefono-1")
OTRO = Poseedor("cuenta-5", "telefono-2")
MISMA_CUENTA_OTRO_TELEFONO = Poseedor("cuenta-4", "telefono-9")


class Reloj:
    def __init__(self):
        self.ahora = INICIO

    def __call__(self):
        return self.ahora

    def avanzar(self, segundos):
        self.ahora += timedelta(seconds=segundos)


class ReservaTests(SimpleTestCase):
    def test_uuid_y_texto_de_la_misma_madre_comparten_reserva(self):
        madre = uuid4()
        self.servicio.reserve(str(madre), CAPTURISTA)
        with self.assertRaises(ReservationConflict):
            self.servicio.reserve(madre, OTRO)

    def setUp(self):
        self.reloj = Reloj()
        contador = iter(range(1, 1000))
        self.servicio = BirthReservationService(
            InMemoryReservationStore(), self.reloj, generar_id=lambda: f"r{next(contador)}"
        )

    def test_reserva_dura_30_segundos_y_pide_latido_cada_10(self):
        reserva = self.servicio.reserve("madre-10", CAPTURISTA)
        self.assertEqual(reserva["expires_at"], INICIO + timedelta(seconds=30))
        self.assertEqual(reserva["heartbeat_seconds"], 10)
        self.assertEqual(reserva["status"], ACTIVA)

    def test_otra_persona_recibe_conflicto_mientras_esta_vigente(self):
        self.servicio.reserve("madre-10", CAPTURISTA)
        self.reloj.avanzar(29)
        with self.assertRaises(ReservationConflict) as error:
            self.servicio.reserve("madre-10", OTRO)
        self.assertEqual(error.exception.code, "STATE_CONFLICT")

    def test_otro_telefono_de_la_misma_cuenta_tambien_recibe_conflicto(self):
        self.servicio.reserve("madre-10", CAPTURISTA)
        with self.assertRaises(ReservationConflict):
            self.servicio.reserve("madre-10", MISMA_CUENTA_OTRO_TELEFONO)

    def test_otra_madre_no_queda_bloqueada(self):
        self.servicio.reserve("madre-10", CAPTURISTA)
        self.assertEqual(self.servicio.reserve("madre-11", OTRO)["madre_id"], "madre-11")

    def test_repetir_la_solicitud_no_crea_otra_reserva(self):
        primera = self.servicio.reserve("madre-10", CAPTURISTA)
        self.reloj.avanzar(5)
        segunda = self.servicio.reserve("madre-10", CAPTURISTA)
        self.assertEqual(primera["id"], segunda["id"])
        self.assertEqual(segunda["expires_at"], INICIO + timedelta(seconds=35))

    def test_latidos_cada_10_segundos_mantienen_la_reserva(self):
        reserva = self.servicio.reserve("madre-10", CAPTURISTA)
        for _ in range(6):
            self.reloj.avanzar(10)
            renovada = self.servicio.heartbeat(reserva["id"], CAPTURISTA)
        self.assertEqual(renovada["expires_at"], self.reloj.ahora + timedelta(seconds=30))
        with self.assertRaises(ReservationConflict):
            self.servicio.reserve("madre-10", OTRO)

    def test_cierre_forzoso_vence_30_segundos_despues_del_ultimo_latido(self):
        reserva = self.servicio.reserve("madre-10", CAPTURISTA)
        self.reloj.avanzar(10)
        self.servicio.heartbeat(reserva["id"], CAPTURISTA)
        # El teléfono se apaga: ya no llegan latidos.
        self.reloj.avanzar(29)
        with self.assertRaises(ReservationConflict):
            self.servicio.reserve("madre-10", OTRO)
        self.reloj.avanzar(1)
        self.assertEqual(self.servicio.reserve("madre-10", OTRO)["status"], ACTIVA)

    def test_latido_no_reactiva_una_reserva_vencida(self):
        reserva = self.servicio.reserve("madre-10", CAPTURISTA)
        self.reloj.avanzar(31)
        with self.assertRaises(ReservationConflict) as error:
            self.servicio.heartbeat(reserva["id"], CAPTURISTA)
        self.assertEqual(error.exception.details[0]["message"], VENCIDA)

    def test_latido_de_otro_poseedor_se_rechaza(self):
        reserva = self.servicio.reserve("madre-10", CAPTURISTA)
        with self.assertRaises(ReservationForbidden):
            self.servicio.heartbeat(reserva["id"], OTRO)

    def test_reserva_inexistente(self):
        with self.assertRaises(ReservationNotFound):
            self.servicio.heartbeat("no-existe", CAPTURISTA)

    def test_salir_libera_de_inmediato(self):
        reserva = self.servicio.reserve("madre-10", CAPTURISTA)
        self.servicio.release(reserva["id"], CAPTURISTA)
        self.assertEqual(self.servicio.reserve("madre-10", OTRO)["status"], ACTIVA)

    def test_liberar_dos_veces_no_falla_ni_suelta_otra_reserva(self):
        reserva = self.servicio.reserve("madre-10", CAPTURISTA)
        self.servicio.release(reserva["id"], CAPTURISTA)
        nueva = self.servicio.reserve("madre-10", OTRO)
        self.servicio.release(reserva["id"], CAPTURISTA)
        with self.assertRaises(ReservationConflict):
            self.servicio.reserve("madre-10", CAPTURISTA)
        self.assertEqual(nueva["status"], ACTIVA)

    def test_solo_el_poseedor_libera(self):
        reserva = self.servicio.reserve("madre-10", CAPTURISTA)
        with self.assertRaises(ReservationForbidden):
            self.servicio.release(reserva["id"], OTRO)

    def test_guardar_parto_consume_la_reserva_vigente(self):
        reserva = self.servicio.reserve("madre-10", CAPTURISTA)
        self.assertEqual(self.servicio.check_for_birth(reserva["id"], "madre-10", CAPTURISTA), reserva["id"])
        with self.assertRaises(ReservationConflict):
            self.servicio.check_for_birth(reserva["id"], "madre-10", CAPTURISTA)

    def test_guardar_parto_con_reserva_vencida_se_rechaza(self):
        reserva = self.servicio.reserve("madre-10", CAPTURISTA)
        self.reloj.avanzar(30)
        with self.assertRaises(ReservationConflict):
            self.servicio.check_for_birth(reserva["id"], "madre-10", CAPTURISTA)

    def test_guardar_parto_con_reserva_de_otra_madre_se_rechaza(self):
        reserva = self.servicio.reserve("madre-10", CAPTURISTA)
        with self.assertRaises(ReservationConflict):
            self.servicio.check_for_birth(reserva["id"], "madre-11", CAPTURISTA)

    def test_captura_offline_no_exige_reserva_central(self):
        self.assertIsNone(self.servicio.check_for_birth(None, "madre-10", CAPTURISTA))

    def test_continuar_borrador_pide_reserva_nueva_y_no_reusa_la_vencida(self):
        vieja = self.servicio.reserve("madre-10", CAPTURISTA)
        self.reloj.avanzar(120)
        continuar = self.servicio.resume_draft("madre-10", CAPTURISTA)
        self.assertEqual(continuar["resultado"], "RESERVED")
        self.assertNotEqual(continuar["reserva"]["id"], vieja["id"])

    def test_continuar_borrador_con_madre_ocupada_va_a_revision(self):
        self.servicio.reserve("madre-10", OTRO)
        continuar = self.servicio.resume_draft("madre-10", CAPTURISTA)
        self.assertEqual(continuar, {"resultado": "MATCH_REVIEW", "reserva": None})

    def test_dos_telefonos_a_la_vez_solo_uno_gana(self):
        resultados = []
        barrera = threading.Barrier(8)

        def intentar(numero):
            barrera.wait()
            try:
                self.servicio.reserve("madre-10", Poseedor(f"cuenta-{numero}", f"tel-{numero}"))
                resultados.append("ok")
            except ReservationConflict:
                resultados.append("conflicto")

        hilos = [threading.Thread(target=intentar, args=(n,)) for n in range(8)]
        for hilo in hilos:
            hilo.start()
        for hilo in hilos:
            hilo.join()
        self.assertEqual(resultados.count("ok"), 1)
        self.assertEqual(resultados.count("conflicto"), 7)
