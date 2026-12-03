"""Trámites sintéticos con las mismas transiciones que usan las aplicaciones."""
import json
import os
from collections import Counter
from datetime import timedelta
from hashlib import sha256
from io import BytesIO
from unittest.mock import patch
from uuid import UUID

from django.conf import settings
from django.core.management.base import CommandError
from PIL import Image, ImageDraw

from apps.accounts.access_policy import PermissionCode
from apps.animals import identifier_requests, transfers
from apps.animals.domain_models import AnimalFact
from apps.animals.models import EstanciaAnimal
from apps.animals.movement_models import TransferProposal
from apps.animals.transfer_views import TransferDraft
from apps.associations import members, policy
from apps.associations.member_models import InstitutionalInvitation
from apps.associations.models import Afiliacion, ArchivoAfiliacion, Solicitud
from apps.associations.services import (
    SECCIONES, confirmar_baja, resolver_solicitud, solicitar_afiliacion, solicitar_baja,
)
from apps.core.domain import write_operation
from apps.health import deaths
from apps.health.serializers import FactInput
from apps.health.services import create_fact
from apps.privacy.serializers import CreatePrivacyRequestSerializer
from apps.privacy.models import PrivacyRequest
from apps.privacy.services import create_request as create_privacy_request
from apps.ranches import services as ranch_services
from apps.ranches.models import RanchOwnerInvitation
from apps.reproduction import birth_requests, births, consolidation, duplicates
from apps.reproduction.correction_models import AnimalConsolidationRequest, BirthCorrectionRequest
from apps.reproduction.models import Parto
from apps.reproduction.reservation_models import BirthReview
from apps.reproduction.serializers import BirthInput
from apps.storage.models import EvidenceFile
from apps.storage.services import cargar_evidencia


NO_EVIDENCE = 'La bitácora sintética de este trámite no conserva un archivo adjunto.'


def _id(ctx):
    return UUID(int=ctx.rng.getrandbits(128), version=4)


def _values(serializer, **fields):
    command = serializer(data=fields)
    command.is_valid(raise_exception=True)
    return command.validated_data


def _open_affiliation(ctx, ranch_index, association_index, *, health=True, finance=True):
    ranch, owner = ctx.ranches[ranch_index], ctx.owners[ranch_index]
    association = ctx.associations[association_index]
    sections = list(SECCIONES)
    if not health:
        sections.remove('HEALTH')
    if not finance:
        sections.remove('FINANCE')
    result = solicitar_afiliacion(
        actor=owner, rancho=ranch, asociacion_id=association.pk, secciones=sections,
        terms_version=settings.AFFILIATION_TERMS_VERSION, operation_id=_id(ctx),
        autorizar=lambda: policy.autorizar_solicitar_alta(owner, ranch.pk),
    )
    if result.estado_http != 201 or result.solicitud is None:
        raise CommandError(f'No se abrió el alta sintética del rancho {ranch.name}.')
    return result.solicitud


def _resolve_affiliation(ctx, row, association_index, decision):
    reviewer = ctx.admins[association_index]
    result = resolver_solicitud(
        actor=reviewer, asociacion=row.association, solicitud_id=row.pk, decision=decision,
        motivo=('La asamblea recibió el consentimiento de compartición y revisó el expediente sintético.'
                if decision == 'APPROVE' else
                'El productor retiró la documentación de esta solicitud al elegir otra zona de servicio.'),
        base_version=row.version, operation_id=_id(ctx), autorizar=lambda: policy.autorizar_resolver(reviewer, row),
    )
    if result.estado_http != 200 or result.afiliacion is None:
        raise CommandError('No se pudo resolver el alta sintética.')
    return result.afiliacion


def _withdraw(ctx, affiliation, owner, *, reviewer=None):
    result = solicitar_baja(
        actor=owner, rancho=affiliation.ranch, afiliacion_id=affiliation.pk,
        motivo='El rancho solicitó operar de nuevo como productor independiente en la demostración.',
        base_version=affiliation.version, operation_id=_id(ctx),
        autorizar=lambda: policy.autorizar_pedir_baja(owner, affiliation.ranch_id),
    )
    if result.estado_http != 202 or result.solicitud is None:
        raise CommandError('No se pudo solicitar la baja sintética.')
    if reviewer is not None:
        row = result.solicitud
        confirmed = confirmar_baja(
            actor=reviewer, asociacion=affiliation.association, solicitud_id=row.pk,
            motivo='La asociación confirmó la salida y dejó disponible el expediente congelado.',
            base_version=row.version, operation_id=_id(ctx),
            autorizar=lambda: policy.autorizar_resolver(reviewer, row),
        )
        if confirmed.estado_http != 200 or confirmed.afiliacion is None:
            raise CommandError('No se pudo congelar el expediente sintético.')


