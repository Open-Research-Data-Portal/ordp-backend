from django.db.models.aggregates import Count, Sum
from django.db.models.functions import TruncDate, ExtractHour, TruncHour
from django.utils import timezone
from datetime import timedelta
from rest_framework.decorators import api_view, permission_classes
from rest_framework.response import Response
from django.contrib.auth import get_user_model
from apps.datasets.models import Dataset, PendingContentUpdate, PendingContentUpdateVote
from apps.sharing.models import DatasetAccessRequest, AccessRequestVote
from .models import (
    ModerationDecision,
    DatasetDeletionRequest,
    DeletionRequestVote,
    DatasetArchiveRequest,
    ArchiveRequestVote,
    DatasetUnarchiveRequest,
    DatasetReviewerAssignment,
)
from apps.datasets.models import DatasetFile
import csv
import logging
from io import BytesIO
from django.db.models import Q,Count
from django.db import transaction
from django.core.mail import send_mail
from django.conf import settings
from apps.accounts.models import (
    UserProfile,
    College,
    CenterOfExcellence,
    PasswordResetToken,
    ActivityLog,
    UserRole,
    BlockedCredential,
)
from apps.accounts.services import (
    AUTO_DEACTIVATION_ACTION,
    INACTIVITY_REASON,
    MANUAL_DEACTIVATION_ACTION,
    REACTIVATION_ACTION,
)
from django.http import HttpResponse
from reportlab.lib import colors # type: ignore
from reportlab.lib.pagesizes import landscape, letter # type: ignore
from reportlab.platypus import SimpleDocTemplate, Table, TableStyle # type: ignore
from django.shortcuts import get_object_or_404
from apps.accounts.permissions import IsAdminOnly, IsReviewerOrAdmin, IsReviewerOnly
from django.utils.http import urlsafe_base64_encode
from django.utils.encoding import force_bytes
from apps.metadata.models import Category, Metadata
from apps.metadata.services import rank_similar_categories
from apps.accounts.views import get_client_ip
from apps.accounts.utils import generate_username
from apps.notifications.services import notify
from apps.notifications.models import Notification
from apps.datasets.services.revisions import resolve_content_update_votes
from apps.datasets.services.draft_expiration import draft_expiration_days, expire_inactive_drafts, expired_drafts_qs
User = get_user_model()
RECEIVED_DOWNLOAD_ACTIONS = ["owner_download", "contributor_download", "dataset_download", "reviewer_download"]
FLAGGED_DOWNLOAD_THRESHOLD_PER_HOUR = 20
FLAGGED_OFF_HOURS_RANGE = (0, 5)      
FLAGGED_OFF_HOURS_MIN_COUNT = 5


@api_view(["GET"])
@permission_classes([IsAdminOnly])
def audit_peak_hours(request):
    """Activity volume bucketed by hour-of-day (0-23) over the trailing window —
    lets the dashboard show *when* the platform is busiest without listing rows."""
    days = int(request.query_params.get("days", 30))
    cutoff = timezone.now() - timedelta(days=days)
    qs = (
        ActivityLog.objects.filter(timestamp__gte=cutoff)
        .annotate(hour=ExtractHour("timestamp"))
        .values("hour").annotate(count=Count("id")).order_by("hour")
    )
    counts_by_hour = {row["hour"]: row["count"] for row in qs}
    return Response([{"hour": h, "count": counts_by_hour.get(h, 0)} for h in range(24)])


@api_view(["GET"])
@permission_classes([IsAdminOnly])
def audit_most_accessed_datasets(request):
    """Top datasets by combined view+download activity in the window — the
    'what people are actually looking at' signal, without the raw log."""
    days = int(request.query_params.get("days", 30))
    limit = int(request.query_params.get("limit", 10))
    cutoff = timezone.now() - timedelta(days=days)
    relevant_actions = RECEIVED_DOWNLOAD_ACTIONS + ["dataset_view"]

    qs = (
        ActivityLog.objects.filter(
            timestamp__gte=cutoff, action__in=relevant_actions, target_object__startswith="Dataset:",
        )
        .values("target_object")
        .annotate(
            views=Count("id", filter=Q(action="dataset_view")),
            downloads=Count("id", filter=Q(action__in=RECEIVED_DOWNLOAD_ACTIONS)),
            total=Count("id"),
        )
        .order_by("-total")[:limit]
    )

    dataset_ids = [row["target_object"].split(":", 1)[1] for row in qs]
    datasets_by_id = {str(d.id): d for d in Dataset.objects.filter(id__in=dataset_ids)}

    return Response([
        {
            "dataset_id": (dataset_id := row["target_object"].split(":", 1)[1]),
            "title": datasets_by_id[dataset_id].title if dataset_id in datasets_by_id else "Deleted dataset",
            "views": row["views"], "downloads": row["downloads"], "total_activity": row["total"],
        }
        for row in qs
    ])


@api_view(["GET"])
@permission_classes([IsAdminOnly])
def audit_flagged_activity(request):
    """Lightweight heuristics for the dashboard's 'flagged / malicious activity'
    tile: bulk-download bursts and off-hours access. This is a signal for
    reviewers to look closer, not an automatic ban — use the audit-log CSV
    export to investigate a flagged user's full history."""
    days = int(request.query_params.get("days", 7))
    cutoff = timezone.now() - timedelta(days=days)

    bursts = (
        ActivityLog.objects.filter(timestamp__gte=cutoff, action__in=RECEIVED_DOWNLOAD_ACTIONS)
        .annotate(hour_bucket=TruncHour("timestamp"))
        .values("user_id", "hour_bucket").annotate(count=Count("id"))
        .filter(count__gte=FLAGGED_DOWNLOAD_THRESHOLD_PER_HOUR)
        .order_by("-count")
    )
    off_hours = (
        ActivityLog.objects.filter(
            timestamp__gte=cutoff,
            timestamp__hour__gte=FLAGGED_OFF_HOURS_RANGE[0],
            timestamp__hour__lte=FLAGGED_OFF_HOURS_RANGE[1],
        )
        .values("user_id").annotate(count=Count("id"))
        .filter(count__gte=FLAGGED_OFF_HOURS_MIN_COUNT)
        .order_by("-count")
    )

    def _label(user_id):
        if user_id is None:
            return "Deleted user"
        user = User.objects.filter(id=user_id).select_related("profile").first()
        return user.profile.full_name if user and hasattr(user, "profile") else "Unknown user"

    return Response({
        "download_bursts": [
            {"user_id": row["user_id"], "user": _label(row["user_id"]),
             "hour": row["hour_bucket"], "download_count": row["count"]}
            for row in bursts
        ],
        "off_hours_access": [
            {"user_id": row["user_id"], "user": _label(row["user_id"]), "access_count": row["count"]}
            for row in off_hours
        ],
    })

@api_view(["GET"])
@permission_classes([IsAdminOnly])
def admin_cards(request):
    storage_used = DatasetFile.objects.aggregate(total=Sum("file_size"))["total"] or 0
    last_24h = timezone.now() - timedelta(hours=24)

    return Response({
        "total_users": User.objects.count(),
        "total_datasets": Dataset.objects.filter(is_active=True).count(),
        "storage_used_bytes": storage_used,
        "recent_activity_count_24h": ActivityLog.objects.filter(timestamp__gte=last_24h).count(),
    })

