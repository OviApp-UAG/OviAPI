"""Disponibilidad vinculada de una oferta (RF-21, REGLAS §12, DOC-003 «Oferta», A-29).

Dos piezas:

- ``with_availability`` anota, sin escribir nada, si la oferta sigue sostenida por su animal,
  por el permiso del dueño que la confirmó y por la afiliación que es su audiencia. La
  lectura de la audiencia solo devuelve ofertas que cumplen las tres (ADR-008: un GET no
  cambia estados).
- ``on_animal_unavailable`` y ``on_exit`` cierran las ofertas en la misma transacción del
  hecho que las invalida, aunque ningún cliente pulse cerrar. Las llama
  ``apps.health.services`` al registrar muerte, salida o cierre de extravío, con el rancho ya
  bloqueado.
- ``on_permission_withdrawn`` y ``on_audience_ended`` cierran al retirar las facultades
  del publicador y al terminar la afiliación que sostiene la audiencia.
"""
from django.db.models import Exists, OuterRef, Q
from django.utils import timezone

from apps.accounts.access_policy import PermissionCode
from apps.associations.services import q_viva
from apps.auditing.services import ambito_rancho, registrar_auditoria

from .models import Offer

#: El catálogo 1.0 de perfiles (API-009) no trae ``commercial.prepare`` ni ``commercial.publish``.
#: REGLAS §2.3 trata «transferencia, venta y ofertas» con la misma facultad, así que se usan
#: los permisos de movimiento. Al publicarse un catálogo con permisos comerciales basta
#: cambiar estas tres constantes.
CONSULT_PERMISSION = PermissionCode.MOVEMENT_READ
PREPARE_PERMISSION = PermissionCode.MOVEMENT_DRAFT
PUBLISH_PERMISSION = PermissionCode.MOVEMENT_CONFIRM

#: Pedir la baja detiene nuevas comparticiones (REGLAS §2.4).
PUBLISHABLE_AFFILIATION = 'ACTIVE'
INELIGIBLE_REGISTRY_STATES = ('ANNULLED', 'UNDER_REVIEW')

CLOSURE_REASONS = {
    'SALE': 'Cierre automático: se confirmó la venta del animal.',
    'DEATH': 'Cierre automático: se registró la muerte del animal.',
    'SLAUGHTER': 'Cierre automático: se registró el sacrificio del animal.',
    'EXIT': 'Cierre automático: se confirmó la salida del animal del rancho.',
    'MISSING_CLOSED': 'Cierre automático: se cerró el extravío del animal sin recuperarlo.',
    'PERMISSION_WITHDRAWN': 'Cierre automático: se retiró el permiso que sostenía la publicación.',
}
#: Tipo de cierre según el motivo de la salida externa (apps.health.services.external_exit).
EXIT_CLOSURES = {'VENTA': 'SALE', 'SACRIFICIO': 'SLAUGHTER'}


def active_links(now=None):
    from apps.ranches.models import Vinculo
    now = now or timezone.now()
    return Vinculo.objects.filter(
        status='ACTIVE', valid_from__lte=now, user__is_active=True, user__status='ACTIVE',
    ).filter(Q(valid_until__isnull=True) | Q(valid_until__gt=now))


def with_availability(queryset, now=None):
    """Anota las tres condiciones de la disponibilidad. Solo lee."""
    from apps.animals.domain_models import AnimalFact
    from apps.associations.models import Afiliacion
    from apps.reproduction.models import CriaParto

    now = now or timezone.now()
    facts = AnimalFact.objects.filter(stay=OuterRef('stay_id'), annulled=False)
    recovered = AnimalFact.objects.filter(resolves=OuterRef('pk'), kind='RECOVERED', annulled=False)
    stillborn = CriaParto.objects.filter(
        animal=OuterRef('animal_id'), birth_condition='STILLBORN',
    ).exclude(birth__status='ANNULLED')
    # El mismo vínculo y la misma afiliación con que se publicó, sin cambios desde entonces.
    publisher = active_links(now).filter(
        pk=OuterRef('publisher_link_id'), user=OuterRef('published_by_id'), ranch=OuterRef('ranch_id'),
        scope_type='RANCH', profile='OWNER', permissions__contains=[PUBLISH_PERMISSION.value],
        access_revision=OuterRef('publisher_access_revision'),
    )
    audience = Afiliacion.objects.filter(q_viva(now),
        pk=OuterRef('affiliation_id'), ranch=OuterRef('ranch_id'), association=OuterRef('association_id'),
        association__status='ACTIVE',
    )
    return queryset.annotate(
        animal_left=Exists(facts.filter(kind__in=('DEATH', 'EXIT'))),
        animal_missing=Exists(facts.filter(kind='MISSING').filter(~Exists(recovered))),
        animal_stillborn=Exists(stillborn),
        publisher_valid=Exists(publisher),
        audience_valid=Exists(audience),
    )


