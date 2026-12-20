import copy

from django.conf import settings
from django.contrib.auth import get_user_model
from django.db import IntegrityError, transaction
from django.utils import timezone

User = get_user_model()

from apps.accounts.models import UserRole
from apps.notifications.services import notify
from apps.notifications.models import Notification
from apps.datasets.models import (
    ChangeType,
    Contributor,
    Dataset,
    DatasetProposal,
    DatasetProposalFile,
    DatasetProposalVote,
    DatasetProposalActivity,
    DatasetRelease,
)

from .revisions import MIN_REVIEWER_QUORUM
from .change_classification import classify_proposal


class ProposalLifecycleError(Exception):
    pass


class UnauthorizedProposalReviewerError(ProposalLifecycleError):
    pass


class DuplicateProposalVoteError(ProposalLifecycleError):
    pass


class ProposalReviewPendingError(ProposalLifecycleError):
    pass


def _reviewer_count():
    return UserRole.objects.filter(role="reviewer").values("profile_id").distinct().count()


def _is_reviewer(user):
    return UserRole.objects.filter(profile__user_id=user.pk, role="reviewer").exists()


def _can_edit_dataset(dataset, user):
    if dataset.is_owned_by(user):
        return True
    return Contributor.objects.filter(
        dataset=dataset,
        user=user,
        contributor_type__in=[
            Contributor.ContributorType.OWNER,
            Contributor.ContributorType.CO_AUTHOR,
        ],
        permission="edit",
    ).exists()


def _can_edit_proposal(dataset, proposal, user):
    if not user or not getattr(user, "is_authenticated", False):
        return False
    profile = getattr(user, "profile", None)
    if user.is_superuser or user.is_staff or (profile and profile.has_role("admin")):
        return True
    if _can_edit_dataset(dataset, user):
        return True
    if proposal.submitted_by_id and proposal.submitted_by_id == user.pk:
        return True
    if not proposal.submitted_by_id and _can_edit_dataset(dataset, user):
        return True
    if proposal.source == DatasetProposal.Source.REVISION_REQUEST:
        from .revisions import has_revision_permission
        if proposal.submitted_by_id == user.pk and DatasetProposalActivity.objects.filter(
            proposal=proposal, action__in=[DatasetProposalActivity.Action.SUBMITTED, DatasetProposalActivity.Action.RESUBMITTED]
        ).exists():
            # The original revision grant is consumed on first submission; its
            # submitter may finish this already-authorized correction loop.
            return True
        return has_revision_permission(dataset, user)
    return False


def _record_activity(proposal, action, actor=None, *, from_status="", to_status="", reason="", details=None):
    return DatasetProposalActivity.objects.create(
        proposal=proposal, actor=actor, action=action,
        from_status=from_status or "", to_status=to_status or "",
        reason=(reason or "").strip(), details=details or {},
    )


