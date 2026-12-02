"""Oferta comercial de un animal (RF-21, REGLAS §12, DOC-003 «Oferta»).

Una oferta pertenece a un rancho publicador y a la estancia del animal en ese rancho. No
guarda dirección, expediente ni cobro: solo lo que el dueño confirma publicar. La reserva
es un estado comercial; no cambia la estancia ni al custodio del animal.
"""
from django.conf import settings
from django.db import models
from django.db.models import Q

from apps.core.base_models import BaseRegistro

OFFER_STATUSES = ('DRAFT', 'PUBLISHED', 'PAUSED', 'RESERVED', 'CLOSED')
#: Estados en los que la audiencia puede encontrar la oferta.
LISTED_STATUSES = ('PUBLISHED', 'RESERVED')
VISIBILITIES = ('ASSOCIATION',)
CONTACT_CHANNELS = ('PHONE', 'EMAIL')
#: Cierre pedido por una persona (venta enlazada o retiro comercial) y cierres que aplica el
#: servidor cuando el animal o el permiso dejan de sostener la disponibilidad.
CLOSURE_KINDS = ('SALE', 'COMMERCIAL', 'DEATH', 'SLAUGHTER', 'EXIT', 'PERMISSION_WITHDRAWN')


class Offer(BaseRegistro):
    ranch = models.ForeignKey('core.Ranch', on_delete=models.PROTECT, related_name='offers')
    animal = models.ForeignKey('core.Animal', on_delete=models.PROTECT, related_name='offers')
    stay = models.ForeignKey('core.EstanciaAnimal', on_delete=models.PROTECT, related_name='offers')
    status = models.CharField(max_length=20, default='DRAFT')
    description = models.CharField(max_length=1000)
    # Nulo significa «Precio a consultar»; nunca se convierte en cero.
    price_mxn = models.DecimalField(max_digits=12, decimal_places=2, null=True, blank=True)
    municipality = models.CharField(max_length=120)
    contact_channel = models.CharField(max_length=10)
    contact_value = models.CharField(max_length=254)
    # El consentimiento es del dueño que confirma la publicación, no de quien preparó el borrador.
    contact_consent_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='+',
    )
    contact_consent_at = models.DateTimeField(null=True, blank=True)
    visibility = models.CharField(max_length=20, default='ASSOCIATION')
    # Audiencia confirmada al publicar: la asociación con la que el rancho estaba afiliado.
    association = models.ForeignKey(
        'core.Association', on_delete=models.PROTECT, null=True, blank=True, related_name='offers',
    )
    # La afiliación y el vínculo exactos que sostenían la publicación. Si cualquiera de los dos
    # se retira, la oferta deja de estar disponible y no revive con una afiliación o una
    # concesión posteriores: hay que volver a confirmarla.
    affiliation = models.ForeignKey(
        'core.Afiliacion', on_delete=models.PROTECT, null=True, blank=True, related_name='offers',
    )
    publisher_link = models.ForeignKey(
        'core.Vinculo', on_delete=models.PROTECT, null=True, blank=True, related_name='published_offers',
    )
    publisher_access_revision = models.PositiveIntegerField(null=True, blank=True)
    # Campos del animal que el dueño eligió mostrar y su valor fijado al publicar. Lo que
    # cambie después en la ficha (incluso con otro dueño) no modifica la oferta.
    public_fields = models.JSONField(default=list)
    public_snapshot = models.JSONField(null=True, blank=True)
    photos = models.ManyToManyField('core.EvidenceFile', blank=True, related_name='offers')
    published_at = models.DateTimeField(null=True, blank=True)
    published_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='+',
    )
    pause_reason = models.CharField(max_length=1000, blank=True, default='')
    reserved_at = models.DateTimeField(null=True, blank=True)
    reservation_note = models.CharField(max_length=500, blank=True, default='')
    closed_at = models.DateTimeField(null=True, blank=True)
    closed_by = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.PROTECT, null=True, blank=True, related_name='+',
    )
    closure_kind = models.CharField(max_length=24, blank=True, default='')
    closure_reason = models.CharField(max_length=1000, blank=True, default='')
    # Salida por venta ya confirmada (hecho EXIT/VENTA de la misma estancia). No es un cobro.
    movement = models.ForeignKey(
        'core.AnimalFact', on_delete=models.PROTECT, null=True, blank=True, related_name='offers',
    )

    class Meta:
        app_label = 'core'
        indexes = [
            models.Index(fields=['association', 'status'], name='offer_audience_status'),
            models.Index(fields=['ranch', 'status'], name='offer_ranch_status'),
        ]
        constraints = [
            models.CheckConstraint(condition=Q(status__in=OFFER_STATUSES), name='offer_known_status'),
            models.CheckConstraint(condition=Q(visibility__in=VISIBILITIES), name='offer_known_visibility'),
            models.CheckConstraint(condition=Q(contact_channel__in=CONTACT_CHANNELS), name='offer_known_contact_channel'),
            models.CheckConstraint(condition=~Q(description='') & ~Q(municipality='') & ~Q(contact_value=''),
                                   name='offer_public_text_not_empty'),
            models.CheckConstraint(condition=Q(price_mxn__isnull=True) | Q(price_mxn__gt=0), name='offer_price_positive_or_unknown'),
            # Una sola oferta sin cerrar por estancia: el historial son las cerradas.
            models.UniqueConstraint(fields=['stay'], condition=~Q(status='CLOSED'), name='uniq_open_offer_per_stay'),
            # Publicada o reservada exige publicación, audiencia y consentimiento registrados.
            models.CheckConstraint(
                condition=~Q(status__in=LISTED_STATUSES) | Q(
                    published_at__isnull=False, published_by__isnull=False, association__isnull=False,
                    affiliation__isnull=False, publisher_link__isnull=False,
                    publisher_access_revision__isnull=False,
                    contact_consent_by__isnull=False, contact_consent_at__isnull=False,
                    public_snapshot__isnull=False,
                ),
                name='offer_listed_requires_confirmation',
            ),
            models.CheckConstraint(
                condition=(Q(status='CLOSED') & Q(closed_at__isnull=False) & Q(closure_kind__in=CLOSURE_KINDS))
                | (~Q(status='CLOSED') & Q(closed_at__isnull=True) & Q(closure_kind='')),
                name='offer_closure_consistent',
            ),
            # Cierre por venta y movimiento van juntos: no se registra una venta inexistente.
            models.CheckConstraint(
                condition=(Q(closure_kind='SALE') & Q(movement__isnull=False))
                | (~Q(closure_kind='SALE') & Q(movement__isnull=True)),
                name='offer_sale_requires_movement',
            ),
        ]
