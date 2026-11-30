"""Pruebas de API-018: genealogía y controles de filiación."""

from datetime import date

from django.test import SimpleTestCase

from apps.animals.genealogia import GenealogyValidationError, check_parentage, pedigree, validate_parent_shape

ANIMALES = {
    "cria": {"sexo": "FEMALE", "fecha_nacimiento": date(2026, 6, 1), "nacimiento_exacto": True},
    "madre": {"sexo": "FEMALE", "fecha_nacimiento": date(2024, 1, 1), "nacimiento_exacto": True},
    "abuela": {"sexo": "FEMALE", "fecha_nacimiento": date(2021, 1, 1), "nacimiento_exacto": True},
    "macho": {"sexo": "MALE", "fecha_nacimiento": date(2023, 1, 1), "nacimiento_exacto": True},
    "joven": {"sexo": "FEMALE", "fecha_nacimiento": date(2026, 7, 1), "nacimiento_exacto": True},
    "estimada": {"sexo": "FEMALE", "fecha_nacimiento": date(2026, 7, 1), "nacimiento_exacto": False},
    "sin_sexo": {"sexo": "UNDETERMINED", "fecha_nacimiento": date(2023, 1, 1), "nacimiento_exacto": True},
}
VINCULOS = [
    {"hijo_id": "cria", "rol": "MADRE", "progenitor_id": "madre"},
    {"hijo_id": "madre", "rol": "MADRE", "progenitor_id": "abuela"},
]


class FormaTests(SimpleTestCase):
    def test_referencia_externa_por_id_y_certeza_del_contrato(self):
        self.assertEqual(validate_parent_shape({
            "tipo": "EXTERNAL", "referencia_externa_id": "ref-1", "certeza": "DOCUMENTED",
        }), "EXTERNAL")
        with self.assertRaises(GenealogyValidationError):
            validate_parent_shape({"tipo": "UNKNOWN", "motivo": "Sin datos", "certeza": "GENETICALLY_VERIFIED"})

    def test_presunto_no_admite_dos_identidades(self):
        with self.assertRaises(GenealogyValidationError):
            validate_parent_shape({
                "tipo": "PRESUMED", "animal_id": "x",
                "referencia_externa": {"emisor": "Asoc", "folio": "E1"},
            })

    def test_formas_validas(self):
        self.assertEqual(validate_parent_shape({"tipo": "INTERNAL", "animal_id": "x"}), "INTERNAL")
        self.assertEqual(validate_parent_shape({"tipo": "EXTERNAL", "referencia_externa": {"emisor": "Asoc", "folio": "E1"}}), "EXTERNAL")
        self.assertEqual(validate_parent_shape({"tipo": "PRESUMED", "animal_id": "x"}), "PRESUMED")
        self.assertEqual(validate_parent_shape({"tipo": "UNKNOWN", "motivo": "Comprado sin registro"}), "UNKNOWN")

    def test_formas_invalidas(self):
        casos = [
            {"tipo": "INTERNAL"},
            {"tipo": "INTERNAL", "animal_id": "x", "referencia_externa": {"emisor": "a", "folio": "b"}},
            {"tipo": "EXTERNAL", "animal_id": "x", "referencia_externa": {"emisor": "a", "folio": "b"}},
            {"tipo": "EXTERNAL", "referencia_externa": {"emisor": "a"}},
            {"tipo": "PRESUMED"},
            {"tipo": "UNKNOWN"},
            {"tipo": "UNKNOWN", "animal_id": "x", "motivo": "m"},
            {"tipo": "OTRO"},
        ]
        for caso in casos:
            with self.assertRaises(GenealogyValidationError, msg=str(caso)):
                validate_parent_shape(caso)


class FiliacionTests(SimpleTestCase):
    def test_madre_valida(self):
        r = check_parentage("joven", "MADRE", {"tipo": "INTERNAL", "animal_id": "madre"}, ANIMALES, VINCULOS)
        self.assertEqual(r, {"resultado": "OK", "motivos": []})

    def test_propio_progenitor_se_rechaza(self):
        with self.assertRaises(GenealogyValidationError):
            check_parentage("madre", "MADRE", {"tipo": "INTERNAL", "animal_id": "madre"}, ANIMALES, VINCULOS)

    def test_ciclo_se_rechaza(self):
        # La abuela no puede tener como madre a su nieta.
        with self.assertRaises(GenealogyValidationError) as error:
            check_parentage("abuela", "MADRE", {"tipo": "INTERNAL", "animal_id": "cria"}, ANIMALES, VINCULOS)
        self.assertIn("ciclo", error.exception.details[0]["message"])

    def test_progenitor_nacido_despues_con_fechas_exactas_se_rechaza(self):
        with self.assertRaises(GenealogyValidationError):
            check_parentage("cria", "MADRE", {"tipo": "INTERNAL", "animal_id": "joven"}, ANIMALES, [])

    def test_fechas_estimadas_incompatibles_van_a_revision(self):
        r = check_parentage("cria", "MADRE", {"tipo": "INTERNAL", "animal_id": "estimada"}, ANIMALES, [])
        self.assertEqual(r["resultado"], "REVIEW")

    def test_sexo_incompatible_exige_correccion_documentada(self):
        with self.assertRaises(GenealogyValidationError) as error:
            check_parentage("cria", "MADRE", {"tipo": "INTERNAL", "animal_id": "macho"}, ANIMALES, [])
        self.assertIn("corrección documentada", error.exception.details[0]["message"])

    def test_sexo_sin_determinar_va_a_revision(self):
        r = check_parentage("cria", "PADRE", {"tipo": "INTERNAL", "animal_id": "sin_sexo"}, ANIMALES, [])
        self.assertEqual(r["resultado"], "REVIEW")

    def test_desconocido_y_externo_no_requieren_animal(self):
        self.assertEqual(check_parentage("cria", "PADRE", {"tipo": "UNKNOWN", "motivo": "Monta libre"}, ANIMALES, [])["resultado"], "OK")
        externo = {"tipo": "EXTERNAL", "referencia_externa": {"emisor": "Asoc", "folio": "E1"}}
        self.assertEqual(check_parentage("cria", "PADRE", externo, ANIMALES, [])["resultado"], "OK")

    def test_progenitor_inexistente(self):
        with self.assertRaises(GenealogyValidationError):
            check_parentage("cria", "PADRE", {"tipo": "INTERNAL", "animal_id": "nadie"}, ANIMALES, [])