def seed_affiliations(ctx):
    """Activa afiliaciones antes de registrar los hechos productivos históricos."""
    if not settings.AFFILIATION_TERMS_VERSION:
        raise CommandError('Configura AFFILIATION_TERMS_VERSION para sembrar altas de afiliación.')
    for index, association_index in enumerate((0, 0, 1, 1)):
        with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=315 - index * 5)):
            if index == 0:
                _open_affiliation(ctx, index, 1, health=False, finance=False)
            row = _open_affiliation(ctx, index, association_index, finance=index != 3)
        with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=313 - index * 5)):
            _resolve_affiliation(ctx, row, association_index, 'APPROVE')

    with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=278)):
        historic_row = _open_affiliation(ctx, 5, 1, health=False, finance=False)
    with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=274)):
        _resolve_affiliation(ctx, historic_row, 1, 'APPROVE')
    with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=75)):
        invitation = _institution_invitation(ctx, 0, ctx.evaluator, 0)
        _institution_decision(ctx, ctx.evaluator, invitation, 'ACCEPT')


def finish_affiliations(ctx):
    """Cierra el archivo cuando ya existen los historiales productivos del corte."""
    historic = Afiliacion.objects.get(ranch=ctx.ranches[5], association=ctx.associations[1], status='ACTIVE')
    leaving = Afiliacion.objects.get(ranch=ctx.ranches[1], association=ctx.associations[0], status='ACTIVE')
    with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=12)):
        rejected = _open_affiliation(ctx, 4, 1, finance=False)
        _resolve_affiliation(ctx, rejected, 1, 'REJECT')
    with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=1)):
        _open_affiliation(ctx, 4, 0, finance=False)
        _withdraw(ctx, leaving, ctx.owners[1])
    with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(hours=1)):
        _withdraw(ctx, historic, ctx.owners[5], reviewer=ctx.admins[1])
    with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(minutes=30)):
        _open_affiliation(ctx, 5, 0, finance=False)


def _institution_invitation(ctx, association_index, recipient, ranch_index):
    data, _ = members.invite(ctx.admins[association_index], ctx.associations[association_index].pk, {
        'operation_id': _id(ctx), 'telefono': recipient.phone,
        'profile': 'EVALUATOR_TECH', 'ranch_ids': [ctx.ranches[ranch_index].pk],
    })
    return data


def _institution_decision(ctx, recipient, row, decision):
    return members.change_invitation(recipient, row['id'], {
        'operation_id': _id(ctx), 'base_version': row['version'],
    }, decision)


def _ranch_invitation(ctx, ranch_index, recipient, profile='WORKER'):
    return ranch_services.invite_owner(ctx.owners[ranch_index], ctx.ranches[ranch_index].pk, {
        'operation_id': _id(ctx), 'phone': recipient.phone, 'profile': profile,
        'permissions': ['ranch.read', 'animal.read'],
    }, str(_id(ctx)))


def _ranch_decision(ctx, recipient, row, decision):
    return ranch_services.change_invitation(recipient, row['id'], decision, {
        'operation_id': _id(ctx), 'base_version': row['version'],
    }, str(_id(ctx)))


def _seed_invitations(ctx):
    with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=35)):
        _institution_invitation(ctx, 0, ctx.veterinarian, 0)
        _ranch_invitation(ctx, 0, ctx.veterinarian)
    with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=10)):
        declined = _institution_invitation(ctx, 1, ctx.admins[0], 2)
        _institution_decision(ctx, ctx.admins[0], declined, 'REJECT')
        joined = _ranch_invitation(ctx, 6, ctx.worker)
        _ranch_decision(ctx, ctx.worker, joined, 'ACCEPT')
        declined_ranch = _ranch_invitation(ctx, 1, ctx.worker)
        _ranch_decision(ctx, ctx.worker, declined_ranch, 'REJECT')
    with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=1)):
        _institution_invitation(ctx, 1, ctx.worker, 2)
        _institution_invitation(ctx, 0, ctx.veterinarian, 0)
        _ranch_invitation(ctx, 3, ctx.owners[0], 'OWNER')


