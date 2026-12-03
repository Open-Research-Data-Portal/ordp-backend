from django.urls import path
from . import views

urlpatterns = [
    path("<uuid:dataset_id>/download/", views.download_dataset, name="download-dataset"),
    path(
        "<uuid:dataset_id>/releases/<uuid:release_id>/download/",
        views.download_dataset_release,
        name="download-dataset-release",
    ),
    path(
        "<uuid:dataset_id>/releases/<uuid:release_id>/package/",
        views.download_dataset_release_package,
        name="download-dataset-release-package",
    ),
    path(
        "<uuid:dataset_id>/license/accept/",
        views.dataset_license_acceptance,
        name="dataset-license-acceptance",
    ),
    path("<uuid:dataset_id>/request-share/", views.request_share_access, name="request-share-access"),
    path("<uuid:dataset_id>/share-with/", views.share_with_user, name="share-with-user"),
    path("access-requests/queue/", views.access_request_queue, name="access-request-queue"),
    path("access-requests/<uuid:request_id>/vote/", views.vote_on_access_request, name="access-request-vote"),
    path("access-requests/<uuid:request_id>/owner-decision/", views.owner_decide_access_request, name="owner-decide-access-request"),
    path("<uuid:dataset_id>/invite-coauthor/", views.invite_coauthor, name="invite-coauthor"),
    path("invitations/<str:token>/", views.view_invitation, name="view-invitation"),
    path("<uuid:dataset_id>/invitations/<uuid:invitation_id>/revoke/", views.revoke_invitation, name="revoke-invitation"),
    path("claim-access/<str:token>/", views.claim_access, name="claim-access"),
]