@api_view(["GET"])
@permission_classes([IsReviewerOrAdmin])
def reviewer_overview(request):
    """Everything currently waiting on this reviewer, in one place. Admins see the
    same shape but scoped to what THEY personally haven't acted on yet — not the
    whole platform, so the number is actually actionable rather than overwhelming."""
    user = request.user

    assigned_pending = (
        Dataset.objects
        .filter(
            Q(reviewer_assignments__reviewer=user) | Q(assigned_reviewer=user),
            status=Dataset.Status.PENDING,
            is_active=True,
        )
        .exclude(moderation_decisions__reviewer=user)
        .distinct()
        .count()
    )

    from apps.datasets.models import (
        PendingContentUpdateVote, RevisionRequest, RevisionRequestVote,
        DatasetProposal, DatasetProposalVote,
    )

    voted_proposal_ids = DatasetProposalVote.objects.filter(reviewer=user).values_list("proposal_id", flat=True)
    proposals_pending = DatasetProposal.objects.filter(
        status=DatasetProposal.Status.PENDING_REVIEW,
    ).exclude(id__in=voted_proposal_ids).exclude(submitted_by=user).count()

    voted_update_ids = PendingContentUpdateVote.objects.filter(reviewer=user).values_list("update_id", flat=True)
    content_updates_pending = PendingContentUpdate.objects.filter(
        status=PendingContentUpdate.Status.PENDING
    ).exclude(id__in=voted_update_ids).count()

    voted_revision_ids = RevisionRequestVote.objects.filter(reviewer=user).values_list("revision_request_id", flat=True)
    revision_requests_pending = RevisionRequest.objects.filter(
        status=RevisionRequest.Status.PENDING
    ).exclude(id__in=voted_revision_ids).count()

    voted_access_ids = AccessRequestVote.objects.filter(reviewer=user).values_list("access_request_id", flat=True)
    access_requests_pending = DatasetAccessRequest.objects.filter(
        status=DatasetAccessRequest.Status.PENDING
    ).exclude(id__in=voted_access_ids).count()

    voted_deletion_ids = DeletionRequestVote.objects.filter(reviewer=user).values_list("deletion_request_id", flat=True)
    deletion_requests_pending = DatasetDeletionRequest.objects.filter(
        status=DatasetDeletionRequest.Status.PENDING
    ).exclude(id__in=voted_deletion_ids).count()

    voted_archive_ids = ArchiveRequestVote.objects.filter(reviewer=user).values_list("archive_request_id", flat=True)
    archive_requests_pending = DatasetArchiveRequest.objects.filter(
        status=DatasetArchiveRequest.Status.PENDING
    ).exclude(id__in=voted_archive_ids).count()


    from apps.access_control.services import has_permission
    unarchive_requests_pending = (
        DatasetUnarchiveRequest.objects.filter(status=DatasetUnarchiveRequest.Status.PENDING).count()
        if has_permission(user, "user.manage") else 0
    )
    return Response({
        "assigned_datasets_pending": assigned_pending,
        "proposals_awaiting_my_vote": proposals_pending,
        "content_updates_pending": content_updates_pending,
        "revision_requests_awaiting_my_vote": revision_requests_pending,
        "access_requests_awaiting_my_vote": access_requests_pending,
        "deletion_requests_awaiting_my_vote": deletion_requests_pending,
        "archive_requests_awaiting_my_vote": archive_requests_pending,      
        "unarchive_requests_awaiting_my_decision": unarchive_requests_pending,
    })


@api_view(["GET"])
@permission_classes([IsReviewerOrAdmin])
def reviewer_metrics(request):
    """This reviewer's own track record — how much they've reviewed, and how
    fast, so they (and an admin looking at the team) can see participation."""
    user = request.user
    decisions = ModerationDecision.objects.filter(reviewer=user)
    thirty_days_ago = timezone.now() - timedelta(days=30)
    assigned_pending = (
        Dataset.objects
        .filter(
            Q(reviewer_assignments__reviewer=user) | Q(assigned_reviewer=user),
            status=Dataset.Status.PENDING,
            is_active=True,
        )
        .exclude(moderation_decisions__reviewer=user)
        .distinct()
        .count()
    )
    approved = decisions.filter(decision=ModerationDecision.Decision.APPROVED).count()
    rejected = decisions.filter(decision=ModerationDecision.Decision.REJECTED).count()
    changes_requested = decisions.filter(decision=ModerationDecision.Decision.CHANGES_REQUESTED).count()
    total_reviewed = decisions.count()
    reviewed_last_30_days = decisions.filter(decided_at__gte=thirty_days_ago).count()
    avg_hours = None
    durations = []
    for decision in decisions.select_related("dataset"):
        submitted_at = getattr(decision.dataset, "updated_at", None)
        if submitted_at and decision.decided_at:
            durations.append((decision.decided_at - submitted_at).total_seconds() / 3600)
    if durations:
        avg_hours = round(sum(durations) / len(durations), 1)

    return Response({
        "total_reviewed": total_reviewed,
        "total_approved": approved,
        "total_rejected": rejected,
        "total_changes_requested": changes_requested,
        "reviewed_last_30_days": reviewed_last_30_days,
        "assigned_pending": assigned_pending,
        "average_review_hours": avg_hours,
        "approval_rate": round((approved / total_reviewed) * 100) if total_reviewed else 0,
        "rejection_rate": round((rejected / total_reviewed) * 100) if total_reviewed else 0,
        "approved": approved,
        "rejected": rejected,
        "changes_requested": changes_requested,
        "reviews_last_30_days": reviewed_last_30_days,
    })


@api_view(["GET"])
@permission_classes([IsReviewerOrAdmin])
def reviewer_guidelines(request):
    """Static reference info reviewers need while making a decision — the actual
    thresholds the system uses, so 'why did this need committee review' has an
    answer without digging through settings.py."""
    from django.conf import settings
    from apps.sharing.services import MIN_REVIEWER_QUORUM as SHARING_QUORUM
    from apps.admin_panel.services import MIN_REVIEWER_QUORUM as DELETION_QUORUM

    return Response({
        "moderation_guidelines": [
            "Confirm the file(s) uploaded match the declared file type — the system already "
            "blocks an obvious mismatch (e.g. an image declared as CSV), but review for subtler cases.",
            "A rejection requires a clear, specific reason — the requester needs to know what to fix.",
            "For restricted-visibility datasets, confirm the justification for the visibility "
            "tier is reasonable given the data's sensitivity.",
        ],
        "content_update_bump_threshold_pct": settings.VERSION_BUMP_THRESHOLD_PCT,
        "sharing_committee_quorum": SHARING_QUORUM,
        "deletion_committee_quorum": DELETION_QUORUM,
    })


@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_create_user(request):
    email = request.data.get("email", "").strip().lower()
    full_name = request.data.get("full_name", "").strip()
    role = request.data.get("role", UserRole.RoleChoice.PUBLIC)

    if not email or not full_name:
        return Response({"detail": "email and full_name are required."}, status=400)

    allowed_domains = ("@aastu.edu.et", "@aastustudent.edu.et")
    if not email.endswith(allowed_domains):
        return Response({"detail": "Only AASTU institutional emails are allowed."}, status=400)

    if role not in UserRole.RoleChoice.values:
        return Response({"detail": "Invalid role."}, status=400)

    existing = User.objects.filter(email=email).select_related("profile").first()
    if existing:
        if existing.profile.roles.filter(role=role).exists():
            return Response({"detail": "This user already has that role."}, status=400)

        is_first_role = not existing.profile.roles.exists()
        UserRole.objects.create(profile=existing.profile, role=role, is_primary=is_first_role)

        ActivityLog.log(
            user=request.user, action="role_granted",
            target_object=str(existing.id), ip_address=get_client_ip(request),
            extra={"role": role, "via": "create_user_existing_email"},
        )

        if role == UserRole.RoleChoice.REVIEWER:
            from apps.datasets.services.retry_assignment import retry_pending_assignments
            retry_pending_assignments()

        return Response({
            "status": "role_granted",
            "detail": "That email already has an account, so the role was added to it.",
            "user_id": existing.id,
            "roles": list(existing.profile.roles.values_list("role", flat=True)),
            "primary_role": existing.profile.roles.filter(is_primary=True).values_list("role", flat=True).first(),
        }, status=200)

    username = generate_username(full_name)
    user = User.objects.create(username=username, email=email, is_active=True)
    user.set_unusable_password()
    user.save()

    profile = user.profile
    profile.full_name = full_name
    profile.save(update_fields=["full_name"])

    # New users already receive the baseline public role from the account
    # creation signal. Reuse it when requested instead of inserting a
    # duplicate row; otherwise add the selected role as the primary role.
    UserRole.objects.get_or_create(
        profile=profile,
        role=role,
        defaults={"is_primary": True},
    )

    ActivityLog.log(
        user=request.user, action="user_created",
        target_object=str(user.id), ip_address=get_client_ip(request),
        extra={"role": role},
    )

    reset_token = PasswordResetToken.objects.create(user=user, expires_at=timezone.now() + timedelta(hours=24))
    reset_link = f"{settings.FRONTEND_URL}/reset-password?token={reset_token.token}"
    send_mail(
    subject="Your ORDP account has been created",
    message=f"An admin created an account for you on ORDP. Set your password here: {reset_link}",
    from_email=settings.DEFAULT_FROM_EMAIL, recipient_list=[email],
)
    return Response({"status": "created", "user_id": user.id}, status=201)


