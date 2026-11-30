"""Pruebas de API-012 con D4-INVIT (ACEPTACION §11.4.7)."""

from datetime import datetime, timedelta, timezone
from itertools import count
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

from django.test import SimpleTestCase

from apps.ranches.invitaciones import (
    ACCEPTED,
    CANCELLED,
    EXPIRED,
    PENDING,
    REJECTED,
    InvitationError,
    InvitationForbidden,
    InvitationService,
    InvitationStateConflict,
    normalize_phone,
)

CREADA = datetime(2026, 11, 8, 18, 0, tzinfo=timezone.utc)
TEL_104 = "+52 33 1000 0104"
PERMISOS_WORKER = {"animal.read", "measurement.capture", "reproduction.capture_event"}


class Reloj:
    def __init__(self):
        self.ahora = CREADA

    def __call__(self):
        return self.ahora


class InvitacionTests(SimpleTestCase):
    def test_coduenos_requieren_permiso_especifico_al_crear_y_aceptar(self):
        with self.assertRaises(InvitationForbidden):
            self.servicio.create("US-A", "A", TEL_104, "OWNER", {"animal.read"})
        self.concedibles[("US-A", "A")].add("vinculo.invite_co_owner")
        inv = self.servicio.create("US-A", "A", TEL_104, "OWNER", {"animal.read"})
        self.concedibles[("US-A", "A")].remove("vinculo.invite_co_owner")
        with self.assertRaises(InvitationForbidden):
            self.servicio.accept(inv.id, {"id": "US-104", "telefono_verificado": TEL_104})

    def test_aceptaciones_simultaneas_en_esta_instancia_solo_activan_una(self):
        inv = self.crear()
        barrera = Barrier(4)
        def aceptar(_):
            barrera.wait(timeout=5)
            try:
                self.servicio.accept(inv.id, {"id": "US-104", "telefono_verificado": TEL_104})
                return "aceptada"
            except InvitationStateConflict:
                return "conflicto"
        with ThreadPoolExecutor(max_workers=4) as executor:
            resultados = list(executor.map(aceptar, range(4)))
        self.assertEqual(resultados.count("aceptada"), 1)
        self.assertEqual(resultados.count("conflicto"), 3)

    def setUp(self):
        self.reloj = Reloj()
        self.concedibles = {("US-A", "A"): PERMISOS_WORKER | {"vinculo.manage_workers"}}
        self.miembros = {"A": {"US-A"}}
        contador = count(7001)
        self.servicio = InvitationService(
            autoridad=lambda emisor, rancho: self.concedibles.get((emisor, rancho), set()),
            miembros=lambda rancho: self.miembros.get(rancho, set()),
            reloj=self.reloj,
            generar_id=lambda: str(next(contador)),
        )

    def crear(self):
        return self.servicio.create("US-A", "A", TEL_104, "WORKER", PERMISOS_WORKER)

    def test_crea_pendiente_por_7_dias_por_canal_interno(self):
        inv = self.crear()
        self.assertEqual(inv.estado, PENDING)
        self.assertEqual(inv.telefono, "+523310000104")
        self.assertEqual(inv.vence, datetime(2026, 11, 15, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(inv.canal, "INTERNAL")
        self.assertEqual(inv.historial[0]["accion"], "CREATE")

    def test_d4_invit_aceptar_activa_vinculo_solo_en_a(self):
        self.crear()
        self.reloj.ahora = datetime(2026, 11, 9, 18, 0, tzinfo=timezone.utc)
        inv, vinculo = self.servicio.accept("7001", {"id": "US-104", "telefono_verificado": "+523310000104"})
        self.assertEqual(inv.estado, ACCEPTED)
        self.assertEqual(vinculo["rancho_id"], "A")
        self.assertEqual(vinculo["user_id"], "US-104")
        self.assertEqual(set(vinculo["permisos"]), PERMISOS_WORKER)

    def test_registrarse_no_acepta_en_automatico(self):
        self.crear()
        pendientes = self.servicio.pending_for("+52 33 1000 0104")
        self.assertEqual([i.id for i in pendientes], ["7001"])
        self.assertEqual(pendientes[0].estado, PENDING)

    def test_otro_telefono_no_acepta(self):
        self.crear()
        with self.assertRaises(InvitationForbidden):
            self.servicio.accept("7001", {"id": "US-B", "telefono_verificado": "+523399999999"})
        with self.assertRaises(InvitationForbidden):
            self.servicio.accept("7001", {"id": "US-104", "telefono_verificado": None})

    def test_emisor_sin_autoridad_al_aceptar_no_activa(self):
        self.crear()
        self.concedibles[("US-A", "A")] = set()
        with self.assertRaises(InvitationForbidden):
            self.servicio.accept("7001", {"id": "US-104", "telefono_verificado": TEL_104})

    def test_permisos_fuera_de_limite_no_se_conceden(self):
        with self.assertRaises(InvitationForbidden):
            self.servicio.create("US-A", "A", TEL_104, "WORKER", PERMISOS_WORKER | {"finance.close"})
        self.crear()
        self.concedibles[("US-A", "A")] = {"animal.read"}
        with self.assertRaises(InvitationForbidden):
            self.servicio.accept("7001", {"id": "US-104", "telefono_verificado": TEL_104})

    def test_al_vencer_o_despues_ya_no_se_acepta(self):
        self.crear()
        self.reloj.ahora = datetime(2026, 11, 15, 18, 0, tzinfo=timezone.utc)
        with self.assertRaises(InvitationStateConflict):
            self.servicio.accept("7001", {"id": "US-104", "telefono_verificado": TEL_104})
        self.assertEqual(self.servicio._get("7001").estado_en(self.reloj()), EXPIRED)

    def test_cancelada_no_se_acepta_y_solo_cancela_el_emisor(self):
        self.crear()
        with self.assertRaises(InvitationForbidden):
            self.servicio.cancel("7001", "US-OTRO", "no")
        self.assertEqual(self.servicio.cancel("7001", "US-A", "Error de número").estado, CANCELLED)
        with self.assertRaises(InvitationStateConflict):
            self.servicio.accept("7001", {"id": "US-104", "telefono_verificado": TEL_104})
        with self.assertRaises(InvitationStateConflict):
            self.servicio.cancel("7001", "US-A", "otra vez")

    def test_reenviar_da_nueva_vigencia_y_conserva_historial(self):
        self.crear()
        self.reloj.ahora = CREADA + timedelta(days=8)
        reenviada = self.servicio.resend("7001", "US-A")
        self.assertEqual(reenviada.estado, PENDING)
        self.assertEqual(reenviada.vence, CREADA + timedelta(days=15))
        self.assertEqual([h["accion"] for h in reenviada.historial], ["CREATE", "RESEND"])
        _, vinculo = self.servicio.accept("7001", {"id": "US-104", "telefono_verificado": TEL_104})
        self.assertEqual(vinculo["invitacion_id"], "7001")

    def test_no_hay_dos_pendientes_para_el_mismo_telefono(self):
        self.crear()
        with self.assertRaises(InvitationStateConflict):
            self.crear()

    def test_rechazar(self):
        self.crear()
        inv = self.servicio.reject("7001", {"id": "US-104", "telefono_verificado": TEL_104}, "No trabajo ahí")
        self.assertEqual(inv.estado, REJECTED)
        self.assertEqual(self.servicio.pending_for(TEL_104), [])

    def test_quien_ya_es_miembro_no_duplica_acceso(self):
        self.crear()
        self.miembros["A"].add("US-104")
        with self.assertRaises(InvitationStateConflict):
            self.servicio.accept("7001", {"id": "US-104", "telefono_verificado": TEL_104})

    def test_sin_permiso_de_invitar(self):
        with self.assertRaises(InvitationForbidden):
            self.servicio.create("US-W", "A", TEL_104, "WORKER", {"animal.read"})

    def test_el_perfil_restringe_los_permisos_aunque_el_emisor_los_tenga(self):
        with self.assertRaises(InvitationForbidden):
            self.servicio.create("US-A", "A", TEL_104, "WORKER", {"vinculo.manage_workers"})

    def test_reenviar_caducada_no_duplica_otra_pendiente(self):
        anterior = self.crear()
        self.reloj.ahora += timedelta(days=8)
        vigente = self.crear()
        with self.assertRaises(InvitationStateConflict):
            self.servicio.resend(anterior.id, "US-A")
        self.assertEqual([i.id for i in self.servicio.pending_for(TEL_104)], [vigente.id])


class TelefonoTests(SimpleTestCase):
    def test_normaliza_e164(self):
        self.assertEqual(normalize_phone("+52 (33) 1234-5678"), "+523312345678")
        with self.assertRaises(InvitationError):
            normalize_phone("0052 33 1234 5678")

    def test_rechaza_sin_codigo_de_pais_o_invalido(self):
        for valor in ("33 1234 5678", "+0123456789", "+52abc", "", None):
            with self.assertRaises(InvitationError):
                normalize_phone(valor)