def update_draft_proposal(proposal, actor, *, proposed_metadata=None, proposed_license=None,
                          license_change_reason=None, declared_change_type=None,
                          change_summary=None, release_notes=None):
    """Update owner-editable proposal content only while it is a draft."""
    from .publication import materialize_proposed_metadata, generate_license_snapshot
    with transaction.atomic():
        dataset = Dataset.objects.select_for_update().get(pk=proposal.dataset_id)
        locked = DatasetProposal.objects.select_for_update().get(pk=proposal.pk)
        if locked.status != DatasetProposal.Status.DRAFT:
            raise ProposalLifecycleError("Only draft proposals can be edited.")
        if not _can_edit_proposal(dataset, locked, actor):
            raise UnauthorizedProposalReviewerError("Only the authorized proposal submitter may edit this proposal.")
        tracked_fields = ("proposed_metadata", "proposed_license", "license_change_reason", "declared_change_type", "change_summary", "release_notes")
        before = {field: copy.deepcopy(getattr(locked, field)) for field in tracked_fields}
        if proposed_metadata is not None:
            if not isinstance(proposed_metadata, dict):
                raise ValueError("proposed_metadata must be an object.")
            materialize_proposed_metadata(locked.base_release.metadata_snapshot, proposed_metadata)
            locked.proposed_metadata = proposed_metadata
        if proposed_license is not None:
            if not isinstance(proposed_license, dict):
                raise ValueError("proposed_license must be an object.")
            generate_license_snapshot(proposed_license)
            locked.proposed_license = proposed_license
        if license_change_reason is not None:
            if not isinstance(license_change_reason, str): raise ValueError("license_change_reason must be a string.")
            locked.license_change_reason = license_change_reason.strip()
        if declared_change_type is not None:
            if declared_change_type not in ChangeType.values: raise ValueError("declared_change_type must be patch, minor, or major.")
            locked.declared_change_type = declared_change_type
        if change_summary is not None:
            if not isinstance(change_summary, str): raise ValueError("change_summary must be a string.")
            locked.change_summary = change_summary.strip()
        if release_notes is not None:
            if not isinstance(release_notes, str): raise ValueError("release_notes must be a string.")
            locked.release_notes = release_notes.strip()
        after = {field: copy.deepcopy(getattr(locked, field)) for field in tracked_fields}
        changed_fields = [field for field in tracked_fields if before[field] != after[field]]
        if not changed_fields:
            raise ValueError("No proposal content changes were supplied.")
        locked.last_activity_at = timezone.now()
        locked.save()
        _record_activity(locked, DatasetProposalActivity.Action.CONTENT_UPDATED,
                         actor, from_status=locked.status, to_status=locked.status,
                         details={"changed_fields": changed_fields,
                                  "before": {field: before[field] for field in changed_fields},
                                  "after": {field: after[field] for field in changed_fields}})
        return locked