@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_colleges(request):
    if request.method == "GET":
        colleges = College.objects.all().order_by("name")

        return Response([
            {
                "id": college.id,
                "name": college.name,
            }
            for college in colleges
        ])

    name = request.data.get("name", "").strip()

    if not name:
        return Response(
            {"detail": "College name is required."},
            status=400,
        )

    if College.objects.filter(name__iexact=name).exists():
        return Response(
            {"detail": "A college with this name already exists."},
            status=400,
        )

    college = College.objects.create(name=name)

    return Response(
        {
            "id": college.id,
            "name": college.name,
        },
        status=201,
    )

@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_centers_of_excellence(request):
    if request.method == "GET":
        centers = CenterOfExcellence.objects.all().order_by("name")

        return Response([
            {
                "id": center.id,
                "name": center.name,
            }
            for center in centers
        ])

    name = request.data.get("name", "").strip()

    if not name:
        return Response(
            {"detail": "Center of Excellence name is required."},
            status=400,
        )

    if CenterOfExcellence.objects.filter(name__iexact=name).exists():
        return Response(
            {"detail": "A Center of Excellence with this name already exists."},
            status=400,
        )

    center = CenterOfExcellence.objects.create(name=name)

    return Response(
        {
            "id": center.id,
            "name": center.name,
        },
        status=201,
    )

def _daily_counts(queryset, date_field, days=30):
    cutoff = (timezone.now() - timedelta(days=days)).date()
    grouped = (
        queryset.filter(**{f"{date_field}__date__gte": cutoff})
        .annotate(day=TruncDate(date_field))
        .values("day").annotate(count=Count("id")).order_by("day")
    )
    counts_by_day = {row["day"]: row["count"] for row in grouped}

    today = timezone.now().date()
    return [
        {"date": (cutoff + timedelta(days=i)).isoformat(),
         "count": counts_by_day.get(cutoff + timedelta(days=i), 0)}
        for i in range((today - cutoff).days + 1)
    ]


@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_grant_role(request, user_id):
    target_user = get_object_or_404(User, id=user_id)
    role = request.data.get("role")

    if role not in UserRole.RoleChoice.values:
        return Response({"detail": "Invalid role."}, status=400)

    if target_user.profile.roles.filter(role=role).exists():
        return Response({"detail": "This user already has that role."}, status=400)

    is_first_role = not target_user.profile.roles.exists()
    UserRole.objects.create(profile=target_user.profile, role=role, is_primary=is_first_role)

    ActivityLog.log(
        user=request.user, action="role_granted",
        target_object=str(target_user.id), ip_address=get_client_ip(request),
        extra={"role": role, "via": "grant_role"},
    )

    if role == UserRole.RoleChoice.REVIEWER:
        from apps.datasets.services.retry_assignment import retry_pending_assignments
        retry_pending_assignments()

    return Response({
        "status": "granted",
        "roles": list(target_user.profile.roles.values_list("role", flat=True)),
        "primary_role": target_user.profile.roles.filter(is_primary=True).values_list("role", flat=True).first(),
    })
@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_revoke_role(request, user_id):
    target_user = get_object_or_404(User, id=user_id)
    role = request.data.get("role")

    if role == UserRole.RoleChoice.PUBLIC:
        return Response(
            {"detail": "The public role can't be revoked — every user keeps a baseline role."},
            status=400,
        )

    user_role = UserRole.objects.filter(profile=target_user.profile, role=role).first()
    if not user_role:
        return Response({"detail": "This user does not have that role."}, status=400)

    if role == UserRole.RoleChoice.ADMIN:
        if target_user.id == request.user.id:
            return Response({"detail": "You can't revoke your own admin role."}, status=400)
        if UserRole.objects.filter(role=UserRole.RoleChoice.ADMIN).count() <= 1:
            return Response({"detail": "Can't revoke the last remaining admin."}, status=400)

    released_dataset_ids = []
    top_up_counts = {}

    with transaction.atomic():
        was_primary = user_role.is_primary
        user_role.delete()

        if role == UserRole.RoleChoice.REVIEWER:
            from apps.datasets.services.assignment import top_up_reviewers

            assignments = DatasetReviewerAssignment.objects.filter(
                dataset__status=Dataset.Status.PENDING, reviewer=target_user,
            ).select_related("dataset")

            for assignment in assignments:
                has_voted = ModerationDecision.objects.filter(
                    dataset=assignment.dataset, reviewer=target_user,
                ).exists()
                if not has_voted:
                    dataset = assignment.dataset
                    released_dataset_ids.append(dataset.id)
                    assignment.delete()
                    new_assignments = top_up_reviewers(dataset)
                    top_up_counts[str(dataset.id)] = len(new_assignments)

        if was_primary:
            next_primary = (
                target_user.profile.roles
                .exclude(role=UserRole.RoleChoice.PUBLIC)
                .order_by("-granted_at")
                .first()
            )
            if next_primary is None:
                next_primary = target_user.profile.roles.first()
            if next_primary:
                next_primary.is_primary = True
                next_primary.save(update_fields=["is_primary"])
    ActivityLog.log(
        user=request.user, action="role_revoked",
        target_object=str(target_user.id), ip_address=get_client_ip(request),
        extra={
            "role": role,
            "released_datasets": [str(d) for d in released_dataset_ids],
            "top_up_counts": top_up_counts,
        },
    )

    return Response({
        "status": "revoked",
        "roles": list(target_user.profile.roles.values_list("role", flat=True)),
        "primary_role": target_user.profile.roles.filter(is_primary=True).values_list("role", flat=True).first(),
        "released_datasets": [str(d) for d in released_dataset_ids],
    })


@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_set_primary_role(request, user_id):
    target_user = get_object_or_404(User, id=user_id)
    role = request.data.get("role")

    user_role = UserRole.objects.filter(profile=target_user.profile, role=role).first()
    if not user_role:
        return Response({"detail": "This user does not have that role."}, status=400)

    UserRole.objects.filter(profile=target_user.profile).update(is_primary=False)
    user_role.is_primary = True
    user_role.save(update_fields=["is_primary"])

    ActivityLog.log(user=request.user, action="primary_role_set", target_object=str(target_user.id),
                    ip_address=get_client_ip(request), extra={"role": role})

    return Response({
        "status": "primary_role_set",
        "primary_role": role,
        "roles": list(target_user.profile.roles.values_list("role", flat=True)),
    })

@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_deactivate_user(request, user_id):
    target_user = get_object_or_404(User, id=user_id)
    if target_user.id == request.user.id:
        return Response({"detail": "You can't deactivate your own account."}, status=400)
    reason = (request.data.get("reason") or "").strip() or "MANUAL_ADMIN_ACTION"
    if target_user.is_active and hasattr(target_user, "profile") and not target_user.profile.email_verified:
        target_user.profile.email_verified = True
        target_user.profile.save(update_fields=["email_verified"])
    target_user.is_active = False
    target_user.save(update_fields=["is_active"])
    ActivityLog.log(
        user=request.user,
        action=MANUAL_DEACTIVATION_ACTION,
        target_object=str(target_user.id),
        ip_address=get_client_ip(request),
        extra={"reason": reason},
    )
    return Response({"status": "deactivated"})


