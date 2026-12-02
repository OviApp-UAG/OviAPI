"""API-038: configurar y confirmar destetes parciales/totales (RF-08, RF-11, RF-15; SRS §5.3 y §6.4).

Rutas de DOC-002 §1.6.7 que agrega este módulo:

- GET  R/weaning-settings/            referencia vigente (inicial 75 días, versión 1) e historial.
- POST R/weaning-settings/previews/   vista previa de un cambio; no cambia fechas.
- POST R/weaning-settings/apply/      aplica una vista previa con revalidación; nunca toca destetes hechos.
- GET  R/weanings/                    lista de destetes registrados (solo lectura, ADR-008).

La confirmación en línea y offline valida la cría, la fecha efectiva y el estado. Delega el registro
en `create_weaning` y guarda el detalle (peso, destino, fecha prevista) y el efecto sobre la madre.

Reglas que se respetan:
- El destete nunca es automático: la fecha prevista solo informa; el estado cambia al confirmar.
- Una cría deja de ser lactante por su destete real aunque difiera de la fecha prevista; solo
  cambian las crías elegidas. La madre finaliza el ciclo cuando ya no quedan activas lactantes; si
  todas murieron queda Sin crías activas/requiere revisión (cálculo de apps/animals/projections.py).
- Un cambio de referencia rige por defecto a nacimientos futuros (fecha de nacimiento desde el día
  de aplicación); a crías existentes solo por confirmación expresa de una vista previa.
"""
from datetime import date, timedelta
from uuid import NAMESPACE_URL, uuid5
from zoneinfo import ZoneInfo

from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from rest_framework import serializers
from rest_framework.exceptions import APIException, NotFound, ValidationError
from rest_framework.response import Response

from apps.accounts.access_policy import PermissionCode
from apps.accounts.serializers import NameField, StrictBooleanField
from apps.core.domain import (
    Command, DomainAPIView, PositiveInteger, StrictDate, UUID4Field, actor_stay, json_data, metadata, ranch_today,
    require_access, require_responsible, write_operation,
)
from apps.core.exceptions import StateConflict, VersionConflict
from apps.core.responses import request_id_for
from apps.ranches.models import Ranch

from .domain_models import AnimalFact
from .estado_animal import INVENTARIO_ACTIVO, compute_mother_lactation
from .models import EstanciaAnimal, Medicion
from .projections import state_input
from .weaning import WeaningsView, create_weaning
from .weaning_config_models import WeaningDetail, WeaningExpectation, WeaningPreview, WeaningReference

INITIAL_DAYS = 75
INITIAL_NUMBER = 1

# DOC-002 nombra `weaning.configure` y `weaning.capture` como nombres técnicos de facultades
# existentes. El catálogo de permisos no tiene códigos propios para destete; se usan los vigentes.
CONFIGURE_PERMISSION = PermissionCode.RANCH_MANAGE
CAPTURE_PERMISSION = PermissionCode.ANIMAL_CAPTURE
READ_SETTINGS_PERMISSION = PermissionCode.RANCH_READ
READ_WEANINGS_PERMISSION = PermissionCode.ANIMAL_READ


# --------------------------------------------------------------------------- referencia

def _initial(ranch):
    created = ranch.created_at.astimezone(ZoneInfo(ranch.timezone)).date() if ranch.created_at else None
    return {'version': INITIAL_NUMBER, 'dias_referencia': INITIAL_DAYS, 'vigente_desde': created,
            'motivo': None, 'inicial': True, 'vista_previa_id': None, 'created_at': None}


def _reference_row(reference):
    return {'version': reference.number, 'dias_referencia': reference.reference_days,
            'vigente_desde': reference.effective_from, 'motivo': reference.reason, 'inicial': False,
            'vista_previa_id': str(reference.preview_id), 'created_at': reference.created_at}


