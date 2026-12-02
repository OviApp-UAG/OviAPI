"""API-037: consulta de pesos y selección de hitos por fecha real (RF-08, RF-15; SRS §5.1 y §5.3).

Regla literal de §5.3: «60, 120 y 150 días son seguimientos recomendados, no
inventados si no se tomaron. Cada medición conserva su fecha real y edad
real/estimada. Para seleccionar una medición representativa se usa la más
cercana al hito dentro de ±7 días para 60 y ±15 días para 120/150; empate:
menor distancia, luego la más temprana. [...] Se muestran fecha y distancia al
hito. No se interpola peso sin metodología expresamente validada.»

Qué hace este módulo y qué no:
- `GET A/weights/` (DOC-002 §1.6.7) lista los pesos del animal en el rancho
  con su fecha efectiva y la edad real (o estimada) a esa fecha.
- La selección se calcula al leer (ADR-008: ningún GET escribe) y solo elige
  una medición real; nunca ajusta, interpola ni crea un peso.
- Decide por `fecha_efectiva` (fecha real del pesaje), no por la fecha de
  captura: una medición sincronizada tarde con fecha anterior compite por su
  fecha real.
- Sin fecha de nacimiento exacta no hay día del hito: la selección queda
  `NOT_CALCULABLE` en lugar de tratar una edad aproximada como exacta.
- La captura (`POST A/weights/`) no cambia: la vista hereda el `post` de
  `apps.animals.captures.WeightsView` tal como está.
"""
from datetime import timedelta

from django.core.exceptions import ObjectDoesNotExist
from rest_framework.exceptions import NotFound, ValidationError
from rest_framework.response import Response

from apps.accounts.access_policy import PermissionCode as P
from apps.core.domain import DomainAPIView, StrictDate, actor_stay, json_data, ranch_today, write_operation
from apps.core.exceptions import StateConflict
from apps.core.responses import request_id_for
from apps.ranches.services import assert_version
from .capture_models import WeightMilestone
from .captures import WeightCorrectionInput, WeightsView
from .estado_animal import DESCONOCIDA, ESTIMADA, EXACTA, AnimalStateValidationError, compute_age
from .identities import family_ids
from .models import Medicion
from .weaning_config_models import WeaningDetail

# Hitos por ventana de §5.3: código -> (días de edad, tolerancia ± en días).
# Los códigos coinciden con los que ya envía la app móvil (MOB-028).
HITOS_POR_VENTANA = {
    'DIA_60': (60, 7),
    'DIA_120': (120, 15),
    'DIA_150': (150, 15),
}

SELECCIONADO = 'SELECTED'
SIN_MEDICION = 'NO_MEASUREMENT'
NO_CALCULABLE = 'NOT_CALCULABLE'
CAUSA_SIN_NACIMIENTO_EXACTO = 'BIRTH_DATE_NOT_EXACT'


def age_at(animal, day):
    """Edad del animal en la fecha real de la medición, con su precisión (API-019).

    Usa `compute_age` tal como está: con nacimiento exacto, días y meses
    cumplidos (EXACT); con edad aproximada, solo meses marcados ESTIMATED, sin
    inventar un día de nacimiento. Un pesaje anterior al nacimiento o a la fecha
    de estimación no se extrapola hacia atrás: queda sin edad.
    """
    estimada = None
    if animal.estimation_date is not None:
        estimada = {'edad_anios': animal.estimated_age_years, 'edad_meses': animal.estimated_age_months,
                    'fecha_estimacion': animal.estimation_date}
    precision = EXACTA if animal.birth_date is not None else ESTIMADA if estimada else DESCONOCIDA
    try:
        edad = compute_age(day, animal.birth_date, estimada)
    except AnimalStateValidationError:
        return {'dias': None, 'meses': None, 'precision': precision,
                'fecha_estimacion': animal.estimation_date if precision == ESTIMADA else None}
    return {'dias': edad['dias'], 'meses': edad['meses'], 'precision': edad['precision'],
            'fecha_estimacion': edad['fecha_estimacion']}


