from django.urls import path

from .views import PrivacyRequestCollectionView, PrivacyRequestDetailView, PrivacyRequestResolveView


urlpatterns = [
    path('privacy-requests/', PrivacyRequestCollectionView.as_view(), name='privacy-requests'),
    path('privacy-requests/<uuid:request_id>/', PrivacyRequestDetailView.as_view(), name='privacy-request-detail'),
    path('privacy-requests/<uuid:request_id>/resolve/', PrivacyRequestResolveView.as_view(), name='privacy-request-resolve'),
]