def current_reference(ranch):
    """Versión vigente de la referencia del rancho; sin cambios es la inicial de 75 días."""
    latest = WeaningReference.objects.filter(ranch=ranch).order_by('-number').first()
    return _reference_row(latest) if latest else _initial(ranch)


def reference_on(ranch, day):
    """Versión que rige un nacimiento con esa fecha (la última vigente desde esa fecha o antes)."""
    reference = WeaningReference.objects.filter(ranch=ranch, effective_from__lte=day).order_by('-number').first()
    return _reference_row(reference) if reference else _initial(ranch)


def expected_weaning(ranch, animal):
    """Fecha prevista de destete de una cría: referencia fijada por confirmación o la de su nacimiento.

    Es informativa: no cambia etapas ni registra destetes. Sin fecha de nacimiento exacta no se calcula.
    Pieza pública para los avisos de destete (7 días antes, en la fecha y pendiente).
    """
    if animal.birth_date is None:
        return {'version': None, 'dias_referencia': None, 'fecha_prevista': None, 'origen': 'SIN_NACIMIENTO_EXACTO'}
    pinned = WeaningExpectation.objects.filter(ranch=ranch, animal=animal).order_by('-created_at', '-pk').first()
    if pinned is not None:
        number, days = pinned.reference_number, pinned.reference_days
        origin = 'CONFIRMADA' if pinned.source == 'CONFIRMED' else 'CONSERVADA'
    else:
        reference = reference_on(ranch, animal.birth_date)
        number, days, origin = reference['version'], reference['dias_referencia'], 'POR_NACIMIENTO'
    return {'version': number, 'dias_referencia': days,
            'fecha_prevista': animal.birth_date + timedelta(days=days), 'origen': origin}


def weaning_alerts(ranch, cut, animal_id=None):
    for stay in nursing_offspring(ranch, cut):
        if animal_id is not None and str(stay.animal_id) != str(animal_id):
            continue
        expected = expected_weaning(ranch, stay.animal)['fecha_prevista']
        if expected is None or cut < expected - timedelta(days=7):
            continue
        moment = 'PROXIMO' if cut < expected else 'EN_FECHA' if cut == expected else 'PENDIENTE'
        alert_id = uuid5(NAMESPACE_URL, f'oviapp/weaning/{ranch.pk}/{stay.animal_id}/{expected}')
        yield {'id': str(alert_id), 'tipo': 'WEANING', 'estado': 'ACTIVE', 'momento': moment,
               'animal_id': str(stay.animal_id), 'fecha_prevista': expected.isoformat()}


def settings_data(ranch):
    history = [_reference_row(row) for row in WeaningReference.objects.filter(ranch=ranch).order_by('-number')]
    current = history[0] if history else _initial(ranch)
    return {**current, 'historial': history + [_initial(ranch)]}


# --------------------------------------------------------------------------- crías lactantes

def known_live_birth(animal):
    """Registro de nacimiento vivo vigente: lo que hace a una cría «conocida» (RF-11)."""
    from apps.reproduction.models import CriaParto
    return (CriaParto.objects.filter(animal=animal, birth_condition='LIVE')
            .exclude(birth__status='ANNULLED').select_related('birth').first())


def nursing_offspring(ranch, cut):
    """Crías conocidas, activas en el rancho y sin destete al corte (las «existentes» de §6.4)."""
    from .identities import canonical_id
    stays = (EstanciaAnimal.objects.filter(ranch=ranch, entry_date__lte=cut)
             .exclude(status='ANNULLED').filter(Q(exit_date__isnull=True) | Q(exit_date__gt=cut))
             .filter(animal__nacimiento__birth_condition='LIVE', animal__birth_date__isnull=False)
             .exclude(animal__nacimiento__birth__status='ANNULLED').exclude(animal__registry_status='ANNULLED')
             .select_related('animal', 'ranch').order_by('animal_id', '-entry_date', '-created_at'))
    result, seen = [], set()
    for stay in stays:
        if stay.animal_id in seen:
            continue
        seen.add(stay.animal_id)
        if canonical_id(stay.animal_id) != stay.animal_id:
            continue
        state = state_input(stay, cut)
        if state['estado_inventario'] not in INVENTARIO_ACTIVO or state['destetado']:
            continue
        if AnimalFact.objects.filter(animal_id=stay.animal_id, kind='WEANING', annulled=False).exists():
            continue  # Destetada en otra estancia (p. ej., antes de una transferencia).
        result.append(stay)
    return result


