from datetime import date

from django.test import SimpleTestCase

from apps.animals.identificadores import (
    ALTA,
    APROBADA,
    APROBAR,
    CANCELADA,
    CHIP,
    MANEJO,
    RECHAZADA,
    RECHAZAR,
    RECTIFICACION,
    REPOSICION,
    RETIRADO,
    SINIIGA,
    Actor,
    IdentificationConflict,
    IdentificationError,
    IdentificationForbidden,
    IdentificationService,
    IdentificationStateConflict,
)

HOY = date(2026, 11, 29)
DUENO_A = Actor("dueno-a", "rancho-a", frozenset({"animals.edit"}), es_dueno=True)
TRABAJADOR_A = Actor("trabajador-a", "rancho-a", frozenset({"animals.view"}))
TECNICO_A = Actor("tecnico-a", "rancho-a", es_tecnico_competente=True)
DUENO_B = Actor("dueno-b", "rancho-b", frozenset({"animals.edit"}), es_dueno=True)


class FolioTests(SimpleTestCase):
    def setUp(self):
        self.servicio = IdentificationService()
        self.servicio.registrar_folio("animal-1", "rancho-a", " qa-a-001 ")
        self.servicio.registrar_folio("animal-2", "rancho-a", "QA-A-002")

    def test_a04_folio_normalizado_se_rechaza_en_a_y_se_permite_en_b(self):
        with self.assertRaises(IdentificationConflict):
            self.servicio.registrar_folio("animal-3", "rancho-a", "Qa-A-001")
        registro = self.servicio.registrar_folio("animal-4", "rancho-b", "QA-A-001")
        self.assertEqual(registro.valor, "QA-A-001")

    def test_rectificar_conserva_identidad_y_retira_el_anterior(self):
        nuevo = self.servicio.rectificar_folio(DUENO_A, "animal-1", "QA-A-010", "Error de captura", HOY)
        self.assertEqual(nuevo.animal_id, "animal-1")
        historial = self.servicio.historial_folios("animal-1")
        self.assertEqual([(f.valor, f.estado) for f in historial], [("QA-A-001", RETIRADO), ("QA-A-010", "ACTIVE")])
        self.assertEqual(historial[0].causa, "Error de captura")
        self.assertEqual(historial[0].retirado_en, HOY)

    def test_un_folio_retirado_no_se_reutiliza(self):
        self.servicio.rectificar_folio(DUENO_A, "animal-1", "QA-A-010", "Error de captura", HOY)
        with self.assertRaises(IdentificationConflict):
            self.servicio.rectificar_folio(DUENO_A, "animal-2", "qa-a-001", "Quiero ese folio", HOY)

    def test_rectificar_exige_permiso_y_motivo(self):
        with self.assertRaises(IdentificationForbidden):
            self.servicio.rectificar_folio(TRABAJADOR_A, "animal-1", "QA-A-010", "Error", HOY)
        with self.assertRaises(IdentificationError) as error:
            self.servicio.rectificar_folio(DUENO_A, "animal-1", "QA-A-010", "  ", HOY)
        self.assertEqual(error.exception.details[0]["field"], "motivo")

    def test_folio_con_caracteres_invalidos(self):
        with self.assertRaises(IdentificationError) as error:
            self.servicio.rectificar_folio(DUENO_A, "animal-1", "QA A/1", "Error", HOY)
        self.assertEqual(error.exception.details[0]["code"], "INVALID_FORMAT")