def submit_proposal(proposal, submitted_by, computed_min_change_type=None):
    """Submit a proposal using a computed minimum derived from actual changes.

    The optional legacy argument is accepted for compatibility but ignored;
    callers cannot choose the computed minimum change type.
    """
    stale = False
    with transaction.atomic():
        dataset = Dataset.objects.select_for_update().get(pk=proposal.dataset_id)
        locked = DatasetProposal.objects.select_for_update().get(pk=proposal.pk)
        if locked.status != DatasetProposal.Status.DRAFT:
            raise ProposalLifecycleError("Only draft proposals can be submitted.")
        if locked.submitted_by_id != submitted_by.pk:
            if not locked.submitted_by_id and _can_edit_dataset(dataset, submitted_by):
                locked.submitted_by = submitted_by
                locked.save(update_fields=["submitted_by"])
            elif not _can_edit_dataset(dataset, submitted_by):
                raise UnauthorizedProposalReviewerError(
                    "Only the proposal submitter can submit this proposal."
                )

        active_submitted = DatasetProposal.objects.filter(
            dataset=dataset,
            status__in=[
                DatasetProposal.Status.PENDING_REVIEW,
                DatasetProposal.Status.CHANGES_REQUESTED,
                DatasetProposal.Status.APPROVED,
            ],
        ).exclude(pk=locked.pk).first()
        if active_submitted:
            status_display = active_submitted.get_status_display()
            raise ProposalLifecycleError(
                f"This dataset already has a proposal currently undergoing review (status: {status_display}). "
                "Another proposal cannot be submitted until the active review is completed."
            )
        has_revision_permission_grant = False
        if locked.source == DatasetProposal.Source.REVISION_REQUEST:
            from .revisions import consume_revision_permission, has_revision_permission

            has_revision_permission_grant = has_revision_permission(dataset, submitted_by)
            if not has_revision_permission_grant and DatasetProposalActivity.objects.filter(
                proposal=locked, action__in=[DatasetProposalActivity.Action.SUBMITTED, DatasetProposalActivity.Action.RESUBMITTED]
            ).exists():
                has_revision_permission_grant = True
        is_public_published = (
            dataset.visibility == Dataset.Visibility.PUBLIC
            and dataset.status in (Dataset.Status.PUBLISHED, Dataset.Status.APPROVED)
        )
        if not _can_edit_dataset(dataset, submitted_by) and not has_revision_permission_grant and not is_public_published:
            raise UnauthorizedProposalReviewerError(
                "The submitter does not have edit access or approved revision permission."
            )

        if (
            dataset.published_release_id != locked.base_release_id
            or locked.base_release.status != "published"
        ):
            stale_at = timezone.now()
            DatasetProposal.objects.transition(
                locked.pk, DatasetProposal.Status.STALE, last_activity_at=stale_at,
            )
            _record_activity(locked, DatasetProposalActivity.Action.STALE, submitted_by,
                             from_status=DatasetProposal.Status.DRAFT, to_status=DatasetProposal.Status.STALE)
            stale = True
        else:
            was_resubmission = DatasetProposalActivity.objects.filter(
                proposal=locked, action=DatasetProposalActivity.Action.CHANGES_REQUESTED
            ).exists()
            # A new review round must not inherit decisions from the previous version.
            if was_resubmission:
                locked.votes.all().delete()
            classification = classify_proposal(locked)
            computed_min_change_type = classification.minimum_change_type
            submitted_at = timezone.now()
            DatasetProposal.objects.transition(
                locked.pk,
                DatasetProposal.Status.PENDING_REVIEW,
                computed_min_change_type=computed_min_change_type,
                submitted_at=submitted_at,
                last_activity_at=submitted_at,
            )
            _record_activity(
                locked,
                DatasetProposalActivity.Action.RESUBMITTED if was_resubmission else DatasetProposalActivity.Action.SUBMITTED,
                submitted_by,
                from_status=DatasetProposal.Status.DRAFT,
                to_status=DatasetProposal.Status.PENDING_REVIEW,
                details={"computed_min_change_type": computed_min_change_type},
            )
            User = get_user_model()
            reviewers = User.objects.filter(profile__roles__role="reviewer").exclude(id=submitted_by.id).distinct()
            for reviewer in reviewers:
                notify(
                    user=reviewer,
                    notification_type=Notification.NotificationType.CONTENT_UPDATE_PENDING,
                    message=f'A proposal for dataset "{dataset.title}" requires review.',
                    dataset=dataset,
                    link_path=f"/admin-panel/proposals/{locked.id}",
                )
            notify(
                user=submitted_by,
                notification_type=Notification.NotificationType.REVISION_PROPOSED,
                message=f'Your proposal for "{dataset.title}" has been submitted for peer review.',
                dataset=dataset,
                link_path=f"/datasets/{dataset.id}/proposals/{locked.id}",
            )
            if dataset.owner_id and dataset.owner_id != submitted_by.id:
                submitter_name = getattr(getattr(submitted_by, "profile", None), "full_name", "") or submitted_by.email
                notify(
                    user=dataset.owner,
                    notification_type=Notification.NotificationType.REVISION_PROPOSED,
                    message=f'{submitter_name} submitted a revision proposal for your dataset "{dataset.title}".',
                    dataset=dataset,
                    link_path=f"/datasets/{dataset.id}/proposals/{locked.id}",
                )
            if locked.source == DatasetProposal.Source.REVISION_REQUEST:
                consume_revision_permission(dataset, submitted_by)
    if stale:
        raise ProposalLifecycleError(
            "The proposal base release is no longer current; the proposal is stale."
        )
    return DatasetProposal.objects.get(pk=proposal.pk)


