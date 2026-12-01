from django.urls import path
from .views import AuthorizationView, OperationsView, OperationReceiptView

urlpatterns = [
    path("sync/authorization/", AuthorizationView.as_view(), name="sync-authorization"),
    path("sync/operations/", OperationsView.as_view(), name="sync-operations"),
    path("sync/operations/<uuid:operation_id>/", OperationReceiptView.as_view(), name="sync-operation-receipt"),
]
