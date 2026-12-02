"""Oferta comercial: borrador, publicación confirmada por el dueño, pausa, reserva y cierre.

Cada escritura autoriza otra vez con el rancho bloqueado y guarda el cambio, el acuse y la
auditoría en una sola transacción (ADR-004, ADR-005). Ninguna lectura escribe (ADR-008).
Toda escritura bloquea primero el rancho y sus vínculos, igual que los servicios que
registran muerte o salida; después toma la oferta y el animal que necesite.
"""
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Prefetch, Q
from django.utils import timezone
from rest_framework.exceptions import NotFound, PermissionDenied, ValidationError

from apps.accounts.access_policy import filter_authorized_ranch_ids
from apps.accounts.serializers import instant
from apps.animals.domain_models import AnimalFact
from apps.animals.estado_animal import compute_age
from apps.animals.models import Animal, EstanciaAnimal, FolioEstancia
from apps.associations.models import Afiliacion
from apps.associations.services import q_viva
from apps.auditing.services import ContextoAuditoria, ambito_rancho
from apps.core.domain import json_data, metadata, ranch_today, require_access
from apps.core.exceptions import StateConflict, VersionConflict
from apps.ranches.services import confirm_operation, lock_ranch, operation_replay
from apps.storage.models import EvidenceFile
from apps.storage.services import evidence_by_animal
from apps.synchronization.models import Operacion

from . import availability
from .availability import CONSULT_PERMISSION, PREPARE_PERMISSION, PUBLISH_PERMISSION
from .models import LISTED_STATUSES, Offer

PHOTO_PURPOSE = 'COMMERCIAL'
EDITABLE_STATUSES = ('DRAFT', 'PAUSED')


# --- Autorización --------------------------------------------------------------------------


def is_owner(actor, ranch_id):
    return availability.active_links().filter(
        user=actor, ranch_id=ranch_id, scope_type='RANCH', profile='OWNER',
    ).exists()


def authorize(actor, ranch_id, mode):
    """``prepare``: dueño o permiso de preparar. ``publish``: dueño con permiso de publicar.
    ``manage``: dueño o publicador habilitado (DOC-002 §1.6.11)."""
    permission = PREPARE_PERMISSION if mode == 'prepare' else PUBLISH_PERMISSION
    try:
        require_access(actor, ranch_id, permission)
    except PermissionDenied:
        if mode == 'publish' or not is_owner(actor, ranch_id):
            raise
        return
    if mode == 'publish' and not is_owner(actor, ranch_id):
        raise PermissionDenied()


def audience_associations(ranch_ids, now):
    """Asociaciones de las que la cuenta es miembro autorizado (REGLAS §12 y §2.3).

    La consulta de ofertas es de «miembros con permiso de movimiento o comercial»: quien
    consulta movimientos en un rancho con afiliación vigente a la asociación. Un vínculo
    institucional no trae ese permiso en el catálogo 1.0 y por sí solo no es audiencia.
    """
    return set(Afiliacion.objects.filter(
        q_viva(now), ranch_id__in=ranch_ids, association__status='ACTIVE',
    ).values_list('association_id', flat=True))


def managed_ranches(actor):
    """Ranchos propios donde la cuenta consulta ofertas, con su historial."""
    direct = set(availability.active_links().filter(
        user=actor, scope_type='RANCH',
    ).values_list('ranch_id', flat=True))
    return direct & filter_authorized_ranch_ids(actor, CONSULT_PERMISSION)


# --- Representación ------------------------------------------------------------------------


def _annotated(now=None):
    return availability.with_availability(Offer.objects.select_related(
        'animal', 'stay', 'ranch', 'published_by', 'contact_consent_by',
    ).prefetch_related(Prefetch('photos', queryset=EvidenceFile.objects.order_by('created_at', 'pk'))), now)


def load(offer_id):
    return _annotated().get(pk=offer_id)


