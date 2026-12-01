from django.urls import path

from .views import (CashReportView, FeedBudgetReportView, FinancialEntryDetailView,
                    FinancialEntryListView, FinancialPaymentView, FinancialPeriodListView)

urlpatterns = [
    path('ranches/<uuid:ranch_id>/financial-entries/', FinancialEntryListView.as_view(), name='financial-entry-list'),
    path('ranches/<uuid:ranch_id>/financial-entries/<uuid:entry_id>/',
         FinancialEntryDetailView.as_view(), name='financial-entry-detail'),
    path('ranches/<uuid:ranch_id>/financial-entries/<uuid:entry_id>/payments/',
         FinancialPaymentView.as_view(), name='financial-payment-create'),
    path('ranches/<uuid:ranch_id>/financial-periods/', FinancialPeriodListView.as_view(), name='financial-period-list'),
    path('ranches/<uuid:ranch_id>/reports/cash/', CashReportView.as_view(), name='financial-cash-report'),
    path('ranches/<uuid:ranch_id>/reports/feed-budget/', FeedBudgetReportView.as_view(), name='financial-feed-budget-report'),
]
