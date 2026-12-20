from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from django.shortcuts import get_object_or_404
from django.db.models import Count, F
from django.db import transaction
from apps.accounts.permissions import IsReviewerOrAdmin, IsAdminOnly, IsReviewerOnly
from apps.access_control.services import has_permission
from apps.datasets.models import Dataset, PendingContentUpdate, DatasetProposal
from apps.datasets.serializers import PendingContentUpdateSerializer
from apps.metadata.models import FallbackThumbnail
from apps.notifications.services import notify
from apps.notifications.models import Notification
from django.contrib.auth import get_user_model
from apps.datasets.services.assignment import MIN_REVIEWERS
from apps.datasets.services.storage import presigned_download_url
from .models import (
    ModerationDecision,
    DatasetReviewerAssignment,
    ThumbnailSuggestion,
    DatasetDeletionRequest,
    DeletionRequestVote,
)
from .serializers import ModerationQueueItemSerializer
from .services import resolve_deletion_request_votes, execute_hard_delete

def _resolve_thumbnail_suggestions(dataset):
    """Called only on approval. Majority-suggested fallback wins; a tie or no
    suggestions at all means we leave whatever attach_metadata auto-assigned —
    'the system decides its own'."""
    tally = (ThumbnailSuggestion.objects.filter(dataset=dataset)
             .values("fallback_thumbnail").annotate(n=Count("id")).order_by("-n"))
    if len(tally) >= 1 and (len(tally) == 1 or tally[0]["n"] > tally[1]["n"]):
        winner = FallbackThumbnail.objects.get(id=tally[0]["fallback_thumbnail"])
        Dataset.objects.filter(id=dataset.id).update(
            thumbnail_key=winner.image_key, thumbnail_source=Dataset.ThumbnailSource.FALLBACK_REVIEWER_SELECTED
        )
        FallbackThumbnail.objects.filter(id=winner.id).update(usage_count=F("usage_count") + 1)


@api_view(["GET"])
@permission_classes([IsReviewerOrAdmin])
def moderation_queue(request):
    from apps.access_control.services import has_permission

    if has_permission(request.user, "user.manage"):
        # Managers can see all active datasets regardless of status.
        qs = Dataset.objects.filter(
            is_active=True,
        ).distinct()
    else:
        # Approvers only see pending datasets assigned to them.
        qs = Dataset.objects.filter(
            status=Dataset.Status.PENDING,
            is_active=True,
            reviewer_assignments__reviewer=request.user,
        ).distinct()

    return Response(
        ModerationQueueItemSerializer(
            qs.order_by("created_at"),
            many=True,
        ).data
    )
@api_view(["GET"])
@permission_classes([IsReviewerOrAdmin])
def my_reviews(request):
    decisions = (
        ModerationDecision.objects
        .filter(reviewer=request.user)
        .select_related("dataset")
        .order_by("-decided_at")
    )

    data = [
        {
            "dataset_id": str(decision.dataset.id),
            "dataset_title": decision.dataset.title,
            "decision": decision.decision,
            "reason": decision.reason,
            "dataset_status": decision.dataset.status,
            "decided_at": decision.decided_at,
        }
        for decision in decisions
    ]

    return Response(data)