def _snapshot(stay, fields):
    """Datos del animal que el dueño eligió mostrar, fijados al publicar."""
    animal, data = stay.animal, {}
    if 'raza_codigo' in fields:
        data['raza_codigo'] = animal.breed_code
    if 'sexo' in fields:
        data['sexo'] = 'UNDETERMINED' if animal.sex == 'UNKNOWN' else animal.sex
    if 'edad' in fields:
        data['fecha_nacimiento'] = animal.birth_date
        data['edad_estimada'] = {
            'edad_anios': animal.estimated_age_years, 'edad_meses': animal.estimated_age_months,
            'fecha_estimacion': animal.estimation_date,
        } if animal.estimation_date else None
    if 'folio' in fields:
        folio = FolioEstancia.objects.filter(estancia=stay, status='EFFECTIVE').first()
        if folio is None:
            raise ValidationError({'campos_publicos_confirmados': 'El animal no tiene folio vigente que mostrar.'})
        data['folio'] = folio.folio
    return json_data(data)


def _public_animal(offer):
    """Solo lo elegido; la edad sale en meses con su precisión, nunca como fecha de nacimiento."""
    from datetime import date
    snapshot, data = offer.public_snapshot or {}, {}
    for name in ('raza_codigo', 'sexo', 'folio'):
        if name in snapshot:
            data[name] = snapshot[name]
    if 'fecha_nacimiento' in snapshot:
        cut = offer.closed_at.date() if offer.closed_at else ranch_today(offer.ranch)
        born = snapshot['fecha_nacimiento']
        estimated = snapshot.get('edad_estimada')
        if estimated:
            estimated = {**estimated, 'fecha_estimacion': date.fromisoformat(estimated['fecha_estimacion'])}
        age = compute_age(cut, date.fromisoformat(born) if born else None, estimated)
        data['edad'] = {'meses': age['meses'], 'precision': age['precision']}
    return data


def public_data(offer, *, contact=False):
    """Lo que ve la audiencia: campos públicos autorizados, sin ficha, rancho ni dirección."""
    data = {
        'id': str(offer.pk), 'version': offer.version, 'status': offer.status,
        'descripcion': offer.description, 'photo_ids': [str(photo.pk) for photo in offer.photos.all()],
        'precio_mxn': offer.price_mxn, 'municipio': offer.municipality,
        'visibilidad': offer.visibility, 'association_id': str(offer.association_id),
        'published_at': instant(offer.published_at), 'animal': _public_animal(offer),
    }
    if contact and _current_consent(offer):
        data['contacto_autorizado'] = {'canal': offer.contact_channel, 'valor': offer.contact_value}
    return json_data(data)


def manager_data(offer):
    """Lo que ve el rancho publicador: la oferta completa y por qué no está disponible."""
    reasons = availability.unavailable_reasons(offer)
    contact_confirmed = _current_consent(offer)
    contact_editable = offer.status in EDITABLE_STATUSES and not offer.contact_consent_by_id
    return json_data({
        'id': str(offer.pk), 'version': offer.version,
        'created_at': instant(offer.created_at), 'updated_at': instant(offer.updated_at),
        'ranch_id': str(offer.ranch_id), 'animal_id': str(offer.animal_id), 'status': offer.status,
        'descripcion': offer.description, 'photo_ids': [str(photo.pk) for photo in offer.photos.all()],
        'precio_mxn': offer.price_mxn, 'municipio': offer.municipality,
        'contacto_autorizado': {
            'canal': offer.contact_channel,
            'valor': offer.contact_value if contact_confirmed or contact_editable else None,
            'consentimiento': contact_confirmed,
        },
        'visibilidad': offer.visibility,
        'association_id': str(offer.association_id) if offer.association_id else None,
        'campos_publicos': offer.public_fields, 'animal': _public_animal(offer),
        'disponible': offer.status in LISTED_STATUSES and not reasons, 'no_disponible_por': reasons,
        'published_at': instant(offer.published_at),
        'published_by_id': str(offer.published_by.public_id) if offer.published_by_id else None,
        'motivo_pausa': offer.pause_reason or None,
        'reserved_at': instant(offer.reserved_at), 'nota_reserva': offer.reservation_note or None,
        'cierre': {
            'tipo': offer.closure_kind, 'motivo': offer.closure_reason, 'closed_at': instant(offer.closed_at),
            'movement_id': str(offer.movement_id) if offer.movement_id else None,
        } if offer.status == 'CLOSED' else None,
    })