def _birth_capture(ctx, ranch, owner, mother, day, *, effective_time='17:00:00Z'):
    values = _values(
        BirthInput, operation_id=str(_id(ctx)), madre_id=str(mother.pk),
        fecha_efectiva=day.isoformat(), hora_efectiva=effective_time, responsable_id=str(owner.public_id),
        motivo_sin_gestacion='El registro sintético de corral no documenta una gestación previa.',
        crias=[{
            'client_ref': str(_id(ctx)), 'folio': f'DEMO-{_id(ctx).hex[:10].upper()}',
            'condicion_nacimiento': 'LIVE', 'sexo': 'FEMALE',
            'raza_codigo': mother.breed_code, 'color_codigo': mother.color_code, 'peso_nacimiento_kg': 3.2,
            'padre': {'tipo': 'UNKNOWN', 'certeza': 'DECLARED',
                      'motivo': 'El semental no se identificó en la bitácora sintética del corral.'},
        }],
    )
    result, status, _ = births.submit(owner, ranch.pk, values, _id(ctx), str(_id(ctx)))
    if status != 202:
        raise CommandError('La captura sintética debía quedar en revisión.')
    return result


def _image_bytes(title):
    image = Image.new('RGB', (800, 480), '#eef2e8')
    draw = ImageDraw.Draw(image)
    draw.rectangle((24, 24, 775, 456), outline='#294534', width=4)
    for line, text in enumerate(('OVIAPP DEMO', 'BITACORA SINTETICA DE CORRAL', title,
                                 'Material de demostracion sin validez oficial')):
        draw.text((52, 64 + line * 58), text, fill='#294534')
    output = BytesIO()
    image.save(output, format='PNG')
    return output.getvalue()


def _correction_evidence(ctx, birth, owner):
    if not getattr(ctx, 'attach_evidence', False):
        return {'sin_evidencia_motivo': NO_EVIDENCE}
    payload = _image_bytes(f'Parto registrado el {birth.effective_date.isoformat()}')
    file_id = _id(ctx)
    if ctx.evidence_journal is None:
        raise CommandError('La carga de evidencias requiere un registro privado de objetos.')
    with ctx.evidence_journal.open('a', encoding='utf-8') as journal:
        journal.write(json.dumps({'file_id': str(file_id), 'prefijo': f'evidencias/{file_id}/'}) + '\n')
        journal.flush()
        os.fsync(journal.fileno())
    cargar_evidencia(owner, {
        'file_id': file_id, 'operation_id': _id(ctx), 'resource_id': birth.pk,
        'purpose': 'CORRECTION', 'sha256': sha256(payload).hexdigest(),
    }, payload, str(_id(ctx)))
    evidence = EvidenceFile.objects.get(pk=file_id, status=EvidenceFile.Status.AVAILABLE)
    with ctx.evidence_journal.open('a', encoding='utf-8') as journal:
        journal.write(json.dumps({
            'file_id': str(file_id), 'objeto': evidence.object_key, 'version': evidence.object_version,
        }) + '\n')
        journal.flush()
        os.fsync(journal.fileno())
    return {'evidence_ids': [str(file_id)]}