def submit_proposal_vote(proposal, reviewer, vote, reason="", auto_publish=False):
    if vote not in DatasetProposalVote.Vote.values:
        raise ValueError("vote must be approve or reject.")
    reason = (reason or "").strip()
    if vote == DatasetProposalVote.Vote.REJECT and not reason:
        raise ValueError("A reason is required to reject a proposal.")
    if not _is_reviewer(reviewer):
        raise UnauthorizedProposalReviewerError(
            "Only users with the reviewer role may vote on proposals."
        )

    with transaction.atomic():
        proposal_dataset_id = DatasetProposal.objects.values_list(
            "dataset_id", flat=True
        ).get(pk=proposal.pk)
        Dataset.objects.select_for_update().get(pk=proposal_dataset_id)
        locked = DatasetProposal.objects.select_for_update().get(pk=proposal.pk)
        if locked.status != DatasetProposal.Status.PENDING_REVIEW:
            raise ProposalLifecycleError("This proposal is not awaiting review.")
        if locked.submitted_by_id == reviewer.pk:
            raise UnauthorizedProposalReviewerError("A proposal submitter cannot review their own proposal.")
        try:
            with transaction.atomic():
                vote_row = DatasetProposalVote.objects.create(
                    proposal=locked,
                    reviewer=reviewer,
                    vote=vote,
                    reason=reason,
                )
                _record_activity(locked, DatasetProposalActivity.Action.VOTE_CAST, reviewer,
                                 from_status=locked.status, to_status=locked.status,
                                 reason=reason, details={"vote": vote, "vote_id": str(vote_row.pk)})
        except IntegrityError as exc:
            raise DuplicateProposalVoteError(
                "A reviewer may submit only one decision per proposal."
            ) from exc

        reviewer_count = _reviewer_count()
        configured_quorum = getattr(settings, "ORDP_REVIEWER_QUORUM", 3)
        quorum = min(configured_quorum, reviewer_count) or 1
        eligible_votes = locked.votes.filter(
            reviewer__profile__roles__role="reviewer"
        )
        approvals = eligible_votes.filter(
            vote=DatasetProposalVote.Vote.APPROVE
        ).count()
        rejections = eligible_votes.filter(
            vote=DatasetProposalVote.Vote.REJECT
        ).count()
        votes_cast = approvals + rejections

        decision = None
        is_tied = False
        if votes_cast >= quorum:
            if approvals > rejections:
                decision = DatasetProposal.Status.APPROVED
            elif rejections > approvals:
                decision = DatasetProposal.Status.REJECTED
            elif approvals == rejections and votes_cast >= reviewer_count:
                is_tied = True
                _record_activity(
                    locked,
                    DatasetProposalActivity.Action.TIE_DETECTED,
                    reviewer,
                    from_status=locked.status,
                    to_status=locked.status,
                    reason=f"Voting reached a tie ({approvals}-{rejections}) after all {reviewer_count} eligible reviewers voted. Tie-break resolution required.",
                    details={
                        "approvals": approvals,
                        "rejections": rejections,
                        "votes_cast": votes_cast,
                        "reviewer_count": reviewer_count,
                        "quorum": quorum,
                    },
                )
                admin_and_reviewers = User.objects.filter(
                    profile__roles__role__in=["reviewer", "admin"]
                ).distinct()
                for recipient in admin_and_reviewers:
                    notify(
                        user=recipient,
                        notification_type=Notification.NotificationType.CONTENT_UPDATE_PENDING,
                        message=f'Proposal for "{locked.dataset.title}" reached a tie ({approvals}-{rejections}). Administrative tie-break resolution required.',
                        dataset=locked.dataset,
                        link_path=f"/admin-panel/proposals/{locked.id}",
                    )

        published_release = None
        if decision:
            decided_at = timezone.now()
            DatasetProposal.objects.transition(
                locked.pk, decision, decided_at=decided_at, last_activity_at=decided_at,
            )
            _record_activity(locked,
                DatasetProposalActivity.Action.APPROVED if decision == DatasetProposal.Status.APPROVED else DatasetProposalActivity.Action.REJECTED,
                reviewer, from_status=DatasetProposal.Status.PENDING_REVIEW,
                to_status=decision, details={"approve_votes": approvals, "reject_votes": rejections, "quorum": quorum})

            if decision == DatasetProposal.Status.APPROVED and auto_publish:
                from apps.datasets.services.publication import publish_proposal, InvalidStoredObjectError
                try:
                    published_release = publish_proposal(
                        locked, published_by=reviewer, require_verified=True
                    )
                except InvalidStoredObjectError:
                    published_release = publish_proposal(
                        locked, published_by=reviewer, require_verified=False
                    )
                except Exception as pub_err:
                    import logging
                    logging.getLogger(__name__).exception("Failed to auto-publish approved proposal %s: %s", locked.id, pub_err)

            if locked.submitted_by:
                if decision == DatasetProposal.Status.APPROVED and auto_publish:
                    notif_msg = (
                        f'Your proposal for "{locked.dataset.title}" has been approved and published as Release v{published_release.version}!'
                        if published_release
                        else f'Your proposal for "{locked.dataset.title}" has been approved by the committee.'
                    )
                    notif_link = (
                        f"/datasets/{locked.dataset_id}/releases/{published_release.id}"
                        if published_release
                        else f"/datasets/{locked.dataset_id}/proposals/{locked.id}"
                    )
                    notify(
                        user=locked.submitted_by,
                        notification_type=Notification.NotificationType.DATASET_APPROVED,
                        message=notif_msg,
                        dataset=locked.dataset,
                        link_path=notif_link,
                    )
                else:
                    notify(
                        user=locked.submitted_by,
                        notification_type=Notification.NotificationType.REVISION_REJECTED,
                        message=f'Your proposal for "{locked.dataset.title}" was not approved by the committee.',
                        dataset=locked.dataset,
                        link_path=f"/datasets/{locked.dataset_id}/proposals/{locked.id}",
                    )
            if locked.dataset.owner_id and locked.dataset.owner_id != (locked.submitted_by_id or None):
                if decision == DatasetProposal.Status.APPROVED:
                    notif_msg = (
                        f'A new release v{published_release.version} for your dataset "{locked.dataset.title}" has been approved and published!'
                        if published_release
                        else f'A proposal for your dataset "{locked.dataset.title}" has been approved.'
                    )
                    notif_link = (
                        f"/datasets/{locked.dataset_id}/releases/{published_release.id}"
                        if published_release
                        else f"/datasets/{locked.dataset_id}/proposals/{locked.id}"
                    )
                    notify(
                        user=locked.dataset.owner,
                        notification_type=Notification.NotificationType.DATASET_APPROVED,
                        message=notif_msg,
                        dataset=locked.dataset,
                        link_path=notif_link,
                    )
                else:
                    notify(
                        user=locked.dataset.owner,
                        notification_type=Notification.NotificationType.REVISION_REJECTED,
                        message=f'A proposal for your dataset "{locked.dataset.title}" was declined by the committee.',
                        dataset=locked.dataset,
                        link_path=f"/datasets/{locked.dataset_id}/proposals/{locked.id}",
                    )
        else:
            locked.last_activity_at = timezone.now()
            locked.save(update_fields=["last_activity_at"])

        final_status = (
            DatasetProposal.Status.PUBLISHED
            if published_release
            else (decision or DatasetProposal.Status.PENDING_REVIEW)
        )
        return {
            "status": final_status,
            "decision": decision or DatasetProposal.Status.PENDING_REVIEW,
            "approve_votes": approvals,
            "reject_votes": rejections,
            "quorum": quorum,
            "is_tied": is_tied,
            "release_id": str(published_release.pk) if published_release else None,
            "version": published_release.version if published_release else None,
        }