#: El medio de contacto es un dato personal: la auditoría anota que cambió, nunca su valor.
AUDIT_SENSITIVE = ('contacto_valor',)


def _audit_data(offer):
    """Estado de la oferta para comparar y auditar (``contacto_valor`` se redacta al escribir)."""
    return json_data({
        'status': offer.status, 'descripcion': offer.description, 'precio_mxn': offer.price_mxn,
        'municipio': offer.municipality, 'contacto_canal': offer.contact_channel,
        'contacto_valor': offer.contact_value,
        'contacto_consentido_por': offer.contact_consent_by.public_id if offer.contact_consent_by_id else None,
        'visibilidad': offer.visibility, 'association_id': offer.association_id,
        'campos_publicos': offer.public_fields,
        'photo_ids': sorted(str(pk) for pk in offer.photos.values_list('pk', flat=True)),
        'motivo_pausa': offer.pause_reason, 'nota_reserva': offer.reservation_note,
        'closure_kind': offer.closure_kind, 'movement_id': offer.movement_id,
    })


# --- Lecturas ------------------------------------------------------------------------------


def visible_offers(actor):
    """Ofertas que la cuenta puede leer, con el papel que tiene en cada una."""
    managed, now = managed_ranches(actor), timezone.now()
    audience = Q(status__in=LISTED_STATUSES, association_id__in=audience_associations(managed, now)) & availability.AVAILABLE
    return _annotated(now).filter(Q(ranch_id__in=managed) | audience), managed


def list_filters(queryset, managed, params):
    """Los filtros de la audiencia solo miran lo publicado; nunca la ficha del animal."""
    if 'association_id' in params:
        queryset = queryset.filter(association_id=params['association_id'])
    if 'status' in params:
        queryset = queryset.filter(status=params['status'])
    if 'municipio' in params:
        queryset = queryset.filter(municipality__iexact=params['municipio'].strip())
    # Lo publicado se busca en lo que se fijó al publicar. La ficha solo se mira en borradores
    # propios de una estancia abierta: tras una salida no revela cambios del nuevo dueño.
    draft = Q(ranch_id__in=managed, status='DRAFT', stay__status='OPEN')
    if 'raza_codigo' in params:
        value = params['raza_codigo']
        queryset = queryset.filter((draft & Q(animal__breed_code=value)) | Q(public_snapshot__raza_codigo=value))
    if 'sexo' in params:
        value = params['sexo']
        stored = 'UNKNOWN' if value == 'UNDETERMINED' else value
        queryset = queryset.filter((draft & Q(animal__sex=stored)) | Q(public_snapshot__sexo=value))
    return queryset


def represent(offer, managed, *, contact=False):
    return manager_data(offer) if offer.ranch_id in managed else public_data(offer, contact=contact)


def detail(actor, offer_id):
    queryset, managed = visible_offers(actor)
    offer = queryset.filter(pk=offer_id).first()
    if offer is None:
        raise NotFound()
    return represent(offer, managed, contact=True)


# --- Escrituras ----------------------------------------------------------------------------


def receipt_for(actor, operation_id):
    """Acuse de ADR-005: la base común de la operación confirmada, sin la oferta."""
    operation = Operacion.objects.get(author=actor, operation_id=operation_id)
    return {
        'operation_id': str(operation.operation_id), 'status': operation.status,
        'received_at': instant(operation.received_at),
        'resource_id': str(operation.resource_id) if operation.resource_id else None,
        'resource_version': operation.resource_version,
    }


