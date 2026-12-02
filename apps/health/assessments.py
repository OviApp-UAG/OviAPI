"""Registro en línea de resultados reproductivos declarados por profesionales."""
from datetime import timedelta, timezone
from zoneinfo import ZoneInfo

from rest_framework.exceptions import ValidationError

from apps.accounts.access_policy import PermissionCode as P
from apps.accounts.credentials import ProfessionalAccreditation
from apps.animals.captures import create_weight
from apps.animals.domain_models import ReproductiveAssessment
from apps.animals.models import Medicion
from apps.core.domain import actor_stay, effective_time, metadata, ranch_today, require_access, require_responsible
from apps.storage.services import evidence_by_animal


def _assessment_hour(row):
    if row.effective_time is None:
        return None
    offset = row.effective_offset_minutes
    civil_zone = ZoneInfo(row.stay.ranch.timezone) if offset is None else timezone(timedelta(minutes=offset))
    local = row.effective_time.astimezone(civil_zone)
    if local.date() != row.effective_date:
        return None
    return local.isoformat().split('T', 1)[1].replace('+00:00', 'Z')


def assessment_data(row):
    measurements = sorted(row.measurements.all(), key=lambda item: (item.effective_date, item.pk))
    return {
        'id': row.pk, 'version': row.version, 'created_at': row.created_at,
        'resultado': row.result, 'fecha_efectiva': row.effective_date, 'hora_efectiva': _assessment_hour(row),
        'observaciones': row.observations, 'protocolo_ref': row.protocol, 'anulada': row.annulled,
        'responsable_id': row.responsible.public_id, 'proxima_revision': row.next_review,
        'evidence_ids': sorted(file.pk for file in row.evidence.all()),
        'mediciones': [
            {'id': item.pk, 'tipo': item.type, 'valor': item.value, 'unidad': item.unit,
             'fecha_efectiva': item.effective_date, 'responsable_id': item.responsible.public_id}
            for item in measurements
        ],
    }


def _assessment_measurements(actor, ranch, animal_id, day, items):
    ids = [item for item in items if not isinstance(item, dict)]
    rows = list(Medicion.objects.filter(pk__in=ids, animal_id=animal_id, stay__animal_id=animal_id,
                                       stay__ranch=ranch, effective_date__lte=day).exclude(stay__status='ANNULLED'))
    if len(rows) != len(ids):
        raise ValidationError({'mediciones': 'Las referencias deben ser distintas y corresponder al animal, ámbito y fecha.'})

    for item in items:
        if not isinstance(item, dict):
            continue
        measurement_day = item['fecha_efectiva']
        if measurement_day > day:
            raise ValidationError({'mediciones': 'La medición no puede ser posterior a la evaluación.'})
        if item['tipo'] == 'WEIGHT':
            measurement, _ = create_weight(actor, ranch, animal_id, {
                'fecha_efectiva': measurement_day, 'responsable_id': item['responsable_id'], 'peso_kg': item['valor'],
            })
        else:
            # El peso usa su permiso y servicio propios; los cm son evidencia del registro clínico.
            stay = actor_stay(actor, ranch.pk, animal_id, P.REPRODUCTION_VALIDATE_APTITUDE,
                              on=measurement_day, section='REPRODUCTION')
            responsible = require_responsible(ranch.pk, item['responsable_id'])
            measurement = Medicion.objects.create(
                **metadata(actor), animal_id=animal_id, stay=stay, type=item['tipo'],
                value=item['valor'], unit=item['unidad'], effective_date=measurement_day, responsible=responsible,
            )
        rows.append(measurement)
    return rows


def create_assessment(actor, ranch, animal_id, values):
    day = values['fecha_efectiva']
    if day > ranch_today(ranch):
        raise ValidationError({'fecha_efectiva': 'No declares una evaluación futura como realizada.'})
    next_review = values.get('proxima_revision')
    if next_review and next_review < day:
        raise ValidationError({'proxima_revision': 'La siguiente revisión no puede anteceder a esta.'})

    responsible = require_responsible(ranch.pk, values['responsable_id'])
    list(ProfessionalAccreditation.objects.select_for_update().filter(
        ranch=ranch, user_id__in=[actor.pk, responsible.pk],
    ).order_by('pk').values_list('pk', flat=True))
    for professional in (actor, responsible):
        require_access(professional, ranch.pk, P.REPRODUCTION_VALIDATE_APTITUDE, professional=True, section='REPRODUCTION')
    stay = actor_stay(actor, ranch.pk, animal_id, P.REPRODUCTION_VALIDATE_APTITUDE, on=day, lock=True, section='REPRODUCTION')
    files = evidence_by_animal(ranch.pk, values.get('evidence_ids', []),
                               ['REPRODUCTIVE_ASSESSMENT', 'CLINICAL'], [animal_id])
    measurements = _assessment_measurements(actor, ranch, animal_id, day, values.get('mediciones', []))
    observed_at = effective_time(day, values.get('hora_efectiva'))
    offset = observed_at.utcoffset() // timedelta(minutes=1) if observed_at is not None else None
    row = ReproductiveAssessment.objects.create(
        **metadata(actor), animal_id=animal_id, stay=stay, effective_date=day, responsible=responsible,
        effective_time=observed_at, effective_offset_minutes=offset, result=values['resultado'],
        protocol=values['protocolo_ref'], observations=values['observaciones'], next_review=next_review,
    )
    row.evidence.set(files.get(animal_id, []))
    row.measurements.set(measurements)
    return row, assessment_data(row)