@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_reactivate_user(request, user_id):
    target_user = get_object_or_404(User, id=user_id) # type: ignore
    target_user.is_active = True
    target_user.save(update_fields=["is_active"])
    ActivityLog.log(
        user=request.user,
        action=REACTIVATION_ACTION,
        target_object=str(target_user.id),
        ip_address=get_client_ip(request),
    )
    return Response({"status": "reactivated"})


def _active_admin_count(exclude_user_id=None):
    qs = UserRole.objects.filter(role=UserRole.RoleChoice.ADMIN, profile__user__is_active=True)
    if exclude_user_id:
        qs = qs.exclude(profile__user_id=exclude_user_id)
    return qs.values("profile__user_id").distinct().count()


def _serialize_admin_user(user):
    profile = getattr(user, "profile", None)
    roles = list(profile.roles.values_list("role", flat=True)) if profile else []
    return {
        "id": user.id,
        "email": user.email,
        "username": user.username,
        "full_name": getattr(profile, "full_name", "") if profile else "",
        "roles": roles,
        "is_active": user.is_active,
    }


@api_view(["GET"])
@permission_classes([IsAdminOnly])
def inactive_users(request):
    days = int(request.query_params.get("days", 90))
    cutoff = timezone.now() - timedelta(days=days)
    qs = User.objects.select_related("profile").prefetch_related("profile__roles").filter(
        Q(is_active=False) | Q(last_login__lt=cutoff) | Q(last_login__isnull=True, date_joined__lt=cutoff)
    ).exclude(id=request.user.id).order_by("is_active", "last_login", "date_joined")

    users = list(qs[:200])
    deactivation_logs = ActivityLog.objects.filter(
        target_object__in=[str(user.id) for user in users],
        action__in=(AUTO_DEACTIVATION_ACTION, MANUAL_DEACTIVATION_ACTION),
    ).order_by("-timestamp")
    latest_deactivation = {}
    for entry in deactivation_logs:
        latest_deactivation.setdefault(entry.target_object, entry)

    return Response({
        "days": days,
        "count": qs.count(),
        "users": [
            {
                **_serialize_admin_user(user),
                "last_login": user.last_login,
                "date_joined": user.date_joined,
                "eligible_for_delete": not user.is_active,
                "deactivation_type": (
                    "automatic"
                    if latest_deactivation.get(str(user.id))
                    and latest_deactivation[str(user.id)].action == AUTO_DEACTIVATION_ACTION
                    else "manual"
                    if latest_deactivation.get(str(user.id))
                    and latest_deactivation[str(user.id)].action == MANUAL_DEACTIVATION_ACTION
                    else "unknown"
                ),
                "deactivation_reason": (
                    latest_deactivation[str(user.id)].extra.get("reason")
                    if latest_deactivation.get(str(user.id))
                    else "No deactivation audit record available"
                ),
                "deactivated_at": (
                    latest_deactivation[str(user.id)].timestamp
                    if latest_deactivation.get(str(user.id))
                    else None
                ),
            }
            for user in users
        ],
    })


@api_view(["DELETE"])
@permission_classes([IsAdminOnly])
def admin_delete_inactive_user(request, user_id):
    target_user = get_object_or_404(User, id=user_id)
    if target_user.id == request.user.id:
        return Response({"detail": "You can't delete your own account."}, status=400)
    if target_user.is_active:
        return Response({"detail": "Deactivate the user before permanent deletion."}, status=400)
    if target_user.profile.roles.filter(role=UserRole.RoleChoice.ADMIN).exists() and _active_admin_count(exclude_user_id=target_user.id) == 0:
        return Response({"detail": "You can't delete the last admin account."}, status=400)

    BlockedCredential.block_user(target_user, admin=request.user, reason="Inactive user deleted by admin.")
    email = target_user.email
    target_user.delete()
    ActivityLog.objects.create(
        user=request.user, action="inactive_user_deleted", target_object=f"User:{user_id}",
        ip_address=get_client_ip(request), extra={"email": email},
    )
    return Response({"status": "deleted", "email": email})


@api_view(["GET", "POST"])
@permission_classes([IsAdminOnly])
def draft_expiration(request):
    days = int(request.query_params.get("days") or request.data.get("days") or draft_expiration_days())
    if request.method == "GET":
        drafts = expired_drafts_qs(days)
        return Response({
            "days": days,
            "expired_count": drafts.count(),
            "drafts": [
                {
                    "id": str(draft.id),
                    "title": draft.title,
                    "owner": getattr(draft.owner.profile, "full_name", "") if hasattr(draft.owner, "profile") else draft.owner.email,
                    "updated_at": draft.updated_at,
                    "created_at": draft.created_at,
                }
                for draft in drafts.select_related("owner", "owner__profile")[:100]
            ],
        })

    dry_run = bool(request.data.get("dry_run", False))
    result = expire_inactive_drafts(days=days, actor=request.user, dry_run=dry_run)
    return Response({"status": "preview" if dry_run else "completed", "days": days, **result})


@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_succession(request):
    previous_admin_id = request.data.get("previous_admin_id")
    new_admin_id = request.data.get("new_admin_id")
    email = (request.data.get("email") or "").strip().lower()
    full_name = (request.data.get("full_name") or "").strip()
    deactivate_raw = request.data.get("deactivate_previous", True)
    deactivate_previous = str(deactivate_raw).lower() not in ("false", "0", "no")

    previous_admin = get_object_or_404(User, id=previous_admin_id)
    if previous_admin.id == request.user.id and not new_admin_id and not email:
        return Response({"detail": "Choose a successor before revoking your own admin role."}, status=400)

    if not previous_admin.profile.roles.filter(role=UserRole.RoleChoice.ADMIN).exists():
        return Response({"detail": "Previous user is not an admin."}, status=400)

    with transaction.atomic():
        if new_admin_id:
            new_admin = get_object_or_404(User, id=new_admin_id)
        else:
            if not email or not full_name:
                return Response({"detail": "Provide new_admin_id or email and full_name."}, status=400)
            if BlockedCredential.is_email_blocked(email):
                return Response({"detail": "This email is blocked and cannot be used for succession."}, status=400)
            new_admin = User.objects.filter(email__iexact=email).first()
            if not new_admin:
                new_admin = User.objects.create(username=generate_username(full_name), email=email, is_active=True)
                new_admin.set_unusable_password()
                new_admin.save()
                new_admin.profile.full_name = full_name
                new_admin.profile.save(update_fields=["full_name"])

        if new_admin.id == previous_admin.id:
            return Response({"detail": "A different successor admin is required."}, status=400)

        new_admin.is_active = True
        new_admin.save(update_fields=["is_active"])
        UserRole.objects.get_or_create(profile=new_admin.profile, role=UserRole.RoleChoice.ADMIN)

        UserRole.objects.filter(profile=previous_admin.profile, role=UserRole.RoleChoice.ADMIN).delete()
        BlockedCredential.block_user(previous_admin, admin=request.user, reason="Admin succession completed.")
        if deactivate_previous:
            previous_admin.is_active = False
            previous_admin.save(update_fields=["is_active"])

        ActivityLog.objects.create(
            user=request.user, action="admin_succession", target_object=f"User:{previous_admin.id}",
            ip_address=get_client_ip(request), extra={"new_admin_id": new_admin.id},
        )

    return Response({
        "status": "completed",
        "previous_admin": _serialize_admin_user(previous_admin),
        "new_admin": _serialize_admin_user(new_admin),
    })


@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_broadcast_notification(request):
    from apps.notifications.services import broadcast_system_notification
    message = request.data.get("message")
    link_path = request.data.get("link_path")
    
    if not message:
        return Response({"detail": "Message is required."}, status=400)
    
    broadcast_system_notification(message, link_path)
    return Response({"status": "broadcasted"})