def resolve_proposal_tie(proposal, resolver, decision, reason="", auto_publish=False):
    """Explicit tie-break resolution by an administrator or committee lead."""
    if decision not in (DatasetProposal.Status.APPROVED, DatasetProposal.Status.REJECTED):
        raise ValueError("Decision must be either approved or rejected.")
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A documented rationale is required to resolve a tied proposal.")
    profile = getattr(resolver, "profile", None)
    is_admin = resolver.is_superuser or (profile and profile.has_role("admin"))
    if not is_admin:
        raise UnauthorizedProposalReviewerError("Only an administrator or committee lead can resolve a proposal tie.")

    with transaction.atomic():
        proposal_dataset_id = DatasetProposal.objects.values_list("dataset_id", flat=True).get(pk=proposal.pk)
        Dataset.objects.select_for_update().get(pk=proposal_dataset_id)
        locked = DatasetProposal.objects.select_for_update().get(pk=proposal.pk)
        if locked.status != DatasetProposal.Status.PENDING_REVIEW:
            raise ProposalLifecycleError("Only proposals awaiting review in a tied state can be resolved.")

        votes = locked.votes.filter(reviewer__profile__roles__role="reviewer")
        approvals = votes.filter(vote=DatasetProposalVote.Vote.APPROVE).count()
        rejections = votes.filter(vote=DatasetProposalVote.Vote.REJECT).count()
        votes_cast = approvals + rejections
        reviewer_count = _reviewer_count()
        configured_quorum = getattr(settings, "ORDP_REVIEWER_QUORUM", 3)
        quorum = min(configured_quorum, reviewer_count) or 1

        if votes_cast < quorum or approvals != rejections:
            raise ProposalLifecycleError("Tie-breaker resolution is only valid when votes are tied at or above quorum.")

        decided_at = timezone.now()
        # Record tie-break activity first so database lifecycle trigger can verify the audited resolution
        _record_activity(
            locked,
            DatasetProposalActivity.Action.TIE_RESOLVED,
            resolver,
            from_status=DatasetProposal.Status.PENDING_REVIEW,
            to_status=decision,
            reason=reason,
            details={
                "tie_breaker_decision": decision,
                "approvals": approvals,
                "rejections": rejections,
                "resolved_by_id": str(resolver.pk),
            },
        )
        DatasetProposal.objects.transition(
            locked.pk, decision, decided_at=decided_at, last_activity_at=decided_at, is_tie_breaker=True,
        )

        published_release = None
        if decision == DatasetProposal.Status.APPROVED and auto_publish:
            from apps.datasets.services.publication import publish_proposal, InvalidStoredObjectError
            try:
                published_release = publish_proposal(
                    locked, published_by=resolver, require_verified=True
                )
            except InvalidStoredObjectError:
                published_release = publish_proposal(
                    locked, published_by=resolver, require_verified=False
                )
            except Exception as pub_err:
                import logging
                logging.getLogger(__name__).exception("Failed to auto-publish tie-break approved proposal %s: %s", locked.id, pub_err)

        if locked.submitted_by:
            notif_type = (
                Notification.NotificationType.DATASET_APPROVED
                if decision == DatasetProposal.Status.APPROVED
                else Notification.NotificationType.REVISION_REJECTED
            )
            outcome_text = (
                f"approved via tie-break and published as Release v{published_release.version}!"
                if published_release
                else ("approved via tie-break" if decision == DatasetProposal.Status.APPROVED else "declined via tie-break")
            )
            notif_link = (
                f"/datasets/{locked.dataset_id}/releases/{published_release.id}"
                if published_release
                else f"/datasets/{locked.dataset_id}/proposals/{locked.id}"
            )
            notify(
                user=locked.submitted_by,
                notification_type=notif_type,
                message=f'Your proposal for "{locked.dataset.title}" was {outcome_text}. Reason: {reason}',
                dataset=locked.dataset,
                link_path=notif_link,
            )

        final_status = (
            DatasetProposal.Status.PUBLISHED
            if published_release
            else decision
        )
        return {
            "status": final_status,
            "resolved_by": resolver.username,
            "decision": decision,
            "reason": reason,
            "release_id": str(published_release.pk) if published_release else None,
            "version": published_release.version if published_release else None,
        }



