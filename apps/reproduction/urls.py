from django.urls import path
from .views import (
    ReservationView, ReservationHeartbeatView, ReservationReleaseView, BirthsView,
    DuplicateReviewsView, DuplicateReviewResolveView,
)

urlpatterns = [
    path('ranches/<uuid:ranch_id>/births/', BirthsView.as_view()),
    path('ranches/<uuid:ranch_id>/duplicate-reviews/', DuplicateReviewsView.as_view(), name='duplicate-reviews'),
    path('ranches/<uuid:ranch_id>/duplicate-reviews/<uuid:review_id>/resolve/', DuplicateReviewResolveView.as_view(), name='duplicate-review-resolve'),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/birth-reservations/', ReservationView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/birth-reservations/<uuid:reservation_id>/heartbeat/', ReservationHeartbeatView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/birth-reservations/<uuid:reservation_id>/', ReservationReleaseView.as_view()),
]
