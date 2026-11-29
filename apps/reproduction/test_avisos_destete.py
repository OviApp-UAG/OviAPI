from datetime import date

from django.test import SimpleTestCase

from apps.reproduction.avisos_destete import (
    EN_FECHA,
    LACTANTE,
    PENDIENTE,
    PROXIMO,
    Cria,
    Miembro,
    WeaningAlertError,
    WeaningAlerts,
    fecha_prevista,
    momento,
)

NACIO = date(2026, 9, 1)  # 75 días después: 2026-11-15
DUENO = Miembro("dueno-a", "rancho-a", es_dueno=True)
ENCARGADO = Miembro("encargado-a", "rancho-a", frozenset({"weaning.capture"}))
LECTOR = Miembro("lector-a", "rancho-a", frozenset({"animals.view"}))
REVOCADO = Miembro("ex-a", "rancho-a", frozenset({"weaning.capture"}), vigente=False)
DE_B = Miembro("dueno-b", "rancho-b", es_dueno=True)
MIEMBROS = [DUENO, ENCARGADO, LECTOR, REVOCADO, DE_B]


class MomentoTests(SimpleTestCase):
    def test_referencia_inicial_de_75_dias(self):
        self.assertEqual(fecha_prevista(Cria("c1", "rancho-a", NACIO)), date(2026, 11, 15))

    def test_ventana_7_antes_en_fecha_y_despues(self):
        cria = Cria("c1", "rancho-a", NACIO)
        self.assertIsNone(momento(cria, date(2026, 11, 7)))
        self.assertEqual(momento(cria, date(2026, 11, 8)), PROXIMO)
        self.assertEqual(momento(cria, date(2026, 11, 14)), PROXIMO)
        self.assertEqual(momento(cria, date(2026, 11, 15)), EN_FECHA)
        self.assertEqual(momento(cria, date(2026, 11, 29)), PENDIENTE)

    def test_cada_cria_usa_su_referencia(self):
        cria = Cria("c1", "rancho-a", NACIO, dias_referencia=60)
        self.assertEqual(fecha_prevista(cria), date(2026, 10, 31))
        with self.assertRaises(WeaningAlertError):
            fecha_prevista(Cria("c2", "rancho-a", NACIO, dias_referencia=0))

    def test_sin_aviso_si_esta_destetada_muerta_o_sin_nacimiento_exacto(self):
        hoy = date(2026, 11, 20)
        for cria in (
            Cria("c1", "rancho-a", NACIO, destetada=True),
            Cria("c2", "rancho-a", NACIO, viva=False),
            Cria("c3", "rancho-a", None),
        ):
            with self.subTest(cria=cria.animal_id):
                self.assertIsNone(momento(cria, hoy))


class AvisosTests(SimpleTestCase):
    def setUp(self):
        self.avisos = WeaningAlerts()
        self.cria = Cria("c1", "rancho-a", NACIO)

    def test_llega_al_dueno_y_encargados_vigentes(self):
        [aviso] = self.avisos.actualizar([self.cria], MIEMBROS, date(2026, 11, 10))
        self.assertEqual(aviso.destinatarios, ("dueno-a", "encargado-a"))
        self.assertEqual(self.avisos.para("lector-a"), [])
        self.assertEqual(self.avisos.para("dueno-b"), [])

    def test_el_aviso_no_cambia_el_estado(self):
        self.avisos.actualizar([self.cria], MIEMBROS, date(2026, 11, 29))
        self.assertEqual(self.cria.etapa, LACTANTE)
        self.assertFalse(self.cria.destetada)

    def test_silenciar_es_por_persona_y_no_desteta(self):
        [aviso] = self.avisos.actualizar([self.cria], MIEMBROS, date(2026, 11, 15))
        self.avisos.silenciar("encargado-a", aviso.id)
        self.assertEqual(self.avisos.para("encargado-a"), [])
        self.assertEqual(len(self.avisos.para("dueno-a")), 1)
        self.assertEqual(self.cria.etapa, LACTANTE)
        [despues] = self.avisos.actualizar([self.cria], MIEMBROS, date(2026, 11, 16))
        self.assertEqual(despues.momento, PENDIENTE)
        self.assertIn("encargado-a", despues.silenciado_por)

    def test_al_registrar_el_destete_real_el_aviso_desaparece(self):
        self.avisos.actualizar([self.cria], MIEMBROS, date(2026, 11, 15))
        destetada = Cria("c1", "rancho-a", NACIO, destetada=True)
        self.assertEqual(self.avisos.actualizar([destetada], MIEMBROS, date(2026, 11, 16)), [])

    def test_no_se_silencia_un_aviso_ajeno(self):
        [aviso] = self.avisos.actualizar([self.cria], MIEMBROS, date(2026, 11, 15))
        with self.assertRaises(WeaningAlertError):
            self.avisos.silenciar("lector-a", aviso.id)
