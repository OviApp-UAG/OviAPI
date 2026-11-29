from datetime import date

from django.test import SimpleTestCase

from apps.animals.corrales import (
    SIN_CORRAL,
    Actor,
    CorralError,
    CorralForbidden,
    CorralService,
    CorralStateConflict,
)

HOY = date(2026, 11, 29)
DUENO_A = Actor("dueno-a", "rancho-a", frozenset({"animals.edit"}), es_dueno=True)
TRABAJADOR_A = Actor("trabajador-a", "rancho-a", frozenset({"animals.edit"}))
LECTOR_A = Actor("lector-a", "rancho-a", frozenset({"animals.view"}))
DUENO_B = Actor("dueno-b", "rancho-b", frozenset({"animals.edit"}), es_dueno=True)


class CorralTests(SimpleTestCase):
    def setUp(self):
        self.servicio = CorralService()
        for animal in ("animal-1", "animal-2"):
            self.servicio.registrar_animal(animal, "rancho-a")
        self.servicio.registrar_animal("animal-b", "rancho-b")
        self.norte = self.servicio.crear(DUENO_A, " Corral norte ")
        self.sur = self.servicio.crear(DUENO_A, "Corral sur")

    def test_sin_asignar_se_muestra_sin_corral(self):
        self.assertEqual(self.servicio.actual("animal-1").etiqueta, "Sin corral asignado")

    def test_asignar_guarda_solo_el_actual(self):
        self.servicio.asignar(TRABAJADOR_A, "animal-1", self.norte.id, date(2026, 11, 20), "trabajador-a", HOY)
        actual = self.servicio.asignar(TRABAJADOR_A, "animal-1", self.sur.id, date(2026, 11, 25), "trabajador-a", HOY)
        self.assertEqual((actual.etiqueta, actual.desde), ("Corral sur", date(2026, 11, 25)))
        self.assertFalse(hasattr(self.servicio, "historial"))

    def test_el_evento_copia_el_corral_de_ese_momento(self):
        self.servicio.asignar(TRABAJADOR_A, "animal-1", self.norte.id, date(2026, 11, 20), "trabajador-a", HOY)
        contexto = self.servicio.contexto_para_evento("animal-1")
        self.servicio.renombrar(DUENO_A, self.norte.id, 1, "Corral de engorda")
        self.assertEqual(contexto, {"corral_id": self.norte.id, "corral_nombre": "Corral norte"})
        self.assertEqual(self.servicio.actual("animal-1").etiqueta, "Corral de engorda")

    def test_permisos_y_ambito(self):
        with self.assertRaises(CorralForbidden):
            self.servicio.asignar(LECTOR_A, "animal-1", self.norte.id, HOY, "lector-a", HOY)
        with self.assertRaises(CorralForbidden):
            self.servicio.asignar(DUENO_B, "animal-1", self.norte.id, HOY, "dueno-b", HOY)
        with self.assertRaises(CorralForbidden):
            self.servicio.crear(TRABAJADOR_A, "Corral nuevo")
        corral_b = self.servicio.crear(DUENO_B, "Corral B")
        with self.assertRaises(CorralError) as error:
            self.servicio.asignar(TRABAJADOR_A, "animal-1", corral_b.id, HOY, "trabajador-a", HOY)
        self.assertEqual(error.exception.details[0]["code"], "NOT_FOUND")

    def test_fecha_futura_responsable_y_nombre(self):
        with self.assertRaises(CorralError):
            self.servicio.asignar(TRABAJADOR_A, "animal-1", self.norte.id, date(2026, 12, 2), "trabajador-a", HOY)
        with self.assertRaises(CorralError):
            self.servicio.asignar(TRABAJADOR_A, "animal-1", self.norte.id, HOY, " ", HOY)
        with self.assertRaises(CorralError):
            self.servicio.crear(DUENO_A, "N")

    def test_desactivar_con_animales_exige_reubicar(self):
        self.servicio.asignar(TRABAJADOR_A, "animal-1", self.norte.id, date(2026, 11, 20), "trabajador-a", HOY)
        with self.assertRaises(CorralStateConflict) as error:
            self.servicio.desactivar(DUENO_A, self.norte.id, 1, HOY)
        self.assertEqual(error.exception.details[0]["code"], "RELOCATION_REQUIRED")
        self.servicio.desactivar(DUENO_A, self.norte.id, 1, HOY, reubicar_a=self.sur.id)
        self.assertEqual(self.servicio.actual("animal-1").etiqueta, "Corral sur")
        with self.assertRaises(CorralStateConflict):
            self.servicio.asignar(TRABAJADOR_A, "animal-2", self.norte.id, HOY, "trabajador-a", HOY)

    def test_desactivar_a_sin_corral_y_destino_invalido(self):
        self.servicio.asignar(TRABAJADOR_A, "animal-1", self.norte.id, HOY, "trabajador-a", HOY)
        self.servicio.asignar(TRABAJADOR_A, "animal-2", self.norte.id, HOY, "trabajador-a", HOY)
        with self.assertRaises(CorralError):
            self.servicio.desactivar(DUENO_A, self.norte.id, 1, HOY, reubicar_a="corral-inexistente")
        self.assertEqual(self.servicio.animales_en(self.norte.id), ["animal-1", "animal-2"])
        self.servicio.desactivar(DUENO_A, self.norte.id, 1, HOY, reubicar_a=SIN_CORRAL)
        self.assertEqual(self.servicio.actual("animal-2").etiqueta, "Sin corral asignado")

    def test_version_vieja_se_rechaza(self):
        self.servicio.renombrar(DUENO_A, self.sur.id, 1, "Corral sur viejo")
        with self.assertRaises(CorralStateConflict):
            self.servicio.renombrar(DUENO_A, self.sur.id, 1, "Otro nombre")
