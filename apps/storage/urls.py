from django.urls import path

from .views import BirthEvidenceRemindersView, FileCollectionView, FileDetailView, FileDownloadView
from .historical import HistoricalEvidenceView

urlpatterns = [
    path('files/', FileCollectionView.as_view()),
    path('files/<uuid:file_id>/', FileDetailView.as_view()),
    path('files/<uuid:file_id>/download/', FileDownloadView.as_view()),
    path('ranches/<uuid:ranch_id>/birth-evidence-reminders/', BirthEvidenceRemindersView.as_view()),
    path('sync/operations/<uuid:operation_id>/evidence/', HistoricalEvidenceView.as_view(), name='historical-evidence'),
]