@api_view(["POST"])
@permission_classes([IsReviewerOrAdmin])
def moderate_dataset(request, dataset_id):
    dataset = get_object_or_404(
        Dataset,
        id=dataset_id,
        status=Dataset.Status.PENDING,
    )

    decision = request.data.get("decision")
    reason = (request.data.get("reason") or "").strip()

    if decision not in ModerationDecision.Decision.values:
        return Response(
            {
                "detail": (
                    "decision must be 'approved', "
                    "'changes_requested', or 'rejected'."
                )
            },
            status=400,
        )

    if (
        decision in (
            ModerationDecision.Decision.REJECTED,
            ModerationDecision.Decision.CHANGES_REQUESTED,
        )
        and not reason
    ):
        return Response(
            {
                "detail": (
                    "A reason is required to reject or "
                    "request changes on a dataset."
                )
            },
            status=400,
        )

    assigned = DatasetReviewerAssignment.objects.filter(
        dataset=dataset,
        reviewer=request.user,
    ).exists()

    can_approve = has_permission(request.user, "dataset.approve")
    can_publish = (
        decision == ModerationDecision.Decision.APPROVED
        and has_permission(request.user, "dataset.publish")
    )
    if not assigned and not can_approve and not can_publish:
        return Response(
            {"detail": "You are not assigned to review this dataset."},
            status=403,
        )

    if ModerationDecision.objects.filter(
        dataset=dataset,
        reviewer=request.user,
    ).exists():
        return Response(
            {"detail": "You have already submitted a decision for this dataset."},
            status=400,
        )

    ModerationDecision.objects.create(
        dataset=dataset,
        reviewer=request.user,
        decision=decision,
        reason=reason or None,
    )

    approve_votes = ModerationDecision.objects.filter(
        dataset=dataset,
        decision=ModerationDecision.Decision.APPROVED,
    ).count()

    reject_votes = ModerationDecision.objects.filter(
        dataset=dataset,
        decision=ModerationDecision.Decision.REJECTED,
    ).count()

    votes_cast = ModerationDecision.objects.filter(
        dataset=dataset,
    ).count()

    assigned_count = DatasetReviewerAssignment.objects.filter(
        dataset=dataset,
    ).count()

    if assigned_count < MIN_REVIEWERS:
        return Response(
    {"detail": "Your review decision has been submitted successfully."},
    status=200,
)

    if approve_votes >= 2:
        dataset.status = Dataset.Status.PUBLISHED
        dataset.save(update_fields=["status"])

        # A successful V1 moderation decision must also establish the first
        # immutable V2 release. If the legacy file manifest cannot be verified,
        # undo this approval vote and keep the dataset pending for remediation.
        from apps.datasets.services.publication import (
            PublicationError, publish_initial_dataset,
        )
        try:
            publish_initial_dataset(dataset, published_by=request.user)
        except (PublicationError, OSError, ValueError) as exc:
            dataset.status = Dataset.Status.PENDING
            dataset.save(update_fields=["status"])
            ModerationDecision.objects.filter(
                dataset=dataset, reviewer=request.user
            ).delete()
            return Response(
                {
                    "detail": (
                        "The dataset passed the reviewer vote threshold, but its initial "
                        "V2 release could not be created. Verify/backfill its stored files "
                        f"before approving again. Reason: {exc}"
                    )
                },
                status=409,
            )

        _resolve_thumbnail_suggestions(dataset)

        from apps.datasets.services.invitations import dispatch_pending_invitations
        dispatch_pending_invitations(dataset)

        notify(
            user=dataset.owner,
            notification_type=Notification.NotificationType.DATASET_APPROVED,
            message=f'Your dataset "{dataset.title}" has been published.',
            dataset=dataset,
            link_path=f"/datasets/{dataset.id}",
        )

        return Response(
            {
                "status": "approved",
                "approve_votes": approve_votes,
                "reject_votes": reject_votes,
                "votes_cast": votes_cast,
            },
            status=200,
        )

    if ModerationDecision.objects.filter(
        dataset=dataset,
        decision=ModerationDecision.Decision.CHANGES_REQUESTED,
    ).count() >= 2:
        dataset.status = Dataset.Status.CHANGES_REQUESTED
        dataset.save(update_fields=["status"])

        notify(
            user=dataset.owner,
            notification_type=Notification.NotificationType.CHANGES_REQUESTED,
            message=f'Changes were requested on "{dataset.title}".',
            dataset=dataset,
            reason=reason,
            link_path=f"/datasets/{dataset.id}",
        )

        return Response(
    {"detail": "Your review decision has been submitted successfully."},
    status=200,
)

    if ModerationDecision.objects.filter(
        dataset=dataset,
        decision=ModerationDecision.Decision.CHANGES_REQUESTED,
    ).count() >= 2:
        dataset.status = Dataset.Status.CHANGES_REQUESTED
        dataset.save(update_fields=["status"])

        notify(
            user=dataset.owner,
            notification_type=Notification.NotificationType.CHANGES_REQUESTED,
            message=f'Changes were requested on "{dataset.title}".',
            dataset=dataset,
            reason=reason,
            link_path=f"/datasets/{dataset.id}",
        )

        return Response(
    {"detail": "Your review decision has been submitted successfully."},
    status=200,
)

    if reject_votes >= 2:
        dataset.status = Dataset.Status.REJECTED
        dataset.save(update_fields=["status"])

        notify(
            user=dataset.owner,
            notification_type=Notification.NotificationType.DATASET_REJECTED,
            message=f'Your dataset "{dataset.title}" was rejected: {reason}',
            dataset=dataset,
            reason=reason,
            link_path=f"/datasets/{dataset.id}",
        )

        return Response(
            {
                "status": "rejected",
                "approve_votes": approve_votes,
                "reject_votes": reject_votes,
                "votes_cast": votes_cast,
            },
            status=200,
        )
    if votes_cast >= assigned_count:
        dataset.status = Dataset.Status.CHANGES_REQUESTED
        dataset.save(update_fields=["status"])

        notify(
            user=dataset.owner,
            notification_type=Notification.NotificationType.CHANGES_REQUESTED,
            message=f'Reviewers were split on "{dataset.title}"; please revise and resubmit.',
            dataset=dataset,
            reason=reason,
            link_path=f"/datasets/{dataset.id}",
        )

        return Response(
            {"status": "changes_requested", "approve_votes": approve_votes, "reject_votes": reject_votes, "votes_cast": votes_cast},
            status=200,
        )
    return Response(
    {"detail": "Your review decision has been submitted successfully."},
    status=200,
)