def _without_contact_value(data):
    """El acuse durable no guarda el medio de contacto, igual que la auditoría."""
    contact = {key: value for key, value in data['contacto_autorizado'].items() if key != 'valor'}
    return {**data, 'contacto_autorizado': contact}


def write(actor, ranch_id, mode, values, kind, target, request_id, change):
    """Autoriza bajo bloqueos y confirma oferta, acuse y auditoría juntos.

    ``change(ranch)`` devuelve la oferta y su auditoría (``None`` si no hubo cambio efectivo).
    Un reintento con la misma identidad vuelve a autorizar y devuelve el resultado guardado
    sin aplicar nada otra vez; ese resultado no repite el valor del contacto.
    """
    with transaction.atomic():
        authorize(actor, ranch_id, mode)
        fingerprint, replay = operation_replay(actor, kind, values, target, ranch_id=ranch_id)
        ranch = lock_ranch(ranch_id)
        authorize(actor, ranch_id, mode)
        if replay is None:
            offer, audit = change(ranch)
            replay = manager_data(load(offer.pk))
            operation = confirm_operation(actor, ranch, kind, values, fingerprint, offer,
                                          _without_contact_value(replay))
            if audit is not None:
                before = audit.get('before')
                ContextoAuditoria(
                    ambito=ambito_rancho(ranch), actor=actor, accion=audit['action'], motivo=audit.get('motivo', ''),
                    operacion=operation, request_id=request_id, sensibles=AUDIT_SENSITIVE,
                ).registrar(offer, antes=before, despues=audit['after'],
                            version_antes=offer.version - 1 if before is not None else None,
                            version_despues=offer.version)
        return replay, receipt_for(actor, values['operation_id'])


def _photos(ranch, animal_id, ids):
    try:
        return evidence_by_animal(ranch.pk, ids, [PHOTO_PURPOSE], [animal_id]).get(animal_id, [])
    except ValidationError:
        raise ValidationError({'photo_ids': 'La foto no está disponible o no es una foto comercial de este rancho.'}) from None


def _open_stay(ranch, animal_id):
    """Estancia abierta del animal en el rancho, con el animal bloqueado."""
    stay = EstanciaAnimal.objects.select_related('animal', 'ranch').filter(
        ranch=ranch, animal_id=animal_id, status='OPEN',
    ).first()
    if stay is None:
        return None
    Animal.objects.select_for_update().get(pk=animal_id)
    stay.refresh_from_db()
    return stay if stay.status == 'OPEN' else None


def _inventory(stay):
    from apps.animals.projections import state_input
    if stay.animal.registry_status in availability.INELIGIBLE_REGISTRY_STATES:
        return stay.animal.registry_status
    return state_input(stay, ranch_today(stay.ranch))['estado_inventario']


def _locked(ranch, offer_id, values):
    offer = Offer.objects.select_for_update().filter(pk=offer_id, ranch=ranch).first()
    if offer is None:
        raise NotFound()
    if offer.version != values['base_version']:
        raise VersionConflict()
    return offer


def _apply_fields(offer, values):
    names = {'descripcion': 'description', 'precio_mxn': 'price_mxn', 'municipio': 'municipality',
             'visibilidad': 'visibility'}
    for public, internal in names.items():
        if public in values:
            setattr(offer, internal, values[public])
    if 'contacto_autorizado' in values:
        contact = values['contacto_autorizado']
        if (offer.contact_channel, offer.contact_value) != (contact['canal'], contact['valor']):
            # Otro contacto exige que el dueño vuelva a consentirlo al publicar.
            offer.contact_consent_by = offer.contact_consent_at = None
        offer.contact_channel, offer.contact_value = contact['canal'], contact['valor']


def _comparable(channel, value):
    return value if channel == 'PHONE' else value.lower()