#: Filtro de las ofertas anotadas que la audiencia puede ver.
AVAILABLE = Q(
    stay__status='OPEN', stay__exit_date__isnull=True, animal_left=False, animal_missing=False,
    animal_stillborn=False, publisher_valid=True, audience_valid=True,
) & ~Q(animal__registry_status__in=INELIGIBLE_REGISTRY_STATES)


def unavailable_reasons(offer):
    """Por qué una oferta anotada no está disponible; lista vacía si lo está."""
    reasons = []
    if (offer.stay.status != 'OPEN' or offer.stay.exit_date is not None or offer.animal_left
            or offer.animal_missing or offer.animal_stillborn
            or offer.animal.registry_status in INELIGIBLE_REGISTRY_STATES):
        reasons.append('ANIMAL_NOT_AVAILABLE')
    if offer.status != 'DRAFT':
        if not offer.publisher_valid:
            reasons.append('PUBLISHER_PERMISSION')
        if not offer.audience_valid:
            reasons.append('AUDIENCE')
    return reasons


def _close(offers, kind, actor, *, movement=None, reason=None, regla=None, effective_at=None):
    closed, now = [], effective_at or timezone.now()
    for offer in offers.select_for_update(of=('self',)).exclude(status='CLOSED').order_by('pk'):
        before = {'status': offer.status}
        offer.status = 'CLOSED'
        offer.closed_at, offer.closed_by = now, actor
        offer.closure_kind, offer.closure_reason = kind, reason or CLOSURE_REASONS[kind]
        offer.movement = movement if kind == 'SALE' else None
        offer.version += 1
        offer.updated_by = actor
        offer.save(update_fields=['status', 'closed_at', 'closed_by', 'closure_kind', 'closure_reason',
                                  'movement', 'version', 'updated_by', 'updated_at'])
        # El actor es la persona cuyo registro causó el cierre; el tipo de cierre dice que lo
        # aplicó el servidor. Sin esta auditoría la transacción del hecho se revierte.
        registrar_auditoria(
            ambito=ambito_rancho(offer.ranch_id), recurso=offer, accion='CLOSE', actor=actor,
            regla_sistema=regla, hora_efectiva=effective_at,
            motivo=offer.closure_reason, antes=before,
            despues={'status': 'CLOSED', 'closure_kind': kind,
                     'movement_id': str(movement.pk) if offer.movement_id else None},
            version_antes=offer.version - 1, version_despues=offer.version,
        )
        closed.append(offer)
    return closed


def on_animal_unavailable(stay, kind, actor, *, movement=None):
    """Muerte, sacrificio, salida, venta confirmada o extravío cerrado de la estancia.

    Cierra publicadas, reservadas y pausadas. Un borrador no tiene transición a ``CLOSED``
    (diagrama «Oferta de un animal»): se queda como borrador que ya no puede publicarse.
    """
    return _close(Offer.objects.filter(stay=stay).exclude(status='DRAFT'), kind, actor, movement=movement)


def on_missing_closed(stay, actor):
    """Extravío cerrado sin recuperar: una salida confirmada (REGLAS §7.3) con su propio motivo."""
    return _close(Offer.objects.filter(stay=stay).exclude(status='DRAFT'), 'EXIT', actor,
                  reason=CLOSURE_REASONS['MISSING_CLOSED'])


def on_exit(stay, exit_reason, actor, movement):
    return on_animal_unavailable(stay, EXIT_CLOSURES.get(exit_reason, 'EXIT'), actor, movement=movement)


def on_permission_withdrawn(ranch_id, user, actor):
    """Retiro del vínculo o del permiso del dueño que confirmó: sus publicaciones se cierran."""
    return _close(Offer.objects.filter(ranch_id=ranch_id, published_by=user).exclude(status='DRAFT'),
                  'PERMISSION_WITHDRAWN', actor)


def on_audience_ended(affiliation, actor, *, regla=None):
    """Fin de una afiliación: se cierran las ofertas publicadas con esa misma afiliación."""
    return _close(Offer.objects.filter(affiliation=affiliation).exclude(status='DRAFT'),
                  'PERMISSION_WITHDRAWN', actor, regla=regla, effective_at=affiliation.ended_at,
                  reason='Cierre automático: terminó la afiliación de la audiencia de la oferta.')
