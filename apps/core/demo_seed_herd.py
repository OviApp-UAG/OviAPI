"""Build the demonstration herds through the normal OviAPI write services."""

from datetime import datetime, time, timedelta
from decimal import Decimal
from unittest.mock import patch
from uuid import UUID
from zoneinfo import ZoneInfo

from apps.accounts.access_policy import PermissionCode as P
from apps.animals.captures import assign_corral, create_weight
from apps.animals.corrals import change_corral
from apps.animals.models import Animal, Corral, Medicion
from apps.animals.registration import register_purchase
from apps.animals.weaning_config import confirm_weaning
from apps.associations.models import Afiliacion
from apps.associations.services import q_viva
from apps.core.domain import write_operation
from apps.health.services import create_fact, external_exit
from apps.reproduction.births import submit
from apps.reproduction.duplicates import resolve_institutional
from apps.reproduction.models import Parto
from apps.reproduction.reproductive_events import create_breeding
from apps.reproduction.services import create_identifier


HERD_SIZES = (120, 85, 70, 60, 45, 35, 25)
FOLIO_PREFIXES = ("ENC", "MEZ", "SEL", "ESP", "ROB", "PAL", "MIG")
WEIGHT_PRECISION = Decimal("0.01")


class HerdSeed:
    def __init__(self, ctx, index, ranch, owner):
        self.ctx = ctx
        self.rng = ctx.rng
        self.ranch = ranch
        self.owner = owner
        self.today = ctx.today
        self.zone = ZoneInfo(ranch.timezone)
        self.prefix = FOLIO_PREFIXES[index]
        self.index = index
        self.count = 0
        self.device = self.uuid()

    def uuid(self):
        return UUID(int=self.rng.getrandbits(128), version=4)

    def instant(self, day):
        return datetime.combine(day, time(12), self.zone)

    def days_ago(self, days):
        return self.today - timedelta(days=days)

    def folio(self):
        self.count += 1
        return f"{self.prefix}-{self.count:04}"

    def write(self, day, permission, kind, target, values, execute, *, section=None):
        operation_id = self.uuid()
        values = {"operation_id": operation_id, **values}
        with patch("django.utils.timezone.now", return_value=self.instant(day)):
            result = write_operation(
                self.owner, self.ranch.pk, permission, values, kind, str(target) if target is not None else None,
                str(operation_id), lambda ranch: execute(ranch, values), section=section,
            )
        self.ctx.stats["operaciones_del_hato"] += 1
        return result

    def tag(self, animal, folio, day):
        effective_at = max(self.instant(day), animal.registered_at)
        with patch("django.utils.timezone.now", return_value=effective_at):
            create_identifier(
                author=self.owner, animal=animal, ranch=self.ranch, tipo="TAG",
                valor=f"DEMO-{folio}", emisor="Control interno del rancho", valid_from=effective_at,
            )
        self.ctx.stats["aretes_de_manejo"] += 1

    def founder(self, index):
        male = index < 4
        birthday = self.days_ago(self.rng.randint(925, 1800))
        entry = self.days_ago(self.rng.randint(545, 562))
        folio = self.folio()
        uses_pelibuey = index < 2 if male else (index + self.index) % 4 < 2
        breed = "PELIBUEY" if uses_pelibuey else "KATAHDIN"
        color = "BLANCO" if (index + self.index) % 3 else "NEGRO"
        base_weight = Decimal(self.rng.randint(56, 72) if male else self.rng.randint(38, 53))
        fields = {
            "folio": folio, "sexo": "MALE" if male else "FEMALE",
            "raza_codigo": breed, "color_codigo": color, "fecha_ingreso": entry,
            "propietario_id": self.owner.public_id, "motivo_ingreso": "PURCHASE",
            "fecha_nacimiento": birthday, "peso_actual_kg": base_weight, "fecha_peso": entry,
            "faltantes": [{
                "field": "evidence_ids",
                "motivo": "El expediente sintético de ingreso no incluye un comprobante de la compra.",
                "responsable_id": self.owner.public_id,
            }],
        }
        if index % 3 == 2:
            unknown_parent = {
                "tipo": "UNKNOWN", "certeza": "DECLARED",
                "motivo": "El productor de origen no entregó la genealogía en este ingreso sintético.",
            }
            fields["madre"] = unknown_parent.copy()
            fields["padre"] = unknown_parent.copy()
            self.ctx.stats["relaciones_genealogicas"] += 2
        result = self.write(
            entry, P.ANIMAL_CAPTURE, "ANIMAL_PURCHASE", self.ranch.pk, fields,
            lambda ranch, values: register_purchase(self.owner, ranch, values),
        )
        animal = Animal.objects.get(pk=result["id"])
        self.tag(animal, folio, entry)
        self.ctx.stats["ovinos_comprados"] += 1
        self.ctx.stats["pesajes"] += 1
        for distance in (280 - self.rng.randrange(30), 115 - self.rng.randrange(34), 5 + self.rng.randrange(26)):
            if distance > 150 and index % 3 == 0:
                continue
            self.weight(animal, self.days_ago(distance), base_weight + Decimal(self.rng.randint(-200, 425)) / 100)
        return animal

    def review_birth(self, data, captured_at):
        affiliation = Afiliacion.objects.filter(ranch=self.ranch).filter(q_viva(captured_at)).get()
        reviewer = next(
            admin for association, admin in zip(self.ctx.associations, self.ctx.admins, strict=True)
            if association.pk == affiliation.association_id
        )
        operation_id = self.uuid()
        with patch("django.utils.timezone.now", return_value=captured_at + timedelta(hours=1)):
            resolution = resolve_institutional(
                reviewer, self.ranch.pk, data["id"],
                {"operation_id": operation_id, "base_version": data["version"], "decision": "APPROVE",
                 "motivo": "La asociación cotejó la bitácora sintética del rancho y la filiación declarada."},
                self.uuid(), str(operation_id), expected_association_id=affiliation.association_id,
            )
        if resolution["status"] != "CONFIRMED":
            raise ValueError(f"La revisión del parto de {self.ranch.name} no se confirmó.")
        self.ctx.stats["operaciones_del_hato"] += 1
        self.ctx.stats["partos_aprobados_por_asociacion"] += 1
        return resolution["receipt"]

    def birth(self, mother, father, day, size, *, sexes=None):
        offspring = []
        weights = {}
        for index in range(size):
            folio, reference = self.folio(), self.uuid()
            grams = self.rng.randint(270, 415) if size > 1 else self.rng.randint(329, 478)
            weights[reference] = Decimal(grams) / 100
            offspring.append({
                "client_ref": reference, "folio": folio, "condicion_nacimiento": "LIVE",
                "sexo": sexes[index] if sexes else self.rng.choice(("MALE", "FEMALE")),
                "raza_codigo": mother.breed_code,
                "color_codigo": self.rng.choice((mother.color_code, father.color_code)),
                "peso_nacimiento_kg": weights[reference],
                "padre": {"tipo": "INTERNAL", "certeza": "DECLARED", "animal_id": father.pk},
            })
        local_time = self.instant(day).replace(hour=self.rng.randint(6, 10), minute=self.rng.randrange(60))
        values = {
            "operation_id": self.uuid(), "madre_id": mother.pk, "fecha_efectiva": day,
            "hora_efectiva": local_time.isoformat(timespec="seconds").split("T", 1)[1],
            "responsable_id": self.owner.public_id, "crias": offspring,
            "motivo_sin_gestacion": "El registro de parición del rancho es sintético y no contiene un diagnóstico profesional de gestación.",
            "motivo_historico": "Carga histórica de las anotaciones sintéticas de parición.",
        }
        captured_at = self.instant(day)
        with patch("django.utils.timezone.now", return_value=captured_at):
            data, status, receipt = submit(
                self.owner, self.ranch.pk, values, self.device, str(values["operation_id"]),
                captured_at=captured_at,
            )
        if status == 202 and data.get("motivo_revision") == "INSTITUTIONAL_REVIEW":
            receipt = self.review_birth(data, captured_at)
        elif status != 201:
            raise ValueError(f"El parto de {self.ranch.name} no quedó confirmado ni pasó a revisión institucional.")
        if receipt["status"] not in ("CONFIRMED", "EVIDENCE_PENDING") or not receipt["resource_id"]:
            raise ValueError(f"El acuse del parto de {self.ranch.name} no identifica un parto confirmado.")
        birth = Parto.objects.get(pk=receipt["resource_id"], status="CONFIRMED", ranch=self.ranch, mother=mother)
        offspring_by_ref = {child.client_ref: child.animal for child in birth.crias.select_related("animal")}
        children = []
        for item in offspring:
            reference = item["client_ref"]
            animal = offspring_by_ref[reference]
            self.tag(animal, item["folio"], day)
            self.juvenile_measurements(animal, day, weights[reference])
            children.append(animal)
        self.ctx.stats["operaciones_del_hato"] += 1
        self.ctx.stats["partos"] += 1
        self.ctx.stats["nacimientos"] += size
        self.ctx.stats["pesajes"] += size
        self.ctx.stats["relaciones_genealogicas"] += 2 * size
        return children

    def juvenile_measurements(self, animal, birthday, birth_weight):
        maximum_age = (self.today - birthday).days
        rate = Decimal(self.rng.randint(155, 230)) / 1000

        def weight_at(age):
            return (birth_weight + rate * min(age, 135) + rate * Decimal("0.47") * max(0, age - 135)).quantize(WEIGHT_PRECISION)

        weaning_age = self.rng.randint(72, 90)
        for age in (self.rng.randint(14, 30), weaning_age, self.rng.randint(108, 136), self.rng.randint(213, 250)):
            if age >= maximum_age:
                continue
            day = birthday + timedelta(days=age)
            if age == weaning_age:
                if maximum_age < 115 and self.rng.randrange(5) == 0:
                    continue
                self.write(
                    day, P.ANIMAL_CAPTURE, "WEANING_CREATE", self.ranch.pk,
                    {"fecha_efectiva": day, "responsable_id": self.owner.public_id,
                     "crias": [{"animal_id": animal.pk, "version": animal.version, "peso_kg": weight_at(age)}]},
                    lambda ranch, values: confirm_weaning(self.owner, ranch, values),
                )
                self.ctx.stats["destetes"] += 1
                self.ctx.stats["pesajes"] += 1
                animal.refresh_from_db()
            else:
                self.weight(animal, day, weight_at(age))

    def weight(self, animal, day, weight):
        self.write(
            day, P.MEASUREMENT_CAPTURE, "WEIGHT_CREATE", animal.pk,
            {"fecha_efectiva": day, "responsable_id": self.owner.public_id, "peso_kg": weight},
            lambda ranch, values: create_weight(self.owner, ranch, animal.pk, values),
        )
        self.ctx.stats["pesajes"] += 1

    def corrals(self, animals):
        options = []
        for name in ("Agostadero y vientres", "Sementales", "Recría y destete"):
            data = self.write(
                self.days_ago(518), P.RANCH_MANAGE, "CORRAL_CREATE", self.ranch.pk,
                {"nombre": name}, lambda ranch, values: change_corral(self.owner, ranch, values),
            )
            options.append(Corral.objects.get(pk=data["id"]))
            self.ctx.stats["corrales"] += 1
        for index, animal in enumerate(animals):
            if index > 3 and index % 3:
                continue
            corral = options[1 if index < 4 else 0 if (self.today - animal.birth_date).days > 440 else 2]
            day = self.days_ago(1)
            self.write(
                day, P.ANIMAL_CAPTURE, "CORRAL_ASSIGNMENT", animal.pk,
                {"fecha_efectiva": day, "responsable_id": self.owner.public_id,
                 "base_version": animal.version, "corral_id": corral.pk},
                lambda ranch, values: assign_corral(self.owner, ranch, animal.pk, values),
            )
            animal.refresh_from_db()
            self.ctx.stats["asignaciones_de_corral"] += 1

    def open_breeding(self, mothers, sires):
        day = self.days_ago(24 + self.index)
        self.write(
            day, P.REPRODUCTION_CAPTURE_EVENT, "BREEDING_EVENT_CREATE", None,
            {"madre_ids": [mother.pk for mother in mothers], "semental_ids": [sire.pk for sire in sires],
             "fecha_inicio": day, "responsable_id": self.owner.public_id, "certeza": "DECLARED"},
            lambda ranch, values: create_breeding(self.owner, ranch, values), section="REPRODUCTION",
        )
        self.ctx.stats["empadres"] += 1
        self.ctx.stats["gestaciones_sin_diagnostico"] += len(mothers)

    def close_inventory(self, animal, *, death):
        last = Medicion.objects.filter(animal=animal).latest("effective_date").effective_date
        day = max(last + timedelta(days=1), self.days_ago((7 if death else 18) + self.index))
        values = {"fecha_efectiva": day, "responsable_id": self.owner.public_id}
        if death:
            self.write(
                day, P.MORTALITY_CAPTURE, "ANIMAL_DEATH", animal.pk, values,
                lambda ranch, record: create_fact(self.owner, ranch, animal.pk, "DEATH", record),
            )
            self.ctx.stats["muertes"] += 1
        else:
            self.write(
                day, P.MOVEMENT_CONFIRM, "EXTERNAL_EXIT", self.ranch.pk,
                {**values, "animal_ids": [animal.pk], "versiones_origen": [{"animal_id": animal.pk, "version": animal.version}],
                 "tipo": "DONATION", "motivo": "Salida sintética hacia un corral comunitario ficticio, sin cobro.",
                 "destinatario_externo": {"nombre": "Corral comunitario de demostración"}},
                lambda ranch, record: external_exit(self.owner, ranch, record, str(record["operation_id"])),
            )
            self.ctx.stats["salidas"] += 1
        animal.refresh_from_db()

    def population(self, target):
        founders = [self.founder(index) for index in range(max(10, round(target * 0.4)))]
        sires, dams = founders[:4], founders[4:]
        sires_by_breed = {
            "PELIBUEY": sires[:2],
            "KATAHDIN": sires[2:],
        }
        elder_sires = sires_by_breed[dams[0].breed_code]
        elder_cohort = self.birth(dams[0], elder_sires[0], self.days_ago(384 + self.index), 2, sexes=("FEMALE", "MALE"))
        elder_daughter = next(animal for animal in elder_cohort if animal.sex == "FEMALE")
        remaining = target - len(founders) - len(elder_cohort) - 1  # Reservar nieta de la primera oveja.
        ordinary_children, reproductive_dams = [], []
        # Si la primera oveja vuelve a parir, le corresponde la última fecha del ciclo.
        # Las otras madres no tienen una camada previa registrada en este calendario.
        ordinary_dams = [*dams[1:], dams[0]]
        for index, mother in enumerate(ordinary_dams):
            if not remaining:
                break
            dams_after_this = len(ordinary_dams) - index - 1
            minimum = max(1, remaining - 2 * dams_after_this)
            size = max(minimum, min(remaining, self.rng.choice((1, 2, 2))))
            age = 293 - round(248 * index / (len(ordinary_dams) - 1)) + self.rng.randint(-6, 6)
            sire = sires_by_breed[mother.breed_code][index % 2]
            ordinary_children.extend(self.birth(mother, sire, self.days_ago(age), size))
            remaining -= size
            if age >= 160:
                reproductive_dams.append(mother)
        younger_cohort = self.birth(elder_daughter, elder_sires[1], self.days_ago(9 + self.index), 1)
        ending = ordinary_children[:2]
        animals = [*founders, *elder_cohort, *ordinary_children[2:], *younger_cohort, *ending]
        if len(animals) != target:
            raise ValueError(f"El hato de {self.ranch.name} no tiene la cantidad prevista.")
        self.open_breeding(reproductive_dams[-3:], (sires[0], sires[2]))
        self.corrals(animals[:-2])
        self.close_inventory(ending[0], death=True)
        self.close_inventory(ending[1], death=False)
        return animals


def seed_herds(ctx):
    return [
        HerdSeed(ctx, index, ranch, owner).population(size)
        for index, (ranch, owner, size) in enumerate(zip(ctx.ranches, ctx.owners, HERD_SIZES, strict=True))
    ]
