import random
from django.db.models import Count, Q

from apps.accounts.models import ActivityLog, UserProfile, UserRole
from apps.admin_panel.models import DatasetReviewerAssignment
from apps.notifications.services import notify
from apps.notifications.models import Notification

MIN_REVIEWERS = 2
MAX_REVIEWERS = 3


def _create_assignment(dataset, reviewer_profile):
    assignment = DatasetReviewerAssignment.objects.create(
        dataset=dataset,
        reviewer=reviewer_profile.user,
    )
    notify(
        user=reviewer_profile.user,
        notification_type=Notification.NotificationType.DATASET_ASSIGNED_FOR_REVIEW,
        message=f'You have been assigned to review "{dataset.title}".',
        dataset=dataset,
        link_path=f"/admin-panel/queue/{dataset.id}",
    )
    return assignment


def _pending_assignment_count_annotation():
    """Count live assignment rows on pending datasets (not the legacy single FK)."""
    from ..models import Dataset

    return Count(
        "user__dataset_reviewer_assignments",
        filter=Q(user__dataset_reviewer_assignments__dataset__status=Dataset.Status.PENDING),
        distinct=True,
    )


def _reviewers_by_load(queryset, limit=None):
    """
    Return eligible reviewer profiles ordered lightest-first.

    Shuffle within the same load so ties stay fair, then keep the full ranked
    list (or the first `limit` entries). Never drop heavier reviewers when the
    lightest tier has fewer than MIN_REVIEWERS people — that used to abort
    assignment entirely once loads diverged.
    """
    candidates = list(queryset.annotate(pending_count=_pending_assignment_count_annotation()))
    if not candidates:
        return []
    random.shuffle(candidates)
    candidates.sort(key=lambda profile: profile.pending_count)
    if limit is None:
        return candidates
    return candidates[:limit]


def _eligible_reviewer_profiles(dataset, *, exclude_user_ids=None):
    from apps.access_control.models import GroupPermissionGrant, UserPermissionGrant
    from django.utils import timezone
    from ..models import Contributor

    exclude_user_ids = set(exclude_user_ids or [])

    coauthor_user_ids = (
        Contributor.objects
        .filter(dataset=dataset, contributor_type=Contributor.ContributorType.CO_AUTHOR)
        .exclude(user_id=None)
        .values_list("user_id", flat=True)
    )
    major_change_user_ids = (
        dataset.versions
        .exclude(changed_by_id=None)
        .values_list("changed_by_id", flat=True)
    )
    minor_change_user_ids = (
        ActivityLog.objects
        .filter(action="minor_revision_applied", target_object=f"Dataset:{dataset.id}")
        .exclude(user_id=None)
        .values_list("user_id", flat=True)
    )

    live = Q(revoked_at__isnull=True) & (Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()))
    approve_user_ids = set(UserPermissionGrant.objects.filter(
        live, permission_id="dataset.approve", resource_type="platform",
    ).values_list("user_id", flat=True))
    approve_user_ids |= set(GroupPermissionGrant.objects.filter(
        live, permission_id="dataset.approve", resource_type="platform",
        group__archived_at__isnull=True,
    ).values_list("group__memberships__user_id", flat=True))

    return (
        UserProfile.objects
        .filter(Q(roles__role=UserRole.RoleChoice.REVIEWER) | Q(user_id__in=approve_user_ids))
        .exclude(user_id=dataset.owner_id)
        .exclude(user_id__in=coauthor_user_ids)
        .exclude(user_id__in=major_change_user_ids)
        .exclude(user_id__in=minor_change_user_ids)
        .exclude(user_id__in=exclude_user_ids)
        .exclude(user__password__startswith="!")
        .distinct()
    )


def assign_reviewers(dataset):
    """
    Assign reviewers to a dataset.

    The workflow needs at least two eligible reviewers before moderation can
    begin, and uses up to three reviewers when available.
    """
    already_assigned = DatasetReviewerAssignment.objects.filter(
        dataset=dataset
    ).values_list("reviewer_id", flat=True)

    base = _eligible_reviewer_profiles(dataset, exclude_user_ids=already_assigned)

    # We need the minimum reviewer count before moderation can begin.
    if base.count() < MIN_REVIEWERS:
        dataset.assigned_reviewer = None
        dataset.save(update_fields=["assigned_reviewer"])
        return []

    category = getattr(getattr(dataset, "metadata", None), "category", None)

    # Prefer reviewers interested in the dataset category, but only when that
    # group alone can satisfy the minimum. Otherwise use the full ranked pool.
    if category is not None:
        preferred = _reviewers_by_load(base.filter(interests=category), MAX_REVIEWERS)
        if len(preferred) >= MIN_REVIEWERS:
            selected = preferred
        else:
            selected = _reviewers_by_load(base, MAX_REVIEWERS)
    else:
        selected = _reviewers_by_load(base, MAX_REVIEWERS)

    if len(selected) < MIN_REVIEWERS:
        dataset.assigned_reviewer = None
        dataset.save(update_fields=["assigned_reviewer"])
        return []

    assignments = []

    for profile in selected:
        assignments.append(_create_assignment(dataset, profile))

    dataset.assigned_reviewer = selected[0].user
    dataset.save(update_fields=["assigned_reviewer"])

    return assignments


def top_up_reviewers(dataset):
    """
    Called after a reviewer is revoked mid-review. Fills only the
    remaining slots needed to reach MAX_REVIEWERS, rather than
    reassigning a fresh set of reviewers. Returns the list of new assignments
    (empty if there aren't enough eligible reviewers left — the dataset
    is simply left short, which already shows up in the moderation
    queue for any admin to see).
    """
    already_assigned = list(
        DatasetReviewerAssignment.objects.filter(dataset=dataset).values_list("reviewer_id", flat=True)
    )
    needed = MAX_REVIEWERS - len(already_assigned)
    if needed <= 0:
        return []

    base = _eligible_reviewer_profiles(dataset, exclude_user_ids=already_assigned)
    category = getattr(getattr(dataset, "metadata", None), "category", None)

    selected = []
    if category is not None:
        selected = _reviewers_by_load(base.filter(interests=category), needed)
    if len(selected) < needed:
        already_picked_ids = {p.user_id for p in selected}
        remaining = _reviewers_by_load(
            base.exclude(user_id__in=already_picked_ids),
            needed - len(selected),
        )
        selected += remaining

    return [_create_assignment(dataset, profile) for profile in selected]