def select_milestone(measurements, code, birth_date):
    """Elige la medición real que representa el hito `code` o explica por qué no hay.

    `measurements` son objetos con `pk`, `effective_date` y `created_at`.
    Desempate de §5.3: menor distancia y luego la más temprana. Si además
    coinciden en fecha (dos pesajes del mismo día), gana la primera registrada
    y después el identificador, para que la respuesta sea estable.
    """
    dias, ventana = HITOS_POR_VENTANA[code]
    result = {'hito': code, 'dias_objetivo': dias, 'ventana_dias': ventana, 'fecha_objetivo': None,
              'fecha_desde': None, 'fecha_hasta': None, 'estado': None, 'causa': None,
              'medicion_id': None, 'fecha_efectiva': None, 'distancia_dias': None, 'peso_kg': None}
    if birth_date is None:
        return {**result, 'estado': NO_CALCULABLE, 'causa': CAUSA_SIN_NACIMIENTO_EXACTO}, None
    objetivo = birth_date + timedelta(days=dias)
    desde, hasta = objetivo - timedelta(days=ventana), objetivo + timedelta(days=ventana)
    result.update(fecha_objetivo=objetivo, fecha_desde=desde, fecha_hasta=hasta)
    candidatos = [row for row in measurements if desde <= row.effective_date <= hasta]
    if not candidatos:
        return {**result, 'estado': SIN_MEDICION}, None
    elegido = min(candidatos, key=lambda row: (
        abs((row.effective_date - objetivo).days), row.effective_date, row.created_at, str(row.pk)))
    return {**result, 'estado': SELECCIONADO, 'medicion_id': elegido.pk, 'fecha_efectiva': elegido.effective_date,
            'distancia_dias': abs((elegido.effective_date - objetivo).days), 'peso_kg': elegido.value}, elegido


def _capture(row):
    try:
        return row.weightcapture
    except ObjectDoesNotExist:
        return None


def weight_data(row, animal):
    """Evento/Peso de DOC-002 con la fecha y la edad reales de la medición."""
    capture = _capture(row)
    return {
        'id': row.pk, 'version': row.version, 'created_at': row.created_at, 'updated_at': row.updated_at,
        'tipo': 'WEIGHT', 'animal_id': row.animal_id, 'fecha_efectiva': row.effective_date,
        'hora_efectiva': None, 'responsable_id': row.responsible.public_id,
        'actor_id': row.created_by.public_id if row.created_by_id else None,
        'peso_kg': row.value, 'unidad': row.unit,
        'hito': capture.milestone_id if capture else None,
        'valor_extraordinario_confirmado': capture.extraordinary_confirmed if capture else False,
        'motivo': (capture.reason or None) if capture else None,
        'edad': age_at(animal, row.effective_date),
    }


def correct_weight(actor, ranch, animal_id, measurement_id, values):
    stay = actor_stay(actor, ranch.pk, animal_id, P.ANIMAL_EDIT_DIRECT, lock=True, section='INVENTORY')
    family = family_ids(animal_id, ranch.pk)
    row = Medicion.objects.select_for_update(of=('self',)).filter(
        pk=measurement_id, animal_id__in=family, type='WEIGHT', stay__ranch=ranch,
    ).exclude(stay__status='ANNULLED').select_related('stay', 'responsible', 'created_by', 'weightcapture').first()
    if row is None:
        raise NotFound()
    # El peso que originó el parto se corrige junto con ese registro y sus reglas de afiliación.
    if row.created_by_rule == 'create_birth_atomic' or stay.animal.registry_status in ('ANNULLED', 'UNDER_REVIEW'):
        raise StateConflict()
    assert_version(row, values)

    day = values.get('fecha_efectiva', row.effective_date)
    amount = values.get('peso_kg', row.value)
    measurement_stay = row.stay
    if day != row.effective_date:
        if (day > ranch_today(ranch) or day < measurement_stay.entry_date
                or (measurement_stay.exit_date and day > measurement_stay.exit_date)):
            raise ValidationError({'fecha_efectiva': 'La fecha no corresponde a la estancia de la medición.'})
        if WeaningDetail.objects.filter(measurement=row).exclude(fact__effective_date=day).exists():
            raise ValidationError({'fecha_efectiva': 'El peso asociado a un destete conserva la fecha del destete.'})
        if measurement_stay.facts.filter(kind__in=['DEATH', 'EXIT'], annulled=False, effective_date__lte=day).exists():
            raise StateConflict()

    before = weight_data(row, stay.animal)
    if amount == row.value and day == row.effective_date:
        return row, before, {'skip': True}
    row.value = amount
    row.effective_date = day
    row.version += 1
    row.updated_by = actor
    row.save(update_fields=['value', 'effective_date', 'version', 'updated_by', 'updated_at'])
    after = weight_data(row, stay.animal)
    return row, after, {'action': 'CORRECT', 'before': before, 'after': after}