@api_view(["POST"])
@permission_classes([IsReviewerOrAdmin])
def suggest_thumbnail(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, status=Dataset.Status.PENDING)
    fallback_id = request.data.get("fallback_thumbnail_id")
    fallback = get_object_or_404(FallbackThumbnail, id=fallback_id, category=dataset.metadata.category)
    ThumbnailSuggestion.objects.update_or_create(
        dataset=dataset, reviewer=request.user, defaults={"fallback_thumbnail": fallback}
    )
    return Response({"status": "suggestion recorded"}, status=200)


@api_view(["GET"])
@permission_classes([IsReviewerOnly])
def content_update_queue(request):
    qs = PendingContentUpdate.objects.filter(status="pending").select_related("dataset", "submitted_by")
    return Response(PendingContentUpdateSerializer(qs, many=True).data)


@api_view(["GET"])
@permission_classes([IsReviewerOrAdmin])
def proposal_queue(request):
    """Queue of V2 dataset proposals awaiting review or filtered by status."""
    status_filter = request.query_params.get("status", DatasetProposal.Status.PENDING_REVIEW)
    qs = DatasetProposal.objects.select_related(
        "dataset", "base_release", "submitted_by", "submitted_by__profile"
    ).prefetch_related("votes", "files")

    if status_filter != "all":
        qs = qs.filter(status=status_filter)

    if not request.user.is_superuser:
        qs = qs.exclude(status=DatasetProposal.Status.DRAFT)

    dataset_id = request.query_params.get("dataset_id")
    if dataset_id:
        qs = qs.filter(dataset_id=dataset_id)

    results = []
    for proposal in qs.order_by("-submitted_at", "-created_at"):
        sub = proposal.submitted_by
        sub_profile = getattr(sub, "profile", None) if sub else None
        results.append({
            "id": str(proposal.id),
            "dataset_id": str(proposal.dataset_id),
            "dataset_title": proposal.dataset.title,
            "base_release_id": str(proposal.base_release_id) if proposal.base_release_id else None,
            "base_release_version": proposal.base_release.version if proposal.base_release else None,
            "status": proposal.status,
            "source": proposal.source,
            "declared_change_type": proposal.declared_change_type,
            "computed_min_change_type": proposal.computed_min_change_type,
            "final_change_type": proposal.final_change_type,
            "change_summary": proposal.change_summary,
            "release_notes": proposal.release_notes,
            "submitted_by": {
                "id": proposal.submitted_by_id,
                "name": getattr(sub_profile, "full_name", "") or "",
                "email": sub.email if sub else "",
            },
            "submitted_at": proposal.submitted_at,
            "created_at": proposal.created_at,
            "file_count": proposal.files.count(),
            "votes": [{
                "reviewer_id": v.reviewer_id,
                "reviewer_name": getattr(getattr(v.reviewer, "profile", None), "full_name", ""),
                "vote": v.vote,
                "reason": v.reason,
                "voted_at": v.voted_at,
            } for v in proposal.votes.all()],
            "approve_votes": proposal.votes.filter(vote="approve").count(),
            "reject_votes": proposal.votes.filter(vote="reject").count(),
            "has_voted": proposal.votes.filter(reviewer=request.user).exists(),
        })
    return Response(results)



