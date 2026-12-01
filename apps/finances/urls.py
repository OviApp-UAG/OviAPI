from django.urls import path

from .views import FinancialEntryListView, FinancialPaymentView, FinancialPeriodListView

urlpatterns = [
    path('ranches/<uuid:ranch_id>/financial-entries/', FinancialEntryListView.as_view(), name='financial-entry-list'),
    path('ranches/<uuid:ranch_id>/financial-entries/<uuid:entry_id>/payments/',
         FinancialPaymentView.as_view(), name='financial-payment-create'),
    path('ranches/<uuid:ranch_id>/financial-periods/', FinancialPeriodListView.as_view(), name='financial-period-list'),
]