@api_view(["GET"])
@permission_classes([IsAdminOnly])
def admin_graphs(request):
    """Daily uploads, downloads, and views for the past 30 days."""
    uploads = _daily_counts(DatasetFile.objects.all(), "uploaded_at")
    downloads = _daily_counts(ActivityLog.objects.filter(action__in=RECEIVED_DOWNLOAD_ACTIONS), "timestamp")
    views = _daily_counts(ActivityLog.objects.filter(action="dataset_view"), "timestamp")

    return Response({"uploads": uploads, "downloads": downloads, "views": views})


def _filtered_audit_qs(request):
    qs = ActivityLog.objects.select_related("user", "user__profile").all()
    user_id = request.query_params.get("user_id")
    action = request.query_params.get("action")
    date_from = request.query_params.get("date_from")
    date_to = request.query_params.get("date_to")

    if user_id:
        qs = qs.filter(user_id=user_id)
    if action:
        qs = qs.filter(action=action)
    if date_from:
        qs = qs.filter(timestamp__date__gte=date_from)
    if date_to:
        qs = qs.filter(timestamp__date__lte=date_to)
    return qs


@api_view(["GET"])
@permission_classes([IsAdminOnly])
def audit_log(request):
    """Filterable, capped at 500 most recent matching rows — this is a browse view,
    not a bulk-data endpoint. Use the export endpoints for the full matching set."""
    qs = _filtered_audit_qs(request).order_by("-timestamp")[:500]
    return Response([{
        "id": log.id,
        "user": log.user.profile.full_name if log.user else "Deleted user",
        "action": log.action,
        "target_object": log.target_object,
        "ip_address": log.ip_address,
        "timestamp": log.timestamp,
    } for log in qs])

@api_view(["GET"])
@permission_classes([IsAdminOnly])
def audit_log_distribution(request):
    qs = _filtered_audit_qs(request)
    distribution = qs.values("action").annotate(count=Count("id")).order_by("-count")
    return Response(list(distribution))

@api_view(["GET"])
@permission_classes([IsAdminOnly])
def audit_log_summary(request):
    from apps.datasets.models import PendingContentUpdate
    from apps.sharing.models import DatasetAccessRequest
    from .models import DatasetDeletionRequest

    thirty_days_ago = timezone.now() - timedelta(days=30)
    return Response({
        "total_logs": ActivityLog.objects.count(),
        "total_active_users": User.objects.filter(is_active=True).count(),
        "active_users_last_30_days": User.objects.filter(
            activity_logs__timestamp__gte=thirty_days_ago
        ).distinct().count(),
        "pending_reviews": {
            "dataset_moderation": Dataset.objects.filter(status=Dataset.Status.PENDING, is_active=True).count(),
            "content_updates": PendingContentUpdate.objects.filter(status="pending").count(),
            "access_requests": DatasetAccessRequest.objects.filter(status=DatasetAccessRequest.Status.PENDING).count(),
            "deletion_requests": DatasetDeletionRequest.objects.filter(status=DatasetDeletionRequest.Status.PENDING).count(),
        },
    })


@api_view(["GET"])
@permission_classes([IsAdminOnly])
def audit_log_export(request):
    export_format = request.query_params.get("export_format", "csv").lower()
    qs = _filtered_audit_qs(request).order_by("-timestamp")

    rows = [["User", "Action", "Target", "IP Address", "Timestamp"]] + [
        [
            log.user.profile.full_name if log.user else "Deleted user",
            log.action, log.target_object, log.ip_address, log.timestamp.strftime("%Y-%m-%d %H:%M:%S"),
        ] for log in qs
    ]

    if export_format == "pdf":
        buffer = BytesIO()
        doc = SimpleDocTemplate(buffer, pagesize=landscape(letter))
        table = Table(rows, repeatRows=1)
        table.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#2c3e50")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
            ("FONTSIZE", (0, 0), (-1, -1), 7),
            ("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f2f2f2")]),
        ]))
        doc.build([table])
        buffer.seek(0)
        response = HttpResponse(buffer.read(), content_type="application/pdf")
        response["Content-Disposition"] = 'attachment; filename="audit_log.pdf"'
        return response

    response = HttpResponse(content_type="text/csv")
    response["Content-Disposition"] = 'attachment; filename="audit_log.csv"'
    writer = csv.writer(response)
    writer.writerows(rows)
    return response

@api_view(["GET"])
@permission_classes([IsAdminOnly])
def list_users(request):
    qs = User.objects.select_related("profile").prefetch_related("profile__roles").all()
    role_filter = request.query_params.get("role")
    search = request.query_params.get("search")
    if role_filter:
        qs = qs.filter(profile__roles__role=role_filter).distinct()
    if search:
        qs = qs.filter(Q(email__icontains=search) | Q(profile__full_name__icontains=search))

    return Response([{
        "id": u.id, "email": u.email, "full_name": getattr(u.profile, "full_name", ""),
        "roles": list(u.profile.roles.values_list("role", flat=True)) if hasattr(u, "profile") else [],
        "is_active": u.is_active, "date_joined": u.date_joined,
    } for u in qs])


# @api_view(["GET"])
# @permission_classes([IsAdminOnly])
# def pending_categories(request):
#     from apps.metadata.models import Category
#     qs = Category.objects.filter(status=Category.Status.PENDING).select_related("suggested_by__profile")
#     return Response([{
#         "id": c.id, "name": c.name,
#         "suggested_by": c.suggested_by.profile.full_name if c.suggested_by else None,
#     } for c in qs])

@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_create_category(request):
    name = (request.data.get("name") or "").strip()
    description = (request.data.get("description") or "").strip()

    if not name:
        return Response(
            {"detail": "name is required."},
            status=400,
        )

    if Category.objects.filter(name__iexact=name).exists():
        return Response(
            {"detail": "A category with this name already exists."},
            status=400,
        )

    category = Category.objects.create(
        name=name,
        description=description,
        status=Category.Status.APPROVED,
        origin=Category.Origin.STANDARD,
        suggested_by=None,
    )

    ActivityLog.log(
        user=request.user,
        action="category_created",
        target_object=str(category.id),
        ip_address=get_client_ip(request),
        extra={
            "category_name": category.name,
            "source": "admin",
        },
    )

    return Response(
        {
            "id": category.id,
            "name": category.name,
            "description": category.description,
            "status": category.status,
        },
        status=201,
    )

@api_view(["GET"])
@permission_classes([IsAdminOnly])
def pending_categories(request):
    pending = list(
        Category.objects.filter(status=Category.Status.PENDING)
        .select_related("suggested_by__profile")
        .annotate(
            dataset_count=Count("metadata", distinct=True),
            interest_count=Count("users_with_interests", distinct=True),
        )
        .order_by("name")
    )
    approved = list(
        Category.objects.filter(status=Category.Status.APPROVED).only("id", "name")
    )

    return Response([{
        "id": str(category.id),
        "name": category.name,
        "description": category.description,
        "suggested_by": (
            category.suggested_by.profile.full_name
            if category.suggested_by else None
        ),
        "dataset_count": category.dataset_count,
        "interest_count": category.interest_count,
        "similar_existing": rank_similar_categories(category.name, approved),
    } for category in pending])


@api_view(["GET"])
@permission_classes([IsAdminOnly])
def approved_categories(request):
    categories = Category.objects.filter(status=Category.Status.APPROVED)
    search = (request.query_params.get("search") or "").strip()
    if search:
        categories = categories.filter(name__icontains=search)

    return Response([
        {"id": str(category.id), "name": category.name}
        for category in categories.order_by("name")[:50]
    ])


def _notify_category_suggester(category, message):
    if category.suggested_by:
        notify(
            user=category.suggested_by,
            notification_type=Notification.NotificationType.CATEGORY_DECISION,
            message=message,
        )


