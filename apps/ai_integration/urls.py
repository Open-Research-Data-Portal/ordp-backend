from django.urls import path
from .views import (
    NextJobView,
    JobResultView,
    FileAnalysisDetailView,
    MetadataSuggestionsView,
    MetadataSuggestionDecisionView,
)

urlpatterns = [
    path("internal/ai-jobs/next/", NextJobView.as_view(), name="internal-ai-job-next"),
    path("internal/ai-jobs/<uuid:job_id>/result/", JobResultView.as_view(), name="internal-ai-job-result"),
    path("api/files/<str:file_id>/analysis/", FileAnalysisDetailView.as_view(), name="file-analysis-detail"),
    path(
        "api/datasets/<str:target_id>/metadata-suggestions/",
        MetadataSuggestionsView.as_view(),
        name="dataset-metadata-suggestions",
    ),
    path(
        "api/datasets/<str:target_id>/metadata-suggestions/<str:field_name>/",
        MetadataSuggestionDecisionView.as_view(),
        name="dataset-metadata-suggestion-decision",
    ),
    path(
        "api/proposals/<str:target_id>/metadata-suggestions/",
        MetadataSuggestionsView.as_view(),
        name="proposal-metadata-suggestions",
    ),
    path(
        "api/proposals/<str:target_id>/metadata-suggestions/<str:field_name>/",
        MetadataSuggestionDecisionView.as_view(),
        name="proposal-metadata-suggestion-decision",
    ),
]