def _offspring_rows(ranch, stays, new_days, apply_existing):
    rows = []
    for stay in stays:
        animal = stay.animal
        actual = expected_weaning(ranch, animal)
        nueva = animal.birth_date + timedelta(days=new_days) if apply_existing else actual['fecha_prevista']
        rows.append({'animal_id': str(animal.pk), 'version': animal.version, 'fecha_nacimiento': animal.birth_date,
                     'fecha_prevista_actual': actual['fecha_prevista'], 'version_referencia_actual': actual['version'],
                     'fecha_prevista_nueva': nueva, 'se_actualiza': apply_existing})
    return sorted(rows, key=lambda row: row['animal_id'])


# --------------------------------------------------------------------------- vista previa y aplicación

class WeaningPreviewInput(Command):
    dias_referencia = PositiveInteger(min_value=1)
    aplicar_existentes = StrictBooleanField()
    motivo = NameField(min_length=10, max_length=1000)


class WeaningApplyInput(Command):
    preview_id = UUID4Field()
    preview_version = PositiveInteger(min_value=1)


def preview_data(preview):
    return {'id': str(preview.pk), 'version': preview.version, 'estado': preview.status,
            'configuracion_base': {'version': preview.base_number, 'dias_referencia': preview.base_days},
            'dias_referencia': preview.reference_days, 'aplicar_existentes': preview.apply_existing,
            'motivo': preview.reason, 'crias': preview.offspring,
            'crias_que_cambian': sum(1 for row in preview.offspring if row['se_actualiza']),
            'created_at': preview.created_at, 'applied_at': preview.applied_at}


def create_preview(actor, ranch, values):
    current = current_reference(ranch)
    today = ranch_today(ranch)
    # Sin tope de negocio (DOC-002: entero ≥ 1); solo se exige que la fecha prevista sea representable.
    if values['dias_referencia'] > (date.max - today).days:
        raise ValidationError({'dias_referencia': 'La fecha prevista resultante no es representable.'})
    rows = _offspring_rows(ranch, nursing_offspring(ranch, today), values['dias_referencia'],
                           values['aplicar_existentes'])
    preview = WeaningPreview.objects.create(
        **metadata(actor), ranch=ranch, base_number=current['version'], base_days=current['dias_referencia'],
        reference_days=values['dias_referencia'], apply_existing=values['aplicar_existentes'],
        reason=values['motivo'], offspring=json_data(rows))
    return preview, preview_data(preview)