@api_view(["POST"])
@permission_classes([IsAdminOnly])
@transaction.atomic
def decide_pending_category(request, category_id):
    category = get_object_or_404(
        Category, id=category_id, status=Category.Status.PENDING
    )
    decision = request.data.get("decision")
    reason = (request.data.get("reason") or "").strip()

    if decision == "approve":
        new_name = (request.data.get("name") or "").strip()
        if new_name and new_name != category.name:
            if Category.objects.filter(name__iexact=new_name).exclude(id=category.id).exists():
                return Response({"detail": "A category with that name already exists."}, status=400)
            category.name = new_name
        if "description" in request.data:
            category.description = (request.data.get("description") or "").strip()
        category.status = Category.Status.APPROVED
        category.save()
        _notify_category_suggester(
            category, f'Your suggested category "{category.name}" was approved.'
        )
        return Response({
            "status": "approved",
            "id": str(category.id),
            "name": category.name,
        })

    if decision == "reject":
        dataset_metadata = Metadata.objects.filter(category=category)
        replacement_id = request.data.get("replacement_category_id")
        replacement = None
        if dataset_metadata.exists():
            if not replacement_id:
                return Response(
                    {"detail": "replacement_category_id is required because datasets use this category."},
                    status=400,
                )
            replacement = Category.objects.filter(
                id=replacement_id,
                status=Category.Status.APPROVED,
            ).first()
            if replacement is None:
                return Response(
                    {"detail": "replacement_category_id must identify an approved category."},
                    status=400,
                )
            dataset_metadata.update(category=replacement)

        category.users_with_interests.clear()
        category.status = Category.Status.REJECTED
        category.save(update_fields=["status"])
        message = f'Your suggested category "{category.name}" was not approved.'
        if replacement:
            message += f' Datasets using it were reassigned to "{replacement.name}".'
        if reason:
            message += f" Reason: {reason}"
        _notify_category_suggester(category, message)
        response = {"status": "rejected"}
        if replacement:
            response["replacement_category"] = {
                "id": str(replacement.id),
                "name": replacement.name,
            }
        return Response(response)

    if decision == "merge":
        target = get_object_or_404(
            Category,
            id=request.data.get("merge_into"),
            status=Category.Status.APPROVED,
        )
        Metadata.objects.filter(category=category).update(category=target)
        for profile in category.users_with_interests.all():
            profile.interests.add(target)
        _notify_category_suggester(
            category,
            f'Your suggested category "{category.name}" was merged into the existing "{target.name}".',
        )
        category.delete()
        return Response({"status": "merged", "merged_into": str(target.id)})

    return Response(
        {"detail": "decision must be 'approve', 'reject' or 'merge'."},
        status=400,
    )

@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_revoke_share_permission(request, permission_id):
    from apps.sharing.models import SharePermission
    from apps.sharing.services import revoke_share_permission
    permission = get_object_or_404(SharePermission, id=permission_id)
    revoke_share_permission(permission, request.user)
    return Response({"status": "revoked"})

@api_view(["GET"])
@permission_classes([IsAdminOnly])
def pending_languages(request):
    from apps.metadata.models import Language
    qs = Language.objects.filter(status=Language.Status.PENDING).select_related("suggested_by__profile")
    return Response([{
        "id": l.id, "name": l.name,
        "suggested_by": l.suggested_by.profile.full_name if l.suggested_by else None,
    } for l in qs])


@api_view(["POST"])
@permission_classes([IsAdminOnly])
def decide_pending_language(request, language_id):
    from apps.metadata.models import Language
    language = get_object_or_404(Language, id=language_id, status=Language.Status.PENDING)
    decision = request.data.get("decision")
    if decision == "approve":
        language.status = Language.Status.APPROVED
    elif decision == "reject":
        language.status = Language.Status.REJECTED
    else:
        return Response({"detail": "decision must be 'approve' or 'reject'."}, status=400)
    language.save(update_fields=["status"])
    return Response({"status": language.status})




@api_view(["GET"])
@permission_classes([IsReviewerOnly])
def revision_request_queue(request):
    """Committee queue — only shows requests the owner already approved
    (restricted datasets). Requests still waiting on the owner don't
    belong here."""
    from apps.datasets.models import RevisionRequest
    qs = RevisionRequest.objects.filter(
        status=RevisionRequest.Status.AWAITING_COMMITTEE
    ).select_related("dataset", "requester__profile")
    return Response([{
        "id": r.id, "dataset_id": r.dataset_id, "dataset_title": r.dataset.title,
        "requester": r.requester.profile.full_name, "reason": r.reason,
        "additional_justification": r.additional_justification, "created_at": r.created_at,
    } for r in qs])


@api_view(["POST"])
@permission_classes([IsReviewerOnly])
def vote_on_revision_request(request, request_id):
    from apps.datasets.models import RevisionRequest, RevisionRequestVote
    from apps.datasets.services.revisions import resolve_revision_request_votes
    revision_request = get_object_or_404(RevisionRequest, id=request_id)
    if revision_request.status != RevisionRequest.Status.AWAITING_COMMITTEE:
        return Response({"detail": "This request isn't awaiting committee review."}, status=400)
    vote_value = request.data.get("vote")
    if vote_value not in ("approve", "reject"):
        return Response({"detail": "vote must be 'approve' or 'reject'."}, status=400)
    RevisionRequestVote.objects.update_or_create(
        revision_request=revision_request, reviewer=request.user, defaults={"vote": vote_value}
    )
    return Response(resolve_revision_request_votes(revision_request))



@api_view(["POST"])
@permission_classes([IsReviewerOnly])
def vote_on_content_update(request, update_id):
    update = get_object_or_404(PendingContentUpdate, id=update_id)
    if update.status != PendingContentUpdate.Status.PENDING:
        return Response({"detail": "This update has already been resolved."}, status=400)
    if update.dataset.published_release_id:
        return Response(
            {"detail": "V2 datasets must be changed through the immutable proposal workflow."},
            status=409,
        )
    vote_value = request.data.get("vote")
    if vote_value not in ("approve", "reject"):
        return Response({"detail": "vote must be 'approve' or 'reject'."}, status=400)
    PendingContentUpdateVote.objects.update_or_create(
        update=update, reviewer=request.user, defaults={"vote": vote_value}
    )
    return Response(resolve_content_update_votes(update))



@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_create_language(request):
    from apps.metadata.models import Language

    name = request.data.get("name", "").strip()

    if not name:
        return Response(
            {"detail": "Language name is required."},
            status=400
        )

    if Language.objects.filter(name__iexact=name).exists():
        return Response(
            {"detail": "A language with this name already exists."},
            status=400
        )

    language = Language.objects.create(
        name=name,
        status=Language.Status.APPROVED,
    )

    return Response(
        {
            "id": language.id,
            "name": language.name,
            "status": language.status,
        },
        status=201,
    )




@api_view(["DELETE"])
@permission_classes([IsAdminOnly])
def admin_delete_college(request, college_id):
    college = get_object_or_404(College, id=college_id)
    affected_users = UserProfile.objects.filter(college=college).count()
    name = college.name
    college.delete()

    ActivityLog.log(
        user=request.user,
        action="college_deleted",
        target_object=str(college_id),
        ip_address=get_client_ip(request),
        extra={"college_name": name, "affected_users": affected_users},
    )

    return Response(
        {"detail": f"College '{name}' deleted.", "affected_users": affected_users},
        status=200,
    )


@api_view(["DELETE"])
@permission_classes([IsAdminOnly])
def admin_delete_center_of_excellence(request, center_id):
    center = get_object_or_404(CenterOfExcellence, id=center_id)
    affected_users = UserProfile.objects.filter(center_of_excellence=center).count()
    name = center.name
    center.delete()

    ActivityLog.log(
        user=request.user,
        action="center_of_excellence_deleted",
        target_object=str(center_id),
        ip_address=get_client_ip(request),
        extra={"center_name": name, "affected_users": affected_users},
    )

    return Response(
        {"detail": f"Center of Excellence '{name}' deleted.", "affected_users": affected_users},
        status=200,
    )