class IdentificadorTests(SimpleTestCase):
    def setUp(self):
        self.servicio = IdentificationService()

    def _alta_siniiga(self, animal="animal-1", valor="0012345678"):
        return self.servicio.solicitar(
            DUENO_A, animal, SINIIGA, ALTA, valor, "Arete oficial colocado", emisor="SINIIGA", evidence_ids=("foto-1",)
        )

    def test_siniiga_conserva_ceros_y_lo_aprueba_el_tecnico(self):
        solicitud = self._alta_siniiga()
        self.assertEqual(solicitud.valor_nuevo, "0012345678")
        resuelta = self.servicio.resolver(TECNICO_A, solicitud.id, 1, APROBAR, "Documento revisado", HOY)
        self.assertEqual(resuelta.estado, APROBADA)
        activo = self.servicio.activos("animal-1", SINIIGA)[0]
        self.assertEqual(activo.valor, "0012345678")
        self.assertFalse(activo.validado_por_gobierno)

    def test_el_dueno_no_resuelve_un_identificador_oficial(self):
        solicitud = self._alta_siniiga()
        with self.assertRaises(IdentificationForbidden):
            self.servicio.resolver(DUENO_A, solicitud.id, 1, APROBAR, "Yo lo apruebo", HOY)

    def test_arete_de_manejo_lo_confirma_el_dueno(self):
        solicitud = self.servicio.solicitar(DUENO_A, "animal-1", MANEJO, ALTA, "A-15", "Arete nuevo de manejo")
        resuelta = self.servicio.resolver(DUENO_A, solicitud.id, 1, APROBAR, "Confirmado", HOY)
        self.assertEqual(resuelta.estado, APROBADA)
        otra = self.servicio.solicitar(DUENO_A, "animal-2", MANEJO, ALTA, "A-16", "Arete nuevo")
        with self.assertRaises(IdentificationForbidden):
            self.servicio.resolver(DUENO_B, otra.id, 1, APROBAR, "De otro rancho", HOY)

    def test_oficial_exige_emisor_y_evidencia_o_motivo(self):
        with self.assertRaises(IdentificationError) as error:
            self.servicio.solicitar(DUENO_A, "animal-1", SINIIGA, ALTA, "001", "Arete oficial")
        self.assertEqual(error.exception.details[0]["field"], "emisor")
        with self.assertRaises(IdentificationError) as error:
            self.servicio.solicitar(DUENO_A, "animal-1", SINIIGA, ALTA, "001", "Arete oficial", emisor="SINIIGA")
        self.assertEqual(error.exception.details[0]["field"], "evidence_ids")
        solicitud = self.servicio.solicitar(
            DUENO_A, "animal-1", SINIIGA, ALTA, "001", "Arete oficial", emisor="SINIIGA", sin_evidencia_motivo="Se perdió la constancia"
        )
        self.assertEqual(solicitud.sin_evidencia_motivo, "Se perdió la constancia")

    def test_reposicion_retira_el_anterior_sin_borrarlo(self):
        alta = self._alta_siniiga()
        self.servicio.resolver(TECNICO_A, alta.id, 1, APROBAR, "Revisado", HOY)
        repo = self.servicio.solicitar(
            DUENO_A, "animal-1", SINIIGA, REPOSICION, "0099999999", "Arete dañado", emisor="SINIIGA", evidence_ids=("foto-2",)
        )
        self.assertEqual(repo.valor_anterior, "0012345678")
        self.servicio.resolver(TECNICO_A, repo.id, 1, APROBAR, "Reposición revisada", HOY)
        historial = self.servicio.historial("animal-1")
        self.assertEqual([(i.valor, i.estado) for i in historial], [("0012345678", RETIRADO), ("0099999999", "ACTIVE")])
        self.assertEqual(historial[0].causa, "Arete dañado")

    def test_un_oficial_no_se_asigna_a_dos_animales_ni_en_otro_rancho(self):
        alta = self._alta_siniiga()
        self.servicio.resolver(TECNICO_A, alta.id, 1, APROBAR, "Revisado", HOY)
        with self.assertRaises(IdentificationConflict) as error:
            self.servicio.solicitar(
                DUENO_B, "animal-b", SINIIGA, ALTA, "0012345678", "Arete oficial", emisor="SINIIGA", evidence_ids=("x",)
            )
        self.assertNotIn("animal-1", error.exception.message)

    def test_arete_de_manejo_es_unico_por_rancho_no_entre_ranchos(self):
        alta = self.servicio.solicitar(DUENO_A, "animal-1", MANEJO, ALTA, "15", "Arete de manejo")
        self.servicio.resolver(DUENO_A, alta.id, 1, APROBAR, "Confirmado", HOY)
        with self.assertRaises(IdentificationConflict):
            self.servicio.solicitar(DUENO_A, "animal-2", MANEJO, ALTA, "15", "Arete de manejo")
        otra = self.servicio.solicitar(DUENO_B, "animal-b", MANEJO, ALTA, "15", "Arete de manejo")
        self.assertEqual(otra.valor_nuevo, "15")

    def test_un_numero_retirado_no_pasa_a_otro_animal(self):
        alta = self.servicio.solicitar(DUENO_A, "animal-1", CHIP, ALTA, "985000000000001", "Chip colocado")
        self.servicio.resolver(TECNICO_A, alta.id, 1, APROBAR, "Revisado", HOY)
        rect = self.servicio.solicitar(DUENO_A, "animal-1", CHIP, RECTIFICACION, "985000000000002", "Se capturó mal")
        self.servicio.resolver(TECNICO_A, rect.id, 1, APROBAR, "Revisado", HOY)
        with self.assertRaises(IdentificationConflict):
            self.servicio.solicitar(DUENO_A, "animal-2", CHIP, ALTA, "985000000000001", "Chip colocado")

    def test_solo_el_dueno_pide_y_las_acciones_deben_cuadrar(self):
        with self.assertRaises(IdentificationForbidden):
            self.servicio.solicitar(TRABAJADOR_A, "animal-1", MANEJO, ALTA, "15", "Arete")
        with self.assertRaises(IdentificationStateConflict):
            self.servicio.solicitar(DUENO_A, "animal-1", MANEJO, REPOSICION, "15", "Arete perdido")

    def test_rechazo_cancelacion_y_version(self):
        solicitud = self.servicio.solicitar(DUENO_A, "animal-1", MANEJO, ALTA, "15", "Arete")
        with self.assertRaises(IdentificationStateConflict):
            self.servicio.solicitar(DUENO_A, "animal-1", MANEJO, ALTA, "16", "Otro arete")
        with self.assertRaises(IdentificationStateConflict):
            self.servicio.resolver(DUENO_A, solicitud.id, 99, RECHAZAR, "Versión vieja", HOY)
        rechazada = self.servicio.resolver(DUENO_A, solicitud.id, 1, RECHAZAR, "Número equivocado", HOY)
        self.assertEqual(rechazada.estado, RECHAZADA)
        self.assertEqual(self.servicio.activos("animal-1"), [])
        with self.assertRaises(IdentificationStateConflict):
            self.servicio.cancelar(DUENO_A, solicitud.id, 2)
        otra = self.servicio.solicitar(DUENO_A, "animal-1", MANEJO, ALTA, "16", "Otro arete")
        self.assertEqual(self.servicio.cancelar(DUENO_A, otra.id, 1).estado, CANCELADA)