def apply_preview(actor, ranch, values):
    preview = WeaningPreview.objects.select_for_update().filter(pk=values['preview_id'], ranch=ranch).first()
    if preview is None:
        raise NotFound()
    if preview.version != values['preview_version']:
        raise VersionConflict()
    if preview.status != 'PENDING':
        raise StateConflict()
    current = current_reference(ranch)
    if current['version'] != preview.base_number:
        raise VersionConflict()
    today = ranch_today(ranch)
    stays = nursing_offspring(ranch, today)
    rows = json_data(_offspring_rows(ranch, stays, preview.reference_days, preview.apply_existing))
    if preview.apply_existing and {(r['animal_id'], r['version']) for r in rows} != {
            (r['animal_id'], r['version']) for r in preview.offspring}:
        # Una cría nació, se destetó, murió o cambió desde la vista previa: se pide otra.
        raise StateConflict()
    before = {str(stay.animal_id): expected_weaning(ranch, stay.animal) for stay in stays}
    reference = WeaningReference.objects.create(
        **metadata(actor), ranch=ranch, number=preview.base_number + 1, reference_days=preview.reference_days,
        effective_from=today, reason=preview.reason, preview=preview)
    for stay in stays:
        animal = stay.animal
        if preview.apply_existing:
            WeaningExpectation.objects.create(**metadata(actor), ranch=ranch, animal=animal, preview=preview,
                reference_number=reference.number, reference_days=reference.reference_days, source='CONFIRMED')
            continue
        previous = before[str(animal.pk)]
        # Sin confirmación, una cría ya registrada que la fecha alcanzaría conserva su referencia.
        if previous['origen'] == 'POR_NACIMIENTO' and animal.birth_date >= reference.effective_from:
            WeaningExpectation.objects.create(**metadata(actor), ranch=ranch, animal=animal, preview=preview,
                reference_number=previous['version'], reference_days=previous['dias_referencia'], source='KEPT')
    preview.status, preview.applied_at = 'APPLIED', timezone.now()
    preview.version += 1
    preview.updated_by = actor
    preview.save(update_fields=['status', 'applied_at', 'version', 'updated_at', 'updated_by'])
    return reference, {'configuracion': settings_data(ranch),
                       'vista_previa': {'id': str(preview.pk), 'version': preview.version, 'estado': preview.status},
                       'crias_actualizadas': [row for row in rows if row['se_actualiza']]}


# --------------------------------------------------------------------------- confirmación de destete

def _active_at(stay, day):
    return state_input(stay, day)['estado_inventario'] in INVENTARIO_ACTIVO


def mother_effect(ranch, mother, cut):
    """Lactancia de la madre al corte, con el cálculo vigente de la proyección."""
    stay = (EstanciaAnimal.objects.filter(ranch=ranch, animal=mother, entry_date__lte=cut).exclude(status='ANNULLED')
            .select_related('animal', 'ranch').order_by('-entry_date', '-created_at').first())
    if stay is None:
        return None
    state = state_input(stay, cut)
    return compute_mother_lactation(state['crias'], state['ingreso'])


def confirm_weaning(actor, ranch, values, *, authority=None, resolve_responsible=require_responsible):
    """Confirma el destete real de las crías elegidas; misma firma que `create_weaning`.

    Antes de registrar comprueba, con el animal bloqueado y la autorización repetida en la transacción
    (ADR-004): cría conocida nacida viva, fecha efectiva no futura ni anterior al nacimiento, animal
    activo en esa fecha y sin otro destete en cualquier fecha. Después guarda el detalle y devuelve el
    estado de lactancia de cada madre del rancho. Todo o nada: si una cría falla no queda ninguna.
    """
    with transaction.atomic():
        return _confirm(actor, ranch, values, authority=authority, resolve_responsible=resolve_responsible)