@api_view(["DELETE"])
@permission_classes([IsAdminOnly])
def admin_delete_category(request, category_id):
    from django.db import transaction
    from apps.metadata.models import Category

    category = get_object_or_404(Category, id=category_id)
    name = category.name

    in_use_count = category.metadata_set.count()
    reassign_to_id = request.data.get("reassign_to")

    if in_use_count and not reassign_to_id:
        return Response(
            {
                "detail": (
                    f"'{name}' is still assigned to {in_use_count} dataset(s). "
                    "Pass 'reassign_to' with a category id to move those datasets "
                    "there before deleting, or leave them as-is and cancel."
                ),
                "in_use_count": in_use_count,
            },
            status=400,
        )

    if reassign_to_id:
        reassign_to = get_object_or_404(Category, id=reassign_to_id)
        if reassign_to.id == category.id:
            return Response(
                {"detail": "reassign_to must be a different category."},
                status=400,
            )

        with transaction.atomic():
            moved = category.metadata_set.update(category=reassign_to)
            category.delete()

        ActivityLog.log(
            user=request.user,
            action="category_deleted",
            target_object=str(category_id),
            ip_address=get_client_ip(request),
            extra={
                "category_name": name,
                "reassigned_datasets": moved,
                "reassigned_to": reassign_to.name,
            },
        )

        return Response(
            {
                "detail": f"Category '{name}' deleted. {moved} dataset(s) reassigned to '{reassign_to.name}'.",
            },
            status=200,
        )

    category.delete()

    ActivityLog.log(
        user=request.user,
        action="category_deleted",
        target_object=str(category_id),
        ip_address=get_client_ip(request),
        extra={"category_name": name},
    )

    return Response({"detail": f"Category '{name}' deleted."}, status=200)


@api_view(["DELETE"])
@permission_classes([IsAdminOnly])
def admin_delete_language(request, language_id):
    from apps.metadata.models import Language

    language = get_object_or_404(Language, id=language_id)
    name = language.name
    language.delete()

    ActivityLog.log(
        user=request.user,
        action="language_deleted",
        target_object=str(language_id),
        ip_address=get_client_ip(request),
        extra={"language_name": name},
    )

    return Response({"detail": f"Language '{name}' deleted."}, status=200)




@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_ban_user(request, user_id):
    from apps.accounts.models import BlockedCredential
    from rest_framework_simplejwt.token_blacklist.models import OutstandingToken, BlacklistedToken

    target_user = get_object_or_404(User, id=user_id)
    if target_user.id == request.user.id:
        return Response({"detail": "You can't ban your own account."}, status=400)

    reason = (request.data.get("reason") or "").strip()

    target_user.is_active = False
    target_user.save(update_fields=["is_active"])

    expires_at = BlockedCredential.block_user(target_user, admin=request.user, reason=reason)

    for token_obj in OutstandingToken.objects.filter(user=target_user):
        BlacklistedToken.objects.get_or_create(token=token_obj)

    ActivityLog.log(
        user=request.user,
        action="user_banned",
        target_object=str(target_user.id),
        ip_address=get_client_ip(request),
        extra={"banned_email": target_user.email, "reason": reason},
    )

    return Response(
        {
            "status": "banned",
            "blocked_until": expires_at.isoformat(),
        },
        status=200,
    )

@api_view(["GET"])
@permission_classes([IsReviewerOrAdmin])
def archive_request_queue(request):
    qs = DatasetArchiveRequest.objects.filter(status="pending").select_related("dataset", "requested_by__profile")
    return Response([{
        "id": r.id, "dataset_id": r.dataset_id, "dataset_title": r.dataset.title,
        "requested_by": r.requested_by.profile.full_name, "reason": r.reason, "created_at": r.created_at,
    } for r in qs])


@api_view(["POST"])
@permission_classes([IsReviewerOrAdmin])
def vote_on_archive_request(request, request_id):
    from apps.datasets.services.archiving import resolve_archive_request_votes
    archive_request = get_object_or_404(DatasetArchiveRequest, id=request_id)
    if archive_request.status != DatasetArchiveRequest.Status.PENDING:
        return Response({"detail": "This request has already been resolved."}, status=400)
    vote_value = request.data.get("vote")
    if vote_value not in ("approve", "reject"):
        return Response({"detail": "vote must be 'approve' or 'reject'."}, status=400)
    ArchiveRequestVote.objects.update_or_create(
        archive_request=archive_request, reviewer=request.user, defaults={"vote": vote_value}
    )
    return Response(resolve_archive_request_votes(archive_request))


@api_view(["GET"])
@permission_classes([IsAdminOnly])
def unarchive_request_queue(request):
    qs = DatasetUnarchiveRequest.objects.filter(status="pending").select_related("dataset", "requested_by__profile")
    return Response([{
        "id": r.id, "dataset_id": r.dataset_id, "dataset_title": r.dataset.title,
        "requested_by": r.requested_by.profile.full_name, "intended_use": r.intended_use,
        "reason": r.reason, "created_at": r.created_at,
    } for r in qs])


@api_view(["POST"])
@permission_classes([IsAdminOnly])
def decide_unarchive_request(request, request_id):
    from apps.datasets.services.archiving import decide_unarchive_request as decide

    unarchive_request = get_object_or_404(DatasetUnarchiveRequest, id=request_id)
    if unarchive_request.status != DatasetUnarchiveRequest.Status.PENDING:
        return Response({"detail": "This request has already been resolved."}, status=400)

    decision = request.data.get("decision")
    if decision not in ("approve", "reject"):
        return Response({"detail": "decision must be 'approve' or 'reject'."}, status=400)

    return Response(decide(unarchive_request, request.user, decision))


@api_view(["POST"])
@permission_classes([IsAdminOnly])
def admin_restore_dataset(request, dataset_id):
    """Admin bypass — no committee, no reason. Logged via ActivityLog since
    there's no request/vote row for this path."""
    dataset = get_object_or_404(Dataset, id=dataset_id, is_archived=True)
    dataset.is_archived = False
    dataset.archived_at = None
    dataset.save(update_fields=["is_archived", "archived_at"])

    ActivityLog.log(
        user=request.user, action="dataset_admin_restored",
        target_object=f"Dataset:{dataset.id}", ip_address=get_client_ip(request),
    )
    notify(
        user=dataset.owner, notification_type=Notification.NotificationType.DATASET_RESTORED,
        message=f'"{dataset.title}" has been restored by an administrator.', dataset=dataset,
    )
    return Response({"status": "restored"})


@api_view(["GET"])
@permission_classes([IsAdminOnly])
def admin_archived_datasets(request):
    qs = Dataset.objects.filter(is_archived=True, is_active=True).select_related("owner__profile").order_by("-archived_at")
    return Response([{
        "id": d.id, "title": d.title, "owner": d.owner.profile.full_name, "archived_at": d.archived_at,
    } for d in qs])


@api_view(["GET"])
@permission_classes([IsAdminOnly])
def dataset_archive_history(request, dataset_id):
    """Full history: voted archive/unarchive requests plus admin bypass
    restores, merged into one timeline."""
    dataset = get_object_or_404(Dataset, id=dataset_id)

    events = []
    for r in DatasetArchiveRequest.objects.filter(dataset=dataset):
        events.append({
            "type": "archive_request", "status": r.status, "reason": r.reason,
            "requested_by": r.requested_by.profile.full_name,
            "created_at": r.created_at, "resolved_at": r.resolved_at,
        })
    for r in DatasetUnarchiveRequest.objects.filter(dataset=dataset):
        events.append({
            "type": "unarchive_request", "status": r.status, "reason": r.reason,
            "requested_by": r.requested_by.profile.full_name,
            "created_at": r.created_at, "resolved_at": r.resolved_at,
        })
    for a in ActivityLog.objects.filter(target_object=f"Dataset:{dataset.id}", action="dataset_admin_restored"):
        events.append({
            "type": "admin_restore", "status": "executed", "reason": None,
            "requested_by": a.user.profile.full_name if a.user else "Unknown admin",
            "created_at": a.timestamp, "resolved_at": a.timestamp,
        })

    events.sort(key=lambda e: e["created_at"], reverse=True)
    return Response(events)



