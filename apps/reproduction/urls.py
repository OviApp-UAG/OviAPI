from django.urls import path
from .birth_corrections import BirthCorrectionView
from .birth_reads import BirthDetailView
from .reproductive_events import BreedingEventsView, PregnancyLossView
from .correction_views import (AssociationBirthReviewsView, AssociationCorrectionsView, ConsolidationCollectionView, ConsolidationDetailView,
    ConsolidationResolveView, ConsolidationCancelView, InstitutionalReviewsView, InstitutionalReviewResolveView)
from .views import (
    AssociationDuplicateReviewsView, ReservationView, ReservationHeartbeatView, ReservationReleaseView, BirthsView,
    DuplicateReviewsView, DuplicateReviewResolveView, PregnanciesView,
)

urlpatterns = [
    path('ranches/<uuid:ranch_id>/breeding-events/', BreedingEventsView.as_view(), name='breeding-events'),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/pregnancies/', PregnanciesView.as_view(), name='animal-pregnancies'),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/pregnancy-losses/', PregnancyLossView.as_view(), name='pregnancy-losses'),
    path('associations/<uuid:association_id>/birth-reviews/', AssociationBirthReviewsView.as_view()),
    path('associations/<uuid:association_id>/ranches/<uuid:ranch_id>/birth-reviews/<uuid:review_id>/resolve/',
         InstitutionalReviewResolveView.as_view()),
    path('associations/<uuid:association_id>/correction-requests/', AssociationCorrectionsView.as_view()),
    path('associations/<uuid:association_id>/duplicate-reviews/', AssociationDuplicateReviewsView.as_view()),
    path('associations/<uuid:association_id>/ranches/<uuid:ranch_id>/correction-requests/<uuid:correction_id>/resolve/',
         ConsolidationResolveView.as_view()),
    path('associations/<uuid:association_id>/ranches/<uuid:ranch_id>/duplicate-reviews/<uuid:review_id>/resolve/',
         DuplicateReviewResolveView.as_view()),
    path('ranches/<uuid:ranch_id>/correction-requests/', ConsolidationCollectionView.as_view()),
    path('ranches/<uuid:ranch_id>/correction-requests/<uuid:correction_id>/', ConsolidationDetailView.as_view()),
    path('ranches/<uuid:ranch_id>/correction-requests/<uuid:correction_id>/resolve/', ConsolidationResolveView.as_view()),
    path('ranches/<uuid:ranch_id>/correction-requests/<uuid:correction_id>/cancel/', ConsolidationCancelView.as_view()),
    path('ranches/<uuid:ranch_id>/birth-reviews/', InstitutionalReviewsView.as_view()),
    path('ranches/<uuid:ranch_id>/birth-reviews/<uuid:review_id>/resolve/', InstitutionalReviewResolveView.as_view()),
    path('ranches/<uuid:ranch_id>/births/', BirthsView.as_view(), name='births'),
    path('ranches/<uuid:ranch_id>/births/<uuid:birth_id>/', BirthDetailView.as_view(), name='birth-detail'),
    path('ranches/<uuid:ranch_id>/births/<uuid:birth_id>/corrections/', BirthCorrectionView.as_view(), name='birth-correction'),
    path('ranches/<uuid:ranch_id>/duplicate-reviews/', DuplicateReviewsView.as_view(), name='duplicate-reviews'),
    path('ranches/<uuid:ranch_id>/duplicate-reviews/<uuid:review_id>/resolve/', DuplicateReviewResolveView.as_view(), name='duplicate-review-resolve'),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/birth-reservations/', ReservationView.as_view(), name='birth-reservations'),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/birth-reservations/<uuid:reservation_id>/heartbeat/', ReservationHeartbeatView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/birth-reservations/<uuid:reservation_id>/', ReservationReleaseView.as_view()),
]