def _confirm(actor, ranch, values, *, authority, resolve_responsible):
    children = sorted(values['crias'], key=lambda item: str(item['animal_id']))
    ids = [child['animal_id'] for child in children]
    if len(ids) != len(set(ids)):
        raise ValidationError({'crias': 'No repitas animales.'})
    day = values['fecha_efectiva']
    if day > ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'La fecha no puede ser futura.'})
    expected, mothers = {}, {}
    for child in children:
        stay = actor_stay(authority or actor, ranch.pk, child['animal_id'], CAPTURE_PERMISSION, on=day, lock=True)
        animal = stay.animal
        if animal.version != child['version']:
            raise VersionConflict()
        birth = known_live_birth(animal)
        if birth is None or animal.birth_date is None:
            # RF-11: precondición «cría conocida»; no se desteta un animal sin nacimiento vivo registrado.
            raise StateConflict()
        if day < animal.birth_date:
            raise ValidationError({'fecha_efectiva': 'La fecha no puede ser anterior al nacimiento de la cría.'})
        if AnimalFact.objects.filter(animal=animal, kind='WEANING', annulled=False).exists():
            raise StateConflict()
        if not _active_at(stay, day):
            raise StateConflict()
        expected[str(animal.pk)] = expected_weaning(ranch, animal)
        mothers[str(animal.pk)] = birth.birth.mother_id
    before = set(Medicion.objects.filter(animal_id__in=ids, effective_date=day, type='WEIGHT').values_list('pk', flat=True))
    first, result = create_weaning(actor, ranch, values, authority=authority, resolve_responsible=resolve_responsible)
    facts = {str(fact.animal_id): fact for fact in AnimalFact.objects.filter(group_id=first.group_id, kind='WEANING')}
    weaned = []
    for child in children:
        key = str(child['animal_id'])
        fact = facts[key]
        measurement = None
        if child.get('peso_kg') is not None:
            measurement = (Medicion.objects.filter(animal_id=child['animal_id'], stay=fact.stay, effective_date=day,
                type='WEIGHT', value=child['peso_kg']).exclude(pk__in=before).order_by('-created_at').first())
        declared = 'corral_id' in child
        WeaningDetail.objects.create(**metadata(actor), fact=fact, measurement=measurement, corral_declared=declared,
            destination_corral_id=child.get('corral_id') if declared else None,
            reference_number=expected[key]['version'], reference_days=expected[key]['dias_referencia'],
            expected_date=expected[key]['fecha_prevista'])
        fact.animal.refresh_from_db(fields=['version'])
        weaned.append({'animal_id': key, 'version': fact.animal.version, 'evento_id': str(fact.pk),
                       'fecha_prevista': expected[key]['fecha_prevista'],
                       'diferencia_dias': (day - expected[key]['fecha_prevista']).days})
    cut = ranch_today(ranch)
    effect = []
    for mother_id in sorted({str(m) for m in mothers.values() if m is not None}):
        lactation = mother_effect(ranch, mother_id, cut)
        if lactation is not None:  # Una madre sin estancia en este rancho no se expone.
            effect.append({'animal_id': mother_id, 'lactancia': lactation})
    return first, {**result, 'lote_id': str(first.group_id), 'crias_destetadas': weaned, 'madres': effect}


# --------------------------------------------------------------------------- vistas

def _allowed(actor, ranch_id, permission, section=None):
    try:
        require_access(actor, ranch_id, permission, section=section)
        return True
    except APIException:
        return False


class WeaningSettingsView(DomainAPIView):
    def get(self, request, ranch_id):
        require_access(request.user, ranch_id, READ_SETTINGS_PERMISSION)
        ranch = Ranch.objects.get(pk=ranch_id)
        return Response(settings_data(ranch))


class WeaningPreviewsView(DomainAPIView):
    def post(self, request, ranch_id):
        values = self.input(WeaningPreviewInput)
        return Response(write_operation(request.user, ranch_id, CONFIGURE_PERMISSION, values,
            'WEANING_SETTINGS_PREVIEW', str(ranch_id), request_id_for(request),
            lambda ranch: create_preview(request.user, ranch, values)), status=201)


class WeaningApplyView(DomainAPIView):
    def post(self, request, ranch_id):
        values = self.input(WeaningApplyInput)
        return Response(write_operation(request.user, ranch_id, CONFIGURE_PERMISSION, values,
            'WEANING_SETTINGS_APPLY', str(ranch_id), request_id_for(request),
            lambda ranch: apply_preview(request.user, ranch, values)), status=200)


def _validate_range(params):
    if 'fecha_desde' in params and 'fecha_hasta' in params:
        desde = StrictDate().run_validation(params['fecha_desde'])
        hasta = StrictDate().run_validation(params['fecha_hasta'])
        if desde > hasta:
            raise ValidationError({'fecha_desde': 'Debe ser anterior o igual a fecha_hasta.'})


