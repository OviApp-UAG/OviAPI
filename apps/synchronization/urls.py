from django.urls import path
from .views import AuthorizationView, OperationsView, OperationReceiptView, ConflictListView, ConflictResolveView

urlpatterns = [
    path("sync/authorization/", AuthorizationView.as_view(), name="sync-authorization"),
    path("sync/operations/", OperationsView.as_view(), name="sync-operations"),
    path("sync/operations/<uuid:operation_id>/", OperationReceiptView.as_view(), name="sync-operation-receipt"),
    path("sync/conflicts/", ConflictListView.as_view(), name="sync-conflicts"),
    path("sync/conflicts/<uuid:operation_id>/resolve/", ConflictResolveView.as_view(), name="sync-conflict-resolve"),
]
