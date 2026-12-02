"""Rutas de oferta comercial (DOC-002 §1.6.11). Las lecturas no escriben (ADR-008)."""
from rest_framework.response import Response

from apps.accounts.serializers import NameField, UUID4Field
from apps.core.domain import DomainAPIView
from apps.core.responses import request_id_for

from . import serializers as inputs
from . import services


def delivered(result, status=200):
    data, receipt = result
    return Response({'success': True, 'data': data, 'meta': {'receipt': receipt}}, status=status)


class OffersView(DomainAPIView):
    """GET offers/: ofertas de la audiencia de la cuenta y las de sus propios ranchos."""
    http_method_names = ['get', 'options']
    filters = {
        'association_id': UUID4Field().run_validation,
        'raza_codigo': NameField(min_length=1, max_length=40).run_validation,
        'sexo': inputs.SEX_FILTER.run_validation,
        'municipio': NameField(min_length=1, max_length=120).run_validation,
        'status': inputs.STATUS_FILTER.run_validation,
    }

    def get(self, request):
        queryset, managed = services.visible_offers(request.user)
        queryset = services.list_filters(queryset, managed, request.query_params)
        return self.page(queryset, lambda offer: services.represent(offer, managed))


class OfferDetailView(DomainAPIView):
    """GET offers/{id}/: la oferta y su contacto consentido; ajena o retirada es 404."""
    http_method_names = ['get', 'options']

    def get(self, request, offer_id):
        return Response(services.detail(request.user, offer_id))


class RanchOffersView(DomainAPIView):
    """POST R/offers/: prepara un borrador; preparar no publica."""
    http_method_names = ['post', 'options']

    def post(self, request, ranch_id):
        values = self.input(inputs.OfferInput)
        return delivered(services.write(
            request.user, ranch_id, 'prepare', values, 'OFFER_CREATE', str(ranch_id), request_id_for(request),
            lambda ranch: services.create_draft(request.user, ranch, values)), status=201)


class RanchOfferView(DomainAPIView):
    """PATCH R/offers/{id}/: edita un borrador o una pausada; no cambia estado ni animal."""
    http_method_names = ['patch', 'options']

    def patch(self, request, ranch_id, offer_id):
        values = self.input(inputs.OfferPatchInput)
        return delivered(services.write(
            request.user, ranch_id, 'prepare', values, 'OFFER_UPDATE', str(offer_id), request_id_for(request),
            lambda ranch: services.edit(request.user, ranch, offer_id, values)))


class OfferTransitionView(DomainAPIView):
    """POST R/offers/{id}/publish|pause|reserve|close/."""
    http_method_names = ['post', 'options']
    transition = None
    TRANSITIONS = {
        'publish': ('publish', inputs.PublishInput, 'OFFER_PUBLISH', services.publish),
        'pause': ('manage', inputs.PauseInput, 'OFFER_PAUSE', services.pause),
        'reserve': ('manage', inputs.ReserveInput, 'OFFER_RESERVE', services.reserve),
        'close': ('manage', inputs.CloseInput, 'OFFER_CLOSE', services.close),
    }

    def post(self, request, ranch_id, offer_id):
        mode, serializer, kind, change = self.TRANSITIONS[self.transition]
        values = self.input(serializer)
        return delivered(services.write(
            request.user, ranch_id, mode, values, kind, str(offer_id), request_id_for(request),
            lambda ranch: change(request.user, ranch, offer_id, values)))