def _seed_birth_requests(ctx):
    for ranch_index, institution_index in ((0, 0), (2, 1)):
        ranch, owner = ctx.ranches[ranch_index], ctx.owners[ranch_index]
        association, reviewer = ctx.associations[institution_index], ctx.admins[institution_index]
        existing = list(Parto.objects.filter(ranch=ranch, status='CONFIRMED',
            effective_date__gte=ctx.today - timedelta(days=260),
            created_at__lte=ctx.anchor - timedelta(days=3))
            .select_related('mother').order_by('-effective_date', 'pk')[:4])
        if len(existing) < 3:
            raise CommandError(f'Faltan partos históricos para demostrar revisiones en {ranch.name}.')
        for index, birth in enumerate(existing[:3]):
            with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=2 - index // 2)):
                values = _values(
                    birth_requests.RequestInput, operation_id=str(_id(ctx)), kind='BIRTH_CORRECTION',
                    resource_id=str(birth.pk), resource_version=birth.version,
                    proposed_changes=[{'field': 'hora_efectiva', 'value': '18:40:00Z'}],
                    motivo='El cotejo sintético del cuaderno de partos detectó una diferencia en la hora registrada.',
                    **_correction_evidence(ctx, birth, owner),
                )
                row = birth_requests.create(owner, ranch.pk, values, str(_id(ctx)))
                if index:
                    birth_requests.decide(reviewer, ranch.pk, row['id'], {
                        'operation_id': _id(ctx), 'base_version': row['version'], 'resource_version': birth.version,
                        'decision': 'APPROVE' if index == 1 else 'REJECT',
                        'motivo': ('La hora coincide con el registro de campo del expediente sintético.'
                                   if index == 1 else 'Los apuntes del corral no permiten confirmar esa hora.'),
                    }, str(_id(ctx)), expected_association_id=association.pk)
        for index, birth in enumerate(existing[:2]):
            birth.refresh_from_db()
            with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=1)):
                duplicate = _birth_capture(ctx, ranch, owner, birth.mother, birth.effective_date)
                if index:
                    duplicates.resolve(reviewer, ranch.pk, duplicate['id'], {
                        'operation_id': _id(ctx), 'base_version': duplicate['version'],
                        'first_resource_version': birth.version, 'decision': 'LINK_DUPLICATE',
                        'motivo': 'El segundo registro sintético coincide con la madre y la fecha del primero.',
                    }, _id(ctx), str(_id(ctx)), expected_association_id=association.pk)
        recent_mothers = Parto.objects.filter(ranch=ranch, effective_date__gte=ctx.today - timedelta(days=40))
        candidates = list(EstanciaAnimal.objects.filter(
            ranch=ranch, status='OPEN', animal__sex='FEMALE', animal__birth_date__lte=ctx.today - timedelta(days=420),
            entry_date__lt=ctx.today - timedelta(days=16),
        ).exclude(animal_id__in=recent_mothers.values('mother_id')).select_related('animal')
                          .order_by('animal__birth_date', 'animal_id')[:2])
        if len(candidates) < 2:
            raise CommandError(f'Faltan madres adultas para las capturas en revisión de {ranch.name}.')
        for index, stay in enumerate(candidates):
            with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=1)):
                capture = _birth_capture(ctx, ranch, owner, stay.animal, ctx.today - timedelta(days=12 + index))
                if index:
                    duplicates.resolve_institutional(reviewer, ranch.pk, capture['id'], {
                        'operation_id': _id(ctx), 'base_version': capture['version'], 'decision': 'REJECT',
                        'motivo': 'El registro de esta captura sintética está incompleto y el productor lo revisará.',
                    }, _id(ctx), str(_id(ctx)), expected_association_id=association.pk)


def _seed_deaths(ctx):
    for ranch_index, institution_index in ((0, 0), (2, 1)):
        ranch, owner = ctx.ranches[ranch_index], ctx.owners[ranch_index]
        association, reviewer = ctx.associations[institution_index], ctx.admins[institution_index]
        # Un grupo pequeño y actual: los últimos pesajes y tratamientos preceden al hecho.
        candidates = list(EstanciaAnimal.objects.filter(
            ranch=ranch, status='OPEN', animal__sex='MALE', entry_date__lt=ctx.today - timedelta(days=15),
        ).exclude(facts__kind='DEATH').exclude(animal__nacimiento__birth_condition='STILLBORN').exclude(
            animal__mediciones__effective_date__gt=ctx.today - timedelta(days=1),
        ).select_related('animal').order_by('-animal__birth_date', 'animal_id')[:3])
        if len(candidates) != 3:
            raise CommandError(f'Faltan animales elegibles para el historial de bajas de {ranch.name}.')
        with patch('django.utils.timezone.now', return_value=ctx.anchor - timedelta(days=1)):
            for index, stay in enumerate(candidates):
                values = _values(FactInput, operation_id=str(_id(ctx)),
                    fecha_efectiva=(ctx.today - timedelta(days=1)).isoformat(), responsable_id=str(owner.public_id),
                    causa='Hallazgo sintético de campo; causa sin corroboración veterinaria.')
                target = stay.animal_id
                result = write_operation(owner, ranch.pk, PermissionCode.MORTALITY_CAPTURE, values,
                    'ANIMAL_DEATH', str(target), str(_id(ctx)),
                    lambda locked: create_fact(owner, locked, target, 'DEATH', values))
                kind = 'DEATH_ANNULMENT' if index == 2 else 'DEATH_CORRECTION'
                extra = {} if index == 2 else {'proposed_changes': {
                    'causa': 'Observación de campo registrada; la causa no se determinó en la demostración.',
                }}
                request = _values(
                    deaths.DeathRequestInput, operation_id=str(_id(ctx)), kind=kind, resource_id=str(result['id']),
                    resource_version=result['version'], motivo='Se cotejó el expediente de campo sintético del rancho.',
                    sin_evidencia_motivo=NO_EVIDENCE, **extra,
                )
                row = deaths.create_request(owner, ranch.pk, request, str(_id(ctx)))
                if index == 1:
                    deaths.decide_request(reviewer, ranch.pk, row['id'], {
                        'operation_id': _id(ctx), 'base_version': row['version'], 'resource_version': result['version'],
                        'decision': 'APPROVE', 'motivo': 'La revisión conserva la observación sin inferir una causa clínica.',
                    }, str(_id(ctx)), expected_association_id=association.pk)