class ArbolTests(SimpleTestCase):
    def test_no_recorre_filiaciones_privadas_de_un_ancestro(self):
        animales = {
            "madre": {"rancho_id": "OTRO"},
            "abuela": {"rancho_id": "OTRO", "folio": "PRIVADO"},
        }
        arbol = pedigree("cria", animales, VINCULOS, {"A"})
        self.assertEqual(arbol["nodos"], [{"id": "madre", "accesible": False}])
        self.assertEqual(len(arbol["vinculos"]), 1)

    def test_no_admite_mas_de_tres_generaciones(self):
        with self.assertRaises(GenealogyValidationError):
            pedigree("cria", {}, [], {"A"}, profundidad=4)

    def datos(self):
        animales = {
            "madre": {"folio": "H-010", "rancho_id": "A"},
            "abuela": {"folio": "H-001", "nombre": "Ficticia", "rancho_id": "A"},
            "abuelo": {"folio": "M-77", "nombre": "Privado", "rancho_id": "OTRO"},
            "padre": {"rancho_id": None, "externo": {"emisor": "Asoc", "folio": "EXT-9"}},
            "bis1": {"folio": "B-1", "rancho_id": "A"},
            "tatara": {"folio": "T-1", "rancho_id": "A"},
        }
        vinculos = [
            {"hijo_id": "cria", "rol": "MADRE", "progenitor_id": "madre", "certeza": "CONFIRMED"},
            {"hijo_id": "cria", "rol": "PADRE", "progenitor_id": "padre", "certeza": "EXTERNAL"},
            {"hijo_id": "madre", "rol": "MADRE", "progenitor_id": "abuela", "certeza": "CONFIRMED"},
            {"hijo_id": "madre", "rol": "PADRE", "progenitor_id": "abuelo", "certeza": "PRESUMED"},
            {"hijo_id": "abuela", "rol": "MADRE", "progenitor_id": "bis1", "certeza": "CONFIRMED"},
            {"hijo_id": "bis1", "rol": "MADRE", "progenitor_id": "tatara", "certeza": "CONFIRMED"},
        ]
        return animales, vinculos

    def test_tres_generaciones_y_no_mas(self):
        animales, vinculos = self.datos()
        arbol = pedigree("cria", animales, vinculos, {"A"})
        ids = {n["id"] for n in arbol["nodos"]}
        self.assertIn("bis1", ids)
        self.assertNotIn("tatara", ids)
        self.assertIn("no certifica", arbol["aviso"])

    def test_ancestro_de_otro_rancho_no_muestra_datos_privados(self):
        animales, vinculos = self.datos()
        arbol = pedigree("cria", animales, vinculos, {"A"})
        abuelo = next(n for n in arbol["nodos"] if n["id"] == "abuelo")
        self.assertEqual(abuelo, {"id": "abuelo", "accesible": False})

    def test_externo_muestra_emisor_y_folio_externos(self):
        animales, vinculos = self.datos()
        padre = next(n for n in pedigree("cria", animales, vinculos, {"A"})["nodos"] if n["id"] == "padre")
        self.assertEqual(padre["externo"], {"emisor": "Asoc", "folio": "EXT-9"})

    def test_desconocidos_no_se_fusionan(self):
        vinculos = [
            {"hijo_id": "cria", "rol": "PADRE", "progenitor_id": None, "certeza": "UNKNOWN"},
            {"hijo_id": "otra", "rol": "PADRE", "progenitor_id": None, "certeza": "UNKNOWN"},
        ]
        arbol = pedigree("cria", {}, vinculos, {"A"})
        self.assertEqual(arbol["nodos"], [])
        self.assertEqual(len(arbol["vinculos"]), 1)

    def test_ciclo_historico_se_corta(self):
        vinculos = [
            {"hijo_id": "cria", "rol": "MADRE", "progenitor_id": "madre", "certeza": "CONFIRMED"},
            {"hijo_id": "madre", "rol": "MADRE", "progenitor_id": "cria", "certeza": "CONFIRMED"},
        ]
        arbol = pedigree("cria", {"madre": {"folio": "H", "rancho_id": "A"}}, vinculos, {"A"})
        self.assertEqual([n["id"] for n in arbol["nodos"]], ["madre"])
        self.assertEqual(len(arbol["vinculos"]), 1)