def _own_contact(actor, channel):
    """Contacto de la cuenta que su titular puede autorizar; ``None`` si no tiene uno.

    Con la verificación de contactos activa solo cuenta el verificado: un número sin
    verificar puede ser de otra persona. La demostración sin verificación
    (``CONTACT_VERIFICATION_REQUIRED=false``) no tiene contactos verificados que exigir.
    """
    value, verified = (actor.phone, actor.phone_verified) if channel == 'PHONE' else (actor.email, actor.email_verified)
    if not value or (settings.CONTACT_VERIFICATION_REQUIRED and not verified):
        return None
    return _comparable(channel, value)


def _current_consent(offer):
    owner = offer.contact_consent_by
    return bool(owner and offer.contact_consent_at and owner.is_active and owner.status == 'ACTIVE'
                and _own_contact(owner, offer.contact_channel) == _comparable(offer.contact_channel, offer.contact_value))


def create_draft(actor, ranch, values):
    if not EstanciaAnimal.objects.filter(ranch=ranch, animal_id=values['animal_id']).exclude(status='ANNULLED').exists():
        raise NotFound()  # Un animal ajeno responde igual que uno inexistente.
    stay = _open_stay(ranch, values['animal_id'])
    if stay is None or _inventory(stay) != 'ACTIVE':
        raise StateConflict()
    if Offer.objects.filter(stay=stay).exclude(status='CLOSED').exists():
        raise StateConflict()
    photos = _photos(ranch, stay.animal_id, values['photo_ids'])
    offer = Offer(**metadata(actor), ranch=ranch, animal=stay.animal, stay=stay)
    _apply_fields(offer, values)
    try:
        with transaction.atomic():
            offer.save()
    except IntegrityError as exc:
        if getattr(getattr(exc.__cause__, 'diag', None), 'constraint_name', None) != 'uniq_open_offer_per_stay':
            raise
        raise StateConflict() from exc
    offer.photos.set(photos)
    return offer, {'action': 'CREATE', 'after': _audit_data(offer)}


def edit(actor, ranch, offer_id, values):
    offer = _locked(ranch, offer_id, values)
    if offer.status not in EDITABLE_STATUSES:
        raise StateConflict()
    if 'ANIMAL_NOT_AVAILABLE' in availability.unavailable_reasons(load(offer.pk)):
        # El borrador de un animal que murió o salió se conserva, pero ya no se edita.
        raise StateConflict()
    before = _audit_data(offer)
    _apply_fields(offer, values)
    photos = _photos(ranch, offer.animal_id, values['photo_ids']) if 'photo_ids' in values else None
    after = {**_audit_data(offer), **({'photo_ids': sorted(str(photo.pk) for photo in photos)} if photos is not None else {})}
    if after == before:
        return offer, None
    offer.version += 1
    offer.updated_by = actor
    offer.save()
    if photos is not None:
        offer.photos.set(photos)
    return offer, {'action': 'UPDATE', 'before': before, 'after': after}


def publish(actor, ranch, offer_id, values):
    offer = _locked(ranch, offer_id, values)
    if offer.status not in EDITABLE_STATUSES:
        raise StateConflict()
    stay = _open_stay(ranch, offer.animal_id)
    if stay is None or stay.pk != offer.stay_id or _inventory(stay) != 'ACTIVE':
        raise StateConflict()
    photos = list(offer.photos.all())
    if not photos:
        raise ValidationError({'photo_ids': 'Publicar requiere al menos una foto comercial.'})
    _photos(ranch, offer.animal_id, [photo.pk for photo in photos])
    audience = values['audiencia_confirmada']
    if audience['visibilidad'] != offer.visibility:
        raise ValidationError({'audiencia_confirmada': 'La audiencia confirmada no es la de la oferta.'})
    affiliation = Afiliacion.objects.filter(q_viva(timezone.now()),
        ranch=ranch, status=availability.PUBLISHABLE_AFFILIATION, association__status='ACTIVE',
    ).first()
    if affiliation is None:
        # Sin afiliación activa no existe la audiencia de asociación, y una baja pedida detiene
        # nuevas comparticiones (REGLAS §2.4). No se publica a nadie más.
        raise StateConflict()
    if affiliation.association_id != audience['association_id']:
        raise ValidationError({'audiencia_confirmada': 'La asociación confirmada no es la del rancho.'})
    if _own_contact(actor, offer.contact_channel) != _comparable(offer.contact_channel, offer.contact_value):
        raise ValidationError({'contacto_autorizado': 'Solo puedes autorizar un medio de contacto verificado de tu propia cuenta.'})
    link = availability.active_links().filter(
        user=actor, ranch=ranch, scope_type='RANCH', profile='OWNER',
    ).first()
    if link is None:
        raise PermissionDenied()
    before, now = _audit_data(offer), timezone.now()
    offer.public_fields = values['campos_publicos_confirmados']
    offer.public_snapshot = _snapshot(stay, offer.public_fields)
    offer.status, offer.association, offer.affiliation = 'PUBLISHED', affiliation.association, affiliation
    offer.publisher_link, offer.publisher_access_revision = link, link.access_revision
    offer.published_at, offer.published_by = now, actor
    offer.contact_consent_by, offer.contact_consent_at = actor, now
    offer.pause_reason = ''
    offer.version += 1
    offer.updated_by = actor
    offer.save()
    return offer, {'action': 'UPDATE', 'before': before, 'after': _audit_data(offer)}