@api_view(["POST"])
@permission_classes([IsReviewerOrAdmin])
def request_dataset_deletion(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    reason = (request.data.get("reason") or "").strip()
    if not reason:
        return Response({"detail": "A reason is required to request deletion."}, status=400)

    deletion_request = DatasetDeletionRequest.objects.create(
        dataset=dataset, dataset_title=dataset.title, requested_by=request.user, reason=reason,
    )
    for reviewer in get_user_model().objects.filter(profile__roles__role__in=["reviewer", "admin"]).distinct():
        if reviewer != request.user:
            notify(
                user=reviewer, notification_type=Notification.NotificationType.ACCESS_REQUEST,
                message=f'{request.user.profile.full_name} requested permanent deletion of "{dataset.title}".',
                dataset=dataset, link_path=f"/admin-panel/deletion-requests/{deletion_request.id}",
            )
    return Response({"status": "pending", "request_id": deletion_request.id}, status=201)


@api_view(["POST"])
@permission_classes([IsReviewerOrAdmin])
def vote_on_deletion_request(request, request_id):
    deletion_request = get_object_or_404(DatasetDeletionRequest, id=request_id)
    if deletion_request.status != DatasetDeletionRequest.Status.PENDING:
        return Response({"detail": "This request has already been resolved."}, status=400)

    vote_value = request.data.get("vote")
    if vote_value not in ("approve", "reject"):
        return Response({"detail": "vote must be 'approve' or 'reject'."}, status=400)

    DeletionRequestVote.objects.update_or_create(
        deletion_request=deletion_request, reviewer=request.user, defaults={"vote": vote_value}
    )
    result = resolve_deletion_request_votes(deletion_request)
    return Response(result)


@api_view(["GET"])
@permission_classes([IsAdminOnly])
def deletion_request_queue(request):
    qs = DatasetDeletionRequest.objects.filter(
        status=DatasetDeletionRequest.Status.APPROVED
    ).select_related("dataset", "requested_by")
    return Response([{
        "id": r.id, "dataset_id": r.dataset_id, "dataset_title": r.dataset.title,
        "requested_by": r.requested_by.profile.full_name, "reason": r.reason,
        "resolved_at": r.resolved_at,
    } for r in qs])


@api_view(["POST"])
@permission_classes([IsAdminOnly])
def execute_deletion(request, request_id):
    deletion_request = get_object_or_404(DatasetDeletionRequest, id=request_id, status=DatasetDeletionRequest.Status.APPROVED)
    title = execute_hard_delete(deletion_request, request.user)
    return Response({"status": "executed", "deleted_dataset_title": title})



@api_view(["GET"])
@permission_classes([IsReviewerOrAdmin])
def list_fallback_thumbnail_options(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, status=Dataset.Status.PENDING)

    if not hasattr(dataset, "metadata") or not dataset.metadata.category:
        return Response({"results": []})

    fallbacks = FallbackThumbnail.objects.filter(
        category=dataset.metadata.category
    ).order_by("usage_count")

    return Response({
        "results": [
            {
                "id": fallback.id,
                "image_url": presigned_download_url(fallback.image_key, expires_seconds=3600),
                "usage_count": fallback.usage_count,
            }
            for fallback in fallbacks
        ]
    })