@api_view(["GET", "POST"])
@permission_classes([IsAdminOnly])
def admin_licensing_settings(request):
    from apps.admin_panel.models import SystemSetting
    from apps.datasets.licensing import (
        get_all_licenses_map,
        get_supported_licenses,
        get_system_default_license,
    )

    if request.method == "POST":
        default_license = request.data.get("default_license")
        all_licenses = get_all_licenses_map()
        if not default_license or default_license not in all_licenses:
            return Response(
                {"detail": f"Invalid default license. Must be one of: {', '.join(all_licenses.keys())}"},
                status=400,
            )

        setting, _ = SystemSetting.objects.get_or_create(
            key="default_dataset_license",
            defaults={"description": "System-wide default dataset licensing option"},
        )
        setting.value = default_license
        setting.updated_by = request.user
        setting.save()

        ActivityLog.log(
            user=request.user,
            action="admin_updated_default_license",
            target_object=f"License:{default_license}",
            ip_address=get_client_ip(request),
            extra={"default_license": default_license},
        )

        return Response({
            "message": "Default license updated successfully.",
            "default_license": setting.value,
            "supported_licenses": get_supported_licenses(),
            "all_licenses": list(get_all_licenses_map(include_inactive=True).values()),
            "updated_at": setting.updated_at,
        }, status=200)

    # GET
    setting = SystemSetting.objects.filter(key="default_dataset_license").first()
    return Response({
        "default_license": get_system_default_license(),
        "supported_licenses": get_supported_licenses(),
        "all_licenses": list(get_all_licenses_map(include_inactive=True).values()),
        "updated_at": setting.updated_at if setting else None,
    }, status=200)


@api_view(["GET", "POST"])
@permission_classes([IsAdminOnly])
def admin_licensing_custom_licenses(request):
    from django.utils.text import slugify
    from apps.datasets.licensing import (
        get_all_licenses_map,
        get_supported_licenses,
        get_system_default_license,
    )
    from apps.datasets.models import CustomLicense

    if request.method == "GET":
        return Response({
            "supported_licenses": get_supported_licenses(),
            "all_licenses": list(get_all_licenses_map(include_inactive=True).values()),
            "default_license": get_system_default_license(),
        }, status=200)

    name = (request.data.get("name") or "").strip()
    if not name:
        return Response({"detail": "License 'name' is required."}, status=400)

    raw_key = (request.data.get("key") or "").strip()
    if not raw_key:
        raw_key = slugify(name).upper()[:64]
    else:
        raw_key = raw_key.upper()

    if not raw_key or len(raw_key) > 64:
        return Response({"detail": "License 'key' must be 1 to 64 characters."}, status=400)

    all_licenses = get_all_licenses_map(include_inactive=True)
    if raw_key in all_licenses or CustomLicense.objects.filter(key__iexact=raw_key).exists():
        return Response({"detail": f"A license with key '{raw_key}' already exists."}, status=400)

    short_name = (request.data.get("short_name") or "").strip() or name[:64]
    full_name = (request.data.get("full_name") or "").strip() or name
    description = (request.data.get("description") or "").strip()
    url = (request.data.get("url") or "").strip()
    is_restricted = bool(request.data.get("is_restricted", False))
    badge_color = (request.data.get("badge_color") or "slate").strip() or "slate"

    custom = CustomLicense.objects.create(
        key=raw_key,
        short_name=short_name[:64],
        name=name[:128],
        full_name=full_name[:255],
        description=description,
        url=url,
        is_restricted=is_restricted,
        badge_color=badge_color[:32],
        created_by=request.user,
    )

    ActivityLog.log(
        user=request.user,
        action="admin_created_license",
        target_object=f"License:{custom.key}",
        ip_address=get_client_ip(request),
        extra={"key": custom.key, "name": custom.name},
    )

    return Response({
        "message": "License added successfully.",
        "license": custom.to_catalog_dict(),
        "supported_licenses": get_supported_licenses(),
        "all_licenses": list(get_all_licenses_map(include_inactive=True).values()),
        "default_license": get_system_default_license(),
    }, status=201)


@api_view(["PATCH", "PUT", "DELETE"])
@permission_classes([IsAdminOnly])
def admin_licensing_custom_license_detail(request, license_key):
    from apps.admin_panel.models import SystemSetting
    from apps.datasets.licensing import (
        DEFAULT_LICENSE_KEY,
        LICENSE_CATALOG,
        get_all_licenses_map,
        get_supported_licenses,
        get_system_default_license,
    )
    from apps.datasets.models import CustomLicense

    if license_key in LICENSE_CATALOG:
        return Response({"detail": "Built-in licenses cannot be modified or deleted."}, status=400)

    custom = CustomLicense.objects.filter(key__iexact=license_key).first()
    if not custom:
        return Response({"detail": "Custom license not found."}, status=404)

    if request.method in ("PATCH", "PUT"):
        def _as_bool(val):
            if isinstance(val, bool):
                return val
            return str(val).strip().lower() not in {"false", "0", "no", "off", ""}

        if "name" in request.data:
            name = (request.data.get("name") or "").strip()
            if not name:
                return Response({"detail": "License 'name' cannot be empty."}, status=400)
            custom.name = name[:128]
        if "short_name" in request.data:
            short_name = (request.data.get("short_name") or "").strip()
            custom.short_name = (short_name or custom.name)[:64]
        if "full_name" in request.data:
            full_name = (request.data.get("full_name") or "").strip()
            custom.full_name = (full_name or custom.name)[:255]
        if "description" in request.data:
            custom.description = (request.data.get("description") or "").strip()
        if "url" in request.data:
            custom.url = (request.data.get("url") or "").strip()
        if "is_restricted" in request.data:
            custom.is_restricted = _as_bool(request.data.get("is_restricted"))
        if "badge_color" in request.data:
            custom.badge_color = ((request.data.get("badge_color") or "slate").strip() or "slate")[:32]
        if "is_active" in request.data:
            custom.is_active = _as_bool(request.data.get("is_active"))

        custom.save()

        if not custom.is_active:
            setting = SystemSetting.objects.filter(key="default_dataset_license").first()
            if setting and setting.value == custom.key:
                setting.value = DEFAULT_LICENSE_KEY
                setting.updated_by = request.user
                setting.save()

        ActivityLog.log(
            user=request.user,
            action="admin_updated_license",
            target_object=f"License:{custom.key}",
            ip_address=get_client_ip(request),
            extra={"key": custom.key, "name": custom.name, "is_active": custom.is_active},
        )

        return Response({
            "message": "Custom license updated successfully.",
            "license": custom.to_catalog_dict(),
            "supported_licenses": get_supported_licenses(),
            "all_licenses": list(get_all_licenses_map(include_inactive=True).values()),
            "default_license": get_system_default_license(),
        }, status=200)

    deleted_key = custom.key
    custom.delete()

    setting = SystemSetting.objects.filter(key="default_dataset_license").first()
    if setting and setting.value == deleted_key:
        setting.value = DEFAULT_LICENSE_KEY
        setting.updated_by = request.user
        setting.save()

    ActivityLog.log(
        user=request.user,
        action="admin_deleted_license",
        target_object=f"License:{deleted_key}",
        ip_address=get_client_ip(request),
        extra={"key": deleted_key},
    )

    return Response({
        "message": "Custom license removed.",
        "supported_licenses": get_supported_licenses(),
        "all_licenses": list(get_all_licenses_map(include_inactive=True).values()),
        "default_license": get_system_default_license(),
    }, status=200)
