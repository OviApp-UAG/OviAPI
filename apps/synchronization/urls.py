from django.urls import path
from .download_views import DownloadCollectionView, DownloadConfirmView, DownloadDetailView, DownloadPartView
from .views import (AuthorizationView, OperationsView, OperationReceiptView, ConflictListView,
    ConflictResolveView, OperationsBatchView, PendingSummaryView, HistoricalReviewListView,
    HistoricalReviewResolveView)

urlpatterns = [
    path('offline/downloads/', DownloadCollectionView.as_view(), name='offline-downloads'),
    path('offline/downloads/<uuid:download_id>/', DownloadDetailView.as_view(), name='offline-download-detail'),
    path('offline/downloads/<uuid:download_id>/parts/<int:part_number>/', DownloadPartView.as_view(), name='offline-download-part'),
    path('offline/downloads/<uuid:download_id>/confirm/', DownloadConfirmView.as_view(), name='offline-download-confirm'),
    path("sync/authorization/", AuthorizationView.as_view(), name="sync-authorization"),
    path("sync/operations/", OperationsView.as_view(), name="sync-operations"),
    path("sync/batches/", OperationsBatchView.as_view(), name="sync-batches"),
    path("sync/pending/", PendingSummaryView.as_view(), name="sync-pending"),
    path("sync/reviews/", HistoricalReviewListView.as_view(), name="sync-reviews"),
    path("sync/reviews/<uuid:review_id>/resolve/", HistoricalReviewResolveView.as_view(), name="sync-review-resolve"),
    path("sync/operations/<uuid:operation_id>/", OperationReceiptView.as_view(), name="sync-operation-receipt"),
    path("sync/conflicts/", ConflictListView.as_view(), name="sync-conflicts"),
    path("sync/conflicts/<uuid:operation_id>/resolve/", ConflictResolveView.as_view(), name="sync-conflict-resolve"),
]