class WeaningRecordsView(WeaningsView):
    """Consulta y confirma destetes por la misma ruta."""
    filters = {'animal_id': UUID4Field().run_validation, 'fecha_desde': StrictDate().run_validation,
               'fecha_hasta': StrictDate().run_validation}

    def initial(self, request, *args, **kwargs):
        if request.method != 'GET':
            self.filters = {}  # El POST conserva su validación original: ningún parámetro de consulta.
        super().initial(request, *args, **kwargs)

    def get(self, request, ranch_id):
        require_access(request.user, ranch_id, READ_WEANINGS_PERMISSION, section='INVENTORY')
        weights = _allowed(request.user, ranch_id, PermissionCode.MEASUREMENT_READ)
        params = request.query_params
        _validate_range(params)
        rows = (AnimalFact.objects.filter(kind='WEANING', stay__ranch_id=ranch_id, annulled=False)
                .select_related('responsible', 'created_by', 'animal', 'stay__ranch', 'weaning_detail__measurement'))
        if 'animal_id' in params:
            rows = rows.filter(animal_id=params['animal_id'])
        if 'fecha_desde' in params:
            rows = rows.filter(effective_date__gte=params['fecha_desde'])
        if 'fecha_hasta' in params:
            rows = rows.filter(effective_date__lte=params['fecha_hasta'])
        return self.page(rows, lambda fact: weaning_event(fact, weights))


def weaning_measurement(fact):
    """Peso tomado con un destete sin detalle (ruta existente u offline), solo si se identifica sin duda.

    `create_weaning` guarda el peso en la misma transacción, con la misma estancia, fecha, responsable y
    autor, sin `WeightCapture` ni regla de sistema. Si no hay exactamente una medición así, no se deduce.
    """
    window = fact.created_at + timedelta(minutes=1)
    candidates = list(Medicion.objects.filter(
        stay=fact.stay, animal_id=fact.animal_id, type='WEIGHT', effective_date=fact.effective_date,
        responsible_id=fact.responsible_id, created_by_id=fact.created_by_id, created_by_rule='',
        weightcapture__isnull=True, created_at__gte=fact.created_at, created_at__lte=window)[:2])
    return candidates[0] if len(candidates) == 1 else None


def weaning_event(fact, weights_visible):
    """Evento de destete (DOC-002 Evento): sus campos tipados con los nombres de la entrada.

    Lo que no se guardó no se inventa: sin detalle, el corral destino no se conoce y se omite; el peso se
    muestra solo si se identifica su medición. El peso y su motivo de ausencia exigen `measurement.read`.
    """
    detail = getattr(fact, 'weaning_detail', None)
    expected = (detail.expected_date, detail.reference_number, detail.reference_days) if detail else None
    if expected is None:
        computed = expected_weaning(fact.stay.ranch, fact.animal)
        expected = (computed['fecha_prevista'], computed['version'], computed['dias_referencia'])
    data = {
        'id': str(fact.pk), 'version': fact.version, 'tipo': 'WEANING', 'animal_id': str(fact.animal_id),
        'fecha_efectiva': fact.effective_date,
        'hora_efectiva': fact.effective_time.timetz().isoformat() if fact.effective_time else None,
        'responsable_id': str(fact.responsible.public_id),
        'actor_id': str(fact.created_by.public_id) if fact.created_by else None,
        'lote_id': str(fact.group_id) if fact.group_id else None,
        'detalle_registrado': detail is not None,
        'fecha_prevista': expected[0],
        'referencia': {'version': expected[1], 'dias_referencia': expected[2]} if expected[1] else None,
        'created_at': fact.created_at, 'updated_at': fact.updated_at,
    }
    if detail is not None and detail.corral_declared:
        data['corral_id'] = str(detail.destination_corral_id) if detail.destination_corral_id else None
    if weights_visible:
        data['sin_peso_motivo'] = fact.reason or None
        if detail is not None:
            data['peso_kg'] = detail.measurement.value if detail.measurement else None
        else:
            measurement = weaning_measurement(fact)
            if measurement is not None:
                data['peso_kg'] = measurement.value
            elif fact.reason:
                data['peso_kg'] = None  # Se declaró la falta de medición.
    return json_data(data)
