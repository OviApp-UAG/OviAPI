from django.urls import path
from .views import ReservationView, ReservationHeartbeatView, ReservationReleaseView, BirthsView

urlpatterns = [
    path('ranches/<uuid:ranch_id>/births/', BirthsView.as_view(), name='births'),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/birth-reservations/', ReservationView.as_view(), name='birth-reservations'),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/birth-reservations/<uuid:reservation_id>/heartbeat/', ReservationHeartbeatView.as_view()),
    path('ranches/<uuid:ranch_id>/animals/<uuid:animal_id>/birth-reservations/<uuid:reservation_id>/', ReservationReleaseView.as_view()),
]