def request_proposal_changes(proposal, reviewer, reason):
    """Move a pending proposal back to its submitter with mandatory feedback."""
    reason = (reason or "").strip()
    if not reason:
        raise ValueError("A clear explanation is required when requesting changes.")
    if not _is_reviewer(reviewer):
        raise UnauthorizedProposalReviewerError("Only a reviewer may request proposal changes.")
    with transaction.atomic():
        dataset_id = DatasetProposal.objects.values_list("dataset_id", flat=True).get(pk=proposal.pk)
        Dataset.objects.select_for_update().get(pk=dataset_id)
        locked = DatasetProposal.objects.select_for_update().get(pk=proposal.pk)
        if locked.status != DatasetProposal.Status.PENDING_REVIEW:
            raise ProposalLifecycleError("Only proposals awaiting review can be sent back for changes.")
        if locked.submitted_by_id == reviewer.pk:
            raise UnauthorizedProposalReviewerError("A proposal submitter cannot request changes to their own proposal.")
        now = timezone.now()
        # Write feedback first so the PostgreSQL lifecycle trigger can require
        # a persisted, non-empty reviewer explanation for this transition.
        _record_activity(locked, DatasetProposalActivity.Action.CHANGES_REQUESTED, reviewer,
                         from_status=DatasetProposal.Status.PENDING_REVIEW,
                         to_status=DatasetProposal.Status.CHANGES_REQUESTED, reason=reason)
        DatasetProposal.objects.transition(
            locked.pk, DatasetProposal.Status.CHANGES_REQUESTED,
            decided_at=now, last_activity_at=now,
        )
        if locked.submitted_by:
            notify(
                user=locked.submitted_by,
                notification_type=Notification.NotificationType.CHANGES_REQUESTED,
                message=f'Changes were requested on your proposal for "{locked.dataset.title}". Reason: {reason}',
                dataset=locked.dataset,
                link_path=f"/datasets/{locked.dataset_id}/proposals/{locked.id}",
            )
        if locked.dataset.owner_id and locked.dataset.owner_id != (locked.submitted_by_id or None):
            notify(
                user=locked.dataset.owner,
                notification_type=Notification.NotificationType.CHANGES_REQUESTED,
                message=f'Reviewers requested changes on a revision proposal for your dataset "{locked.dataset.title}". Feedback: {reason}',
                dataset=locked.dataset,
                link_path=f"/datasets/{locked.dataset_id}/proposals/{locked.id}",
            )
        return DatasetProposal.objects.get(pk=locked.pk)