def _seed_other_requests(ctx, herds):
    for ranch_index, institution_index in ((0, 0), (2, 1)):
        ranch, owner = ctx.ranches[ranch_index], ctx.owners[ranch_index]
        association, reviewer = ctx.associations[institution_index], ctx.admins[institution_index]
        # Se rechazan asociaciones de fichas distintas: no se fusionan animales reales del hato.
        pair = herds[ranch_index][:4]
        for index, (first, second) in enumerate((pair[:2], pair[2:4])):
            first.refresh_from_db()
            second.refresh_from_db()
            request = _values(
                consolidation.ConsolidationInput, operation_id=str(_id(ctx)), kind='ANIMAL_CONSOLIDATION',
                resource_id=str(second.pk), resource_version=second.version, proposed_changes={
                    'canonical_animal_id': str(first.pk), 'duplicate_animal_id': str(second.pk),
                    'canonical_version': first.version, 'duplicate_version': second.version,
                },
                motivo='El traspaso de la libreta sintética marcó estas dos fichas para cotejo.',
                sin_evidencia_motivo=NO_EVIDENCE,
            )
            row = consolidation.create(owner, ranch.pk, request, str(_id(ctx)))
            if index:
                consolidation.resolve(reviewer, ranch.pk, row['id'], {
                    'operation_id': _id(ctx), 'base_version': row['version'], 'resource_version': second.version,
                    'decision': 'REJECT', 'motivo': 'La revisión de folios y antecedentes distingue a los dos animales.',
                }, str(_id(ctx)), expected_association_id=association.pk)
        for index, animal in enumerate(pair[:2]):
            stay = EstanciaAnimal.objects.get(ranch=ranch, animal=animal, status='OPEN')
            old = identifier_requests.current_identifier(stay, 'MANAGEMENT')
            input_values = _values(
                identifier_requests.IdentifierRequestInput, operation_id=str(_id(ctx)), tipo='MANEJO',
                accion='REPOSICION' if old else 'ALTA', valor_nuevo=f'DEMO-{ranch_index + 1}{index + 1}-REN',
                motivo='Se requiere colocar un arete de manejo legible para el conteo del corral.',
            )
            row = write_operation(owner, ranch.pk, PermissionCode.RANCH_MANAGE, input_values,
                'IDENTIFIER_REQUEST_CREATE', str(animal.pk), str(_id(ctx)),
                lambda locked: identifier_requests.create_request(owner, locked, animal.pk, input_values),
                section='IDENTIFICATION')
            if index:
                decision = _values(
                    identifier_requests.IdentifierResolutionInput, operation_id=str(_id(ctx)),
                    base_version=row['version'], decision='APPROVE',
                    motivo='El responsable comprobó el arete nuevo en el inventario de demostración.',
                )
                write_operation(owner, ranch.pk, PermissionCode.RANCH_MANAGE, decision,
                    'IDENTIFIER_REQUEST_RESOLVE', row['id'], str(_id(ctx)),
                    lambda locked: identifier_requests.resolve_request(owner, locked, row['id'], decision),
                    section='IDENTIFICATION')

    for person, kind, reason in (
        (ctx.worker, 'ACCESS', 'Quiero consultar los datos que figuran en mi expediente de demostración.'),
        (ctx.veterinarian, 'RECTIFICATION', 'Solicito revisar el nombre que consta en mi cuenta sintética.'),
        (ctx.admins[0], 'OPPOSITION', 'Solicito revisar el uso de mis datos en los listados de demostración.'),
        (ctx.admins[1], 'CANCELLATION', 'Solicito el análisis de cancelación de los datos de este expediente sintético.'),
        (ctx.evaluator, 'DISSOCIATION', 'Quiero consultar cómo se trataría la disociación de mi cuenta en la demostración.'),
    ):
        values = _values(CreatePrivacyRequestSerializer, operation_id=str(_id(ctx)), request_type=kind, motivo=reason)
        create_privacy_request(requester=person, values=values, request_id=str(_id(ctx)))

    for origin, destination in ((0, 3), (2, 5)):
        # Confirmar o aceptar exige TOTP real; se deja una propuesta lista para revisar.
        animal = herds[origin][4]
        animal.refresh_from_db()
        values = _values(
            TransferDraft, operation_id=str(_id(ctx)), destino_ranch_id=str(ctx.ranches[destination].pk),
            fecha_entrega=(ctx.today + timedelta(days=10)).isoformat(), animal_ids=[str(animal.pk)],
            versiones_origen=[{'animal_id': str(animal.pk), 'version': animal.version}],
            motivo='El productor prepara un traslado sintético para revisarlo con el rancho de destino.',
        )
        transfers.prepare(ctx.owners[origin], ctx.ranches[origin].pk, values, str(_id(ctx)))