def pause(actor, ranch, offer_id, values):
    offer = _locked(ranch, offer_id, values)
    if offer.status not in LISTED_STATUSES:
        raise StateConflict()
    before = _audit_data(offer)
    # Pausar una reservada la libera: republicar vuelve a comprobar todas las condiciones.
    offer.status, offer.pause_reason = 'PAUSED', values['motivo']
    offer.reserved_at, offer.reservation_note = None, ''
    offer.version += 1
    offer.updated_by = actor
    offer.save()
    return offer, {'action': 'UPDATE', 'before': before, 'after': _audit_data(offer), 'motivo': values['motivo']}


def reserve(actor, ranch, offer_id, values):
    offer = _locked(ranch, offer_id, values)
    if offer.status != 'PUBLISHED':
        raise StateConflict()
    stay = _open_stay(ranch, offer.animal_id)
    if stay is None or stay.pk != offer.stay_id or _inventory(stay) != 'ACTIVE':
        raise StateConflict()
    if availability.unavailable_reasons(load(offer.pk)):
        # Sin el permiso o la audiencia que la sostenían no hay oferta disponible que reservar.
        raise StateConflict()
    before = _audit_data(offer)
    # Solo cambia la oferta: ni estancia, ni custodio, ni asiento o cobro.
    offer.status, offer.reserved_at = 'RESERVED', timezone.now()
    offer.reservation_note = values.get('nota_reserva', '')
    offer.version += 1
    offer.updated_by = actor
    offer.save()
    return offer, {'action': 'UPDATE', 'before': before, 'after': _audit_data(offer)}


def close(actor, ranch, offer_id, values):
    offer = _locked(ranch, offer_id, values)
    if offer.status not in (*LISTED_STATUSES, 'PAUSED'):
        raise StateConflict()
    movement = None
    if 'movement_id' in values:
        # Venta confirmada: la salida por venta ya registrada de esta misma estancia.
        movement = AnimalFact.objects.filter(
            pk=values['movement_id'], stay_id=offer.stay_id, animal_id=offer.animal_id,
            kind='EXIT', exit_reason='VENTA', annulled=False,
        ).first()
        if movement is None:
            raise ValidationError({'movement_id': 'No corresponde a una venta confirmada de este animal en el rancho.'})
    before = _audit_data(offer)
    offer.status, offer.closed_at, offer.closed_by = 'CLOSED', timezone.now(), actor
    offer.closure_kind = 'SALE' if movement else 'COMMERCIAL'
    offer.closure_reason, offer.movement = values['motivo_cierre'], movement
    offer.version += 1
    offer.updated_by = actor
    offer.save()
    return offer, {'action': 'CLOSE', 'before': before, 'after': _audit_data(offer), 'motivo': values['motivo_cierre']}