class WeightCorrectionView(DomainAPIView):
    def post(self, request, ranch_id, animal_id, measurement_id):
        values = self.input(WeightCorrectionInput)
        return Response(write_operation(
            request.user, ranch_id, P.ANIMAL_EDIT_DIRECT, values, 'WEIGHT_CORRECTION',
            f'{animal_id}:{measurement_id}', request_id_for(request),
            lambda ranch: correct_weight(request.user, ranch, animal_id, measurement_id, values), section='INVENTORY',
        ))


def milestone_filter(value):
    if value in HITOS_POR_VENTANA or WeightMilestone.objects.filter(pk=value, active=True).exists():
        return value
    raise ValidationError('Código de hito desconocido.')


class WeightRecordsView(WeightsView):
    """`GET A/weights/` de API-037; `POST` es exactamente el de `WeightsView`."""
    ordering = {'created_at': 'created_at', 'fecha_efectiva': 'fecha_efectiva'}

    @property
    def filters(self):
        if self.request.method != 'GET':
            return {}
        return {'hito': milestone_filter, 'fecha_desde': StrictDate().run_validation,
                'fecha_hasta': StrictDate().run_validation}

    def get(self, request, ranch_id, animal_id):
        stay = actor_stay(request.user, ranch_id, animal_id, P.MEASUREMENT_READ, section='INVENTORY')
        animal = stay.animal
        params = request.query_params
        desde = StrictDate().run_validation(params['fecha_desde']) if 'fecha_desde' in params else None
        hasta = StrictDate().run_validation(params['fecha_hasta']) if 'fecha_hasta' in params else None
        if desde and hasta and desde > hasta:
            raise ValidationError({'fecha_desde': 'La fecha inicial no puede ser posterior a la final.'})
        # Solo pesos tomados en estancias de este rancho: los de otro dueño no se muestran.
        # Incluye las identidades consolidadas en este rancho (los pesos de una ficha duplicada).
        family = family_ids(animal.pk, ranch_id)
        rows = list(Medicion.objects.filter(animal_id__in=family, type='WEIGHT', stay__ranch_id=ranch_id)
                    .exclude(stay__status='ANNULLED')
                    .select_related('responsible', 'created_by', 'weightcapture'))
        hito = params.get('hito')
        codes = [hito] if hito in HITOS_POR_VENTANA else list(HITOS_POR_VENTANA)
        selections = {code: select_milestone(rows, code, animal.birth_date) for code in codes}
        if hito in HITOS_POR_VENTANA:
            summary, chosen = selections[hito]
            rows = [chosen] if chosen is not None else []
        elif hito:
            rows = [row for row in rows if (capture := _capture(row)) and capture.milestone_id == hito]
        if desde:
            rows = [row for row in rows if row.effective_date >= desde]
        if hasta:
            rows = [row for row in rows if row.effective_date <= hasta]
        data = []
        for row in rows:
            item = weight_data(row, animal)
            if hito in HITOS_POR_VENTANA:
                item['seleccion_hito'] = {key: summary[key] for key in (
                    'hito', 'dias_objetivo', 'ventana_dias', 'fecha_objetivo', 'distancia_dias')}
            data.append(json_data(item))
        response = self.list_page(data)
        response.data['meta']['hitos'] = [json_data(summary) for summary, _ in selections.values()]
        return response
