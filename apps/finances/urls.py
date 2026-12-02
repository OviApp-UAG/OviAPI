from django.urls import path

from .views import (CashReportView, FeedBudgetReportView, FinancialEntryDetailView,
                    FinancialAdjustmentView, FinancialEntryListView, FinancialPaymentView,
                    FinancialPeriodCloseView, FinancialPeriodListView, FinancialPeriodPrepareView,
                    FinancialPeriodReopenView)

urlpatterns = [
    path('ranches/<uuid:ranch_id>/financial-entries/', FinancialEntryListView.as_view(), name='financial-entry-list'),
    path('ranches/<uuid:ranch_id>/financial-entries/<uuid:entry_id>/',
         FinancialEntryDetailView.as_view(), name='financial-entry-detail'),
    path('ranches/<uuid:ranch_id>/financial-entries/<uuid:entry_id>/payments/',
         FinancialPaymentView.as_view(), name='financial-payment-create'),
    path('ranches/<uuid:ranch_id>/financial-entries/<uuid:entry_id>/adjustments/',
         FinancialAdjustmentView.as_view(), name='financial-adjustment-create'),
    path('ranches/<uuid:ranch_id>/financial-periods/', FinancialPeriodListView.as_view(), name='financial-period-list'),
    path('ranches/<uuid:ranch_id>/financial-periods/<uuid:period_id>/prepare/',
         FinancialPeriodPrepareView.as_view(), name='financial-period-prepare'),
    path('ranches/<uuid:ranch_id>/financial-periods/<uuid:period_id>/close/',
         FinancialPeriodCloseView.as_view(), name='financial-period-close'),
    path('ranches/<uuid:ranch_id>/financial-periods/<uuid:period_id>/reopen/',
         FinancialPeriodReopenView.as_view(), name='financial-period-reopen'),
    path('ranches/<uuid:ranch_id>/reports/cash/', CashReportView.as_view(), name='financial-cash-report'),
    path('associations/<uuid:association_id>/ranches/<uuid:ranch_id>/reports/cash/', CashReportView.as_view(), name='institutional-financial-cash-report'),
    path('associations/<uuid:association_id>/ranches/<uuid:ranch_id>/financial-entries/',
         FinancialEntryListView.as_view(http_method_names=['get', 'head', 'options']),
         name='institutional-financial-entry-list'),
    path('associations/<uuid:association_id>/ranches/<uuid:ranch_id>/financial-entries/<uuid:entry_id>/',
         FinancialEntryDetailView.as_view(), name='institutional-financial-entry-detail'),
    path('associations/<uuid:association_id>/ranches/<uuid:ranch_id>/financial-periods/',
         FinancialPeriodListView.as_view(http_method_names=['get', 'head', 'options']),
         name='institutional-financial-period-list'),
    path('ranches/<uuid:ranch_id>/reports/feed-budget/', FeedBudgetReportView.as_view(), name='financial-feed-budget-report'),
]
