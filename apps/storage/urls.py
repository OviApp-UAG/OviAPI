from django.urls import path

from .views import FileCollectionView, FileDetailView, FileDownloadView

urlpatterns = [
    path('files/', FileCollectionView.as_view()),
    path('files/<uuid:file_id>/', FileDetailView.as_view()),
    path('files/<uuid:file_id>/download/', FileDownloadView.as_view()),
]
