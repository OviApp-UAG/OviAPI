from django.urls import path
from .views import (AuthorizationView, OperationsView, OperationReceiptView, ConflictListView,
    ConflictResolveView, OperationsBatchView, PendingSummaryView, HistoricalReviewListView,
    HistoricalReviewResolveView)

urlpatterns = [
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
