from django.urls import path

from .views import OfferDetailView, OffersView, OfferTransitionView, RanchOffersView, RanchOfferView

urlpatterns = [
    path('offers/', OffersView.as_view(), name='offers'),
    path('offers/<uuid:offer_id>/', OfferDetailView.as_view(), name='offer-detail'),
    path('ranches/<uuid:ranch_id>/offers/', RanchOffersView.as_view(), name='ranch-offers'),
    path('ranches/<uuid:ranch_id>/offers/<uuid:offer_id>/', RanchOfferView.as_view(), name='ranch-offer'),
]
for transition in OfferTransitionView.TRANSITIONS:
    urlpatterns.append(path(
        f'ranches/<uuid:ranch_id>/offers/<uuid:offer_id>/{transition}/',
        OfferTransitionView.as_view(transition=transition), name=f'ranch-offer-{transition}',
    ))