def resubmit_requested_proposal(proposal, actor):
    """Re-open a changes-requested proposal as a clean editable draft."""
    with transaction.atomic():
        dataset = Dataset.objects.select_for_update().get(pk=proposal.dataset_id)
        locked = DatasetProposal.objects.select_for_update().get(pk=proposal.pk)
        if locked.status != DatasetProposal.Status.CHANGES_REQUESTED:
            raise ProposalLifecycleError("Only proposals with requested changes can be resubmitted for editing.")
        if not _can_edit_proposal(dataset, locked, actor):
            raise UnauthorizedProposalReviewerError("Only the authorized submitter may revise this proposal.")
        now = timezone.now()
        DatasetProposal.objects.transition(
            locked.pk, DatasetProposal.Status.DRAFT,
            submitted_at=None, decided_at=None, computed_min_change_type=None,
            final_change_type=None, review_bypassed_at=None,
            review_bypassed_by_id=None, review_bypass_reason="",
            last_activity_at=now,
        )
        # Preserve old votes in immutable activity events, but invalidate them
        # before any owner edits can change the reviewed content.
        locked.votes.all().delete()
        _record_activity(locked, DatasetProposalActivity.Action.REOPENED_FOR_REVISION, actor,
                         from_status=DatasetProposal.Status.CHANGES_REQUESTED,
                         to_status=DatasetProposal.Status.DRAFT)
        return DatasetProposal.objects.get(pk=locked.pk)


def cancel_proposal(proposal, actor, reason=""):
    if reason is not None and not isinstance(reason, str):
        raise ValueError("Cancellation reason must be a string.")
    reason = (reason or "").strip()
    with transaction.atomic():
        dataset = Dataset.objects.select_for_update().get(pk=proposal.dataset_id)
        locked = DatasetProposal.objects.select_for_update().get(pk=proposal.pk)
        if locked.status == DatasetProposal.Status.DRAFT:
            if locked.submitted_by_id and actor.pk != locked.submitted_by_id:
                raise UnauthorizedProposalReviewerError("Only the draft author may cancel this draft.")
            if not locked.submitted_by_id and not _can_edit_dataset(dataset, actor):
                raise UnauthorizedProposalReviewerError("Only the draft author may cancel this draft.")
        else:
            if actor.pk != locked.submitted_by_id and not _can_edit_dataset(dataset, actor):
                raise UnauthorizedProposalReviewerError(
                    "Only the submitter or dataset owner may cancel this proposal."
                )
        if locked.status not in {
            DatasetProposal.Status.DRAFT,
            DatasetProposal.Status.PENDING_REVIEW,
            DatasetProposal.Status.CHANGES_REQUESTED,
            DatasetProposal.Status.APPROVED,
        }:
            raise ProposalLifecycleError("This proposal can no longer be cancelled.")
        now = timezone.now()
        old_status = locked.status
        DatasetProposal.objects.transition(
            locked.pk, DatasetProposal.Status.CANCELLED,
            decided_at=now, last_activity_at=now,
        )
        _record_activity(locked, DatasetProposalActivity.Action.CANCELLED, actor,
                         from_status=old_status, to_status=DatasetProposal.Status.CANCELLED,
                         reason=reason)
        return DatasetProposal.objects.get(pk=locked.pk)


