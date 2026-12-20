import uuid
from unittest.mock import patch
from django.core import mail
from django.test import TestCase
from rest_framework import status
from rest_framework.test import APITestCase

from apps.datasets.factories import make_user
from apps.datasets.models import (
    Dataset, DatasetProposal, DatasetRelease, DatasetProposalVote, Contributor,
    StoredObject, DatasetFile, DatasetReleaseFile
)
from apps.metadata.models import Category, Metadata
from apps.notifications.models import Notification
from apps.datasets.services.proposals import (
    submit_proposal, submit_proposal_vote, request_proposal_changes
)
from apps.datasets.services.publication import (
    create_dataset_proposal, publish_proposal, withdraw_release
)


class VersioningNotificationsAndEmailsTests(TestCase):
    def setUp(self):
        self.owner = make_user("dsowner", "dsowner@aastu.edu.et")
        self.submitter = make_user("dssubmitter", "dssubmitter@aastu.edu.et")
        self.reviewer1 = make_user("reviewer1", "rev1@aastu.edu.et", role="reviewer")
        self.reviewer2 = make_user("reviewer2", "rev2@aastu.edu.et", role="reviewer")
        self.reviewer3 = make_user("reviewer3", "rev3@aastu.edu.et", role="reviewer")

        self.category = Category.objects.create(name="Notification Category", status=Category.Status.APPROVED)
        self.dataset = Dataset.objects.create(
            title="Notification Test Dataset",
            owner=self.owner,
            visibility=Dataset.Visibility.PUBLIC,
            status=Dataset.Status.PUBLISHED,
        )
        Metadata.objects.create(dataset=self.dataset, description="Test description", category=self.category)

        self.object = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key=f"objects/{self.dataset.pk}/{uuid.uuid4()}/data.csv",
            original_filename="data.csv", file_type="csv", file_size=100,
            checksum_sha256="b" * 64,
        )
        self.file = DatasetFile.objects.create(
            dataset=self.dataset, file_key=self.object.storage_key,
            original_filename="data.csv", file_type="csv", file_size=100,
            checksum="b" * 64, stored_object=self.object,
        )

        self.release_v1 = DatasetRelease.objects.create(
            dataset=self.dataset,
            major=1, minor=0, patch=0,
            metadata_snapshot={
                "schema_version": 1,
                "title": self.dataset.title,
                "description": "Test description",
                "category": {"id": str(self.category.id), "name": self.category.name, "description": ""},
                "creator": {"name": "Test Owner", "affiliation": "AASTU"},
                "contributors": [], "keywords": [], "languages": [], "characteristics": [],
                "coverage": {"geographic": "", "temporal": ""},
                "methodology": {}, "citation": {}, "resources": {"related_resources": ""},
            },
            change_summary="Initial release",
        )
        DatasetReleaseFile.objects.create(
            release=self.release_v1,
            stored_object=self.object,
            logical_file_id=self.file.pk,
        )
        self.release_v1.status = DatasetRelease.Status.PUBLISHED
        self.release_v1.save(update_fields=["status"])
        self.dataset.published_release = self.release_v1
        self.dataset.save(update_fields=["published_release"])

        mail.outbox.clear()
        Notification.objects.all().delete()

    def test_proposal_submission_sends_notifications_and_emails(self):
        proposal = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.release_v1,
            submitted_by=self.submitter,
            change_summary="Adding enhanced metadata",
            proposed_metadata={"description": "Updated enhanced metadata description"},
        )
        mail.outbox.clear()
        Notification.objects.all().delete()

        submit_proposal(proposal, self.submitter)

        # 1. Submitter received confirmation notification
        sub_notif = Notification.objects.filter(
            user=self.submitter,
            notification_type=Notification.NotificationType.REVISION_PROPOSED,
        ).first()
        self.assertIsNotNone(sub_notif)
        self.assertIn("has been submitted for peer review", sub_notif.message)
        self.assertTrue(sub_notif.email_sent)

        # 2. Owner received notification of external submission
        owner_notif = Notification.objects.filter(
            user=self.owner,
            notification_type=Notification.NotificationType.REVISION_PROPOSED,
        ).first()
        self.assertIsNotNone(owner_notif)
        self.assertIn("submitted a revision proposal", owner_notif.message)
        self.assertTrue(owner_notif.email_sent)

        # 3. Reviewers received pending workload notifications
        rev_notifs = Notification.objects.filter(
            notification_type=Notification.NotificationType.CONTENT_UPDATE_PENDING,
        )
        self.assertEqual(rev_notifs.count(), 3)
        self.assertTrue(all(n.email_sent for n in rev_notifs))

        # Check emails in django test outbox
        self.assertGreaterEqual(len(mail.outbox), 5)  # 1 submitter + 1 owner + 3 reviewers
        recipient_emails = [m.to[0] for m in mail.outbox]
        self.assertIn(self.submitter.email, recipient_emails)
        self.assertIn(self.owner.email, recipient_emails)
        self.assertIn(self.reviewer1.email, recipient_emails)

        # Verify email contents contain branding and link
        sub_email = next(m for m in mail.outbox if m.to == [self.submitter.email])
        self.assertIn("ORDP", sub_email.subject)
        self.assertIn("proposals", sub_email.body)

    def test_request_changes_sends_notification_and_email_with_reason(self):
        proposal = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.release_v1,
            submitted_by=self.submitter,
            change_summary="Submission to be revised",
            proposed_metadata={"description": "Updated text"},
        )
        submit_proposal(proposal, self.submitter)
        mail.outbox.clear()
        Notification.objects.all().delete()

        feedback = "Please provide more detail in the methodology and cite funding."
        request_proposal_changes(proposal, self.reviewer1, feedback)

        # Submitter received CHANGES_REQUESTED notification
        sub_notif = Notification.objects.filter(
            user=self.submitter,
            notification_type=Notification.NotificationType.CHANGES_REQUESTED,
        ).first()
        self.assertIsNotNone(sub_notif)
        self.assertIn(feedback, sub_notif.message)
        self.assertTrue(sub_notif.email_sent)

        # Email sent to submitter with reviewer feedback
        self.assertGreaterEqual(len(mail.outbox), 1)
        sub_email = next(m for m in mail.outbox if m.to == [self.submitter.email])
        self.assertIn("Changes requested", sub_email.subject)
        self.assertIn(feedback, sub_email.body)

    def test_approval_and_publication_sends_version_published_notifications(self):
        proposal = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.release_v1,
            submitted_by=self.submitter,
            change_summary="Bugfix typo in description",
            declared_change_type="patch",
            proposed_metadata={"description": "Corrected description"},
        )
        submit_proposal(proposal, self.submitter)
        mail.outbox.clear()
        Notification.objects.all().delete()

        # Reviewers vote to approve
        submit_proposal_vote(proposal, self.reviewer1, DatasetProposalVote.Vote.APPROVE, reason="Looks great", auto_publish=False)
        submit_proposal_vote(proposal, self.reviewer2, DatasetProposalVote.Vote.APPROVE, reason="Approved", auto_publish=False)
        result = submit_proposal_vote(proposal, self.reviewer3, DatasetProposalVote.Vote.APPROVE, reason="Final approval", auto_publish=True)

        self.assertEqual(result["status"], "published")

        # Submitter received notification of publication
        sub_notif = Notification.objects.filter(
            user=self.submitter,
            notification_type__in=[
                Notification.NotificationType.DATASET_APPROVED,
                Notification.NotificationType.NEW_VERSION_AVAILABLE,
            ],
        ).first()
        self.assertIsNotNone(sub_notif)
        self.assertIn("published", sub_notif.message.lower())

        # Dataset owner received notification
        owner_notif = Notification.objects.filter(
            user=self.owner,
            notification_type__in=[
                Notification.NotificationType.DATASET_APPROVED,
                Notification.NotificationType.NEW_VERSION_AVAILABLE,
            ],
        ).first()
        self.assertIsNotNone(owner_notif)
        self.assertIn("published", owner_notif.message.lower())

    def test_release_withdrawal_sends_tombstone_notification_and_stales_proposals(self):
        draft_prop = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.release_v1,
            submitted_by=self.submitter,
            change_summary="Draft based on v1",
            proposed_metadata={"description": "My draft"},
        )
        mail.outbox.clear()
        Notification.objects.all().delete()

        withdraw_reason = "Retracted due to data licensing dispute"
        withdraw_release(self.release_v1, self.owner, withdraw_reason)

        # Owner received withdrawal notification
        owner_notif = Notification.objects.filter(
            user=self.owner,
            notification_type=Notification.NotificationType.DATASET_REJECTED,
        ).first()
        self.assertIsNotNone(owner_notif)
        self.assertIn(withdraw_reason, owner_notif.message)

        # Active proposal submitter received STALE notification
        stale_notif = Notification.objects.filter(
            user=self.submitter,
            notification_type=Notification.NotificationType.CONTENT_UPDATE_PENDING,
        ).first()
        self.assertIsNotNone(stale_notif)
        self.assertIn("stale", stale_notif.message.lower())