def seed_institution(ctx, herds):
    """Prepara recorridos reales de revisión sin resolver todas las operaciones."""
    _seed_invitations(ctx)
    _seed_birth_requests(ctx)
    _seed_deaths(ctx)
    _seed_other_requests(ctx, herds)
    for key, model in (
        ('afiliaciones', Afiliacion), ('solicitudes_afiliacion', Solicitud),
        ('archivos_de_afiliacion', ArchivoAfiliacion), ('invitaciones_institucionales', InstitutionalInvitation),
        ('invitaciones_rancho', RanchOwnerInvitation), ('revision_partos', BirthReview),
        ('correccion_partos', BirthCorrectionRequest), ('consolidacion_animales', AnimalConsolidationRequest),
        ('defunciones', AnimalFact), ('rectificacion_identificadores', identifier_requests.IdentifierRequest),
        ('correccion_defunciones', deaths.DeathCorrectionRequest), ('solicitudes_privacidad', PrivacyRequest),
        ('propuestas_traslado', TransferProposal), ('evidencias', EvidenceFile),
    ):
        rows = model.objects.all()
        if model is AnimalFact:
            rows = rows.filter(kind='DEATH')
        ctx.stats[key] = rows.count()

    detail = Counter()
    for model, field in (
        (Solicitud, 'kind'), (BirthReview, 'reason'), (deaths.DeathCorrectionRequest, 'kind'),
        (PrivacyRequest, 'request_type'),
    ):
        for kind, status in model.objects.values_list(field, 'status'):
            detail[f'solicitudes_{kind}_{status}'] += 1
    for kind, model in (
        ('BIRTH_CORRECTION', BirthCorrectionRequest), ('ANIMAL_CONSOLIDATION', AnimalConsolidationRequest),
        ('IDENTIFIER', identifier_requests.IdentifierRequest), ('TRANSFER', TransferProposal),
    ):
        for status in model.objects.values_list('status', flat=True):
            detail[f'solicitudes_{kind}_{status}'] += 1
    for row in InstitutionalInvitation.objects.all():
        status = 'EXPIRED' if row.status == 'PENDING' and row.expires_at <= ctx.anchor else row.status
        detail[f'invitaciones_institucionales_{status}'] += 1
    for row in RanchOwnerInvitation.objects.all():
        detail[f'invitaciones_rancho_{ranch_services.invitation_status(row, ctx.anchor)}'] += 1
    ctx.stats.update(detail)