def rebase_stale_proposal(proposal, actor):
    """Rebase a stale proposal onto the dataset's current published release.

    Creates a fresh editable draft proposal carrying over the proposed metadata,
    license changes, and valid non-conflicting proposed files from the stale proposal.
    """
    with transaction.atomic():
        dataset = Dataset.objects.select_for_update().get(pk=proposal.dataset_id)
        locked = DatasetProposal.objects.select_for_update().select_related("base_release").get(pk=proposal.pk)
        if locked.status != DatasetProposal.Status.STALE:
            raise ProposalLifecycleError("Only stale proposals can be rebased.")
        if locked.submitted_by_id != actor.pk and not _can_edit_dataset(dataset, actor):
            raise UnauthorizedProposalReviewerError(
                "Only the submitter or dataset owner may rebase this proposal."
            )
        if not dataset.published_release_id:
            raise ProposalLifecycleError("The dataset has no active published release to rebase onto.")

        active_proposal = dataset.proposals.filter(status__in=DatasetProposal.ACTIVE_STATUSES).first()
        if active_proposal:
            raise ProposalLifecycleError(f"Dataset already has an active proposal ({active_proposal.id}).")

        current_base = DatasetRelease.objects.select_for_update().get(pk=dataset.published_release_id)
        if current_base.status != DatasetRelease.Status.PUBLISHED:
            raise ProposalLifecycleError("The current dataset release is not published.")

        new_proposal = DatasetProposal.objects.create(
            dataset=dataset,
            base_release=current_base,
            source=locked.source,
            status=DatasetProposal.Status.DRAFT,
            proposed_metadata=copy.deepcopy(locked.proposed_metadata),
            proposed_license=copy.deepcopy(locked.proposed_license),
            license_change_reason=locked.license_change_reason,
            declared_change_type=locked.declared_change_type,
            change_summary=locked.change_summary,
            release_notes=locked.release_notes,
            submitted_by=actor,
        )

        base_files = current_base.files.select_related("stored_object").order_by("display_order")
        DatasetProposalFile.objects.bulk_create([
            DatasetProposalFile(
                proposal=new_proposal,
                stored_object=bf.stored_object,
                logical_file_id=bf.logical_file_id,
                display_order=bf.display_order,
            )
            for bf in base_files
        ])

        stale_base_file_ids = set(locked.base_release.files.values_list("logical_file_id", flat=True))
        stale_proposal_files = locked.files.select_related("stored_object").order_by("display_order")
        for spf in stale_proposal_files:
            if spf.logical_file_id not in stale_base_file_ids:
                if not new_proposal.files.filter(logical_file_id=spf.logical_file_id).exists() and not new_proposal.files.filter(stored_object=spf.stored_object).exists():
                    DatasetProposalFile.objects.create(
                        proposal=new_proposal,
                        stored_object=spf.stored_object,
                        logical_file_id=spf.logical_file_id,
                        display_order=spf.display_order,
                    )

        _record_activity(new_proposal, DatasetProposalActivity.Action.CONTENT_UPDATED, actor,
                         from_status=DatasetProposal.Status.DRAFT, to_status=DatasetProposal.Status.DRAFT,
                         reason=f"Rebased from stale proposal {locked.pk}")
        return new_proposal

