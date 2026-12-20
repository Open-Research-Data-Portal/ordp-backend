import uuid
from django.test import TestCase
from django.utils import timezone
from rest_framework.test import APIClient

from unittest.mock import patch

from apps.accounts.models import UserRole
from apps.datasets.factories import make_user
from apps.admin_panel.models import ModerationDecision, DatasetReviewerAssignment
from apps.datasets.models import (
    ChangeType,
    Contributor,
    Dataset,
    DatasetFile,
    DatasetProposal,
    DatasetProposalVote,
    DatasetRelease,
    DatasetReleaseFile,
    StoredObject,
)
from apps.datasets.services.file_integrity import create_stored_object_record
from apps.datasets.services.publication import (
    create_dataset_proposal,
    publish_initial_dataset,
    add_proposal_file,
)
from apps.datasets.services.proposals import submit_proposal


class WorkflowPublicationE2ETests(TestCase):
    def setUp(self):
        self.owner = make_user("wf-owner", "wf-owner@aastu.edu.et", role="researcher")
        self.coauthor = make_user("wf-coauthor", "wf-coauthor@aastu.edu.et", role="researcher")
        self.random_user = make_user("wf-other", "wf-other@aastu.edu.et", role="researcher")
        self.admin = make_user("wf-admin", "wf-admin@aastu.edu.et", role="admin")

        self.reviewers = [
            make_user(f"wf-rev-{i}", f"wf-rev-{i}@aastu.edu.et", role="reviewer")
            for i in range(3)
        ]

        self.client = APIClient()

    def _create_dataset_with_files(self, title="Test Dataset", status=Dataset.Status.PENDING):
        dataset = Dataset.objects.create(
            title=title,
            owner=self.owner,
            status=status,
            visibility=Dataset.Visibility.PUBLIC,
        )
        so = create_stored_object_record(
            object_id=uuid.uuid4(),
            storage_key=f"objects/{dataset.id}/{uuid.uuid4()}/data.csv",
            dataset=dataset,
            original_filename="data.csv",
            file_type="csv",
            file_size=100,
            checksum="a" * 64,
            uploaded_by=self.owner,
        )
        file_row = DatasetFile.objects.create(
            dataset=dataset,
            stored_object=so,
            file_key=so.storage_key,
            original_filename="data.csv",
            file_type="csv",
            file_size=100,
            checksum="a" * 64,
        )
        return dataset, so, file_row

    @patch("apps.datasets.services.publication.verify_stored_object_in_storage")
    def test_workflow_a_initial_dataset_publication(self, mock_verify):
        """Workflow A: Initial dataset review reaches quorum -> baseline release published."""
        dataset, so, file_row = self._create_dataset_with_files(title="Workflow A Dataset")
        self.assertEqual(dataset.status, Dataset.Status.PENDING)
        self.assertIsNone(dataset.published_release)

        # Assign reviewers to the dataset
        for reviewer in self.reviewers:
            DatasetReviewerAssignment.objects.create(dataset=dataset, reviewer=reviewer)

        # Reviewer 1 votes approved
        self.client.force_authenticate(user=self.reviewers[0])
        res1 = self.client.post(
            f"/api/admin-panel/{dataset.id}/decide/",
            {"decision": "approved", "reason": "Meets quality standards."},
            format="json",
        )
        self.assertEqual(res1.status_code, 200)
        dataset.refresh_from_db()
        # 1 vote is below quorum (2 required)
        self.assertEqual(dataset.status, Dataset.Status.PENDING)
        self.assertIsNone(dataset.published_release)

        # Reviewer 2 votes approved -> quorum reached!
        self.client.force_authenticate(user=self.reviewers[1])
        res2 = self.client.post(
            f"/api/admin-panel/{dataset.id}/decide/",
            {"decision": "approved", "reason": "Approved for publication."},
            format="json",
        )
        self.assertEqual(res2.status_code, 200)
        dataset.refresh_from_db()

        # Quorum satisfied: Initial release v1.0.0 must be created and published!
        self.assertEqual(dataset.status, Dataset.Status.PUBLISHED)
        self.assertIsNotNone(dataset.published_release)
        self.assertEqual(dataset.published_release.version, "1.0.0")
        self.assertEqual(dataset.published_release.status, DatasetRelease.Status.PUBLISHED)
        self.assertIsNotNone(dataset.published_release.persistent_identifier)

    def test_workflow_b_existing_dataset_revision_publication(self):
        """Workflow B: Revision proposal gets 3 reviewer approvals -> new release auto-published."""
        dataset, so, file_row = self._create_dataset_with_files(
            title="Workflow B Published Dataset", status=Dataset.Status.PUBLISHED
        )
        # Establish initial baseline release
        base_release = publish_initial_dataset(dataset, published_by=self.admin, require_verified=False)
        dataset.refresh_from_db()
        self.assertEqual(dataset.published_release.version, "1.0.0")

        # Owner proposes revision with updated description and a new file
        proposal = create_dataset_proposal(
            dataset=dataset,
            base_release=base_release,
            submitted_by=self.owner,
            source=DatasetProposal.Source.OWNER_EDIT,
            proposed_metadata={"description": "Updated research methodology and findings."},
            declared_change_type="minor",
            change_summary="Added supplemental findings data.",
        )
        new_so = create_stored_object_record(
            object_id=uuid.uuid4(),
            storage_key=f"objects/{dataset.id}/{uuid.uuid4()}/supplement.csv",
            dataset=dataset,
            original_filename="supplement.csv",
            file_type="csv",
            file_size=200,
            checksum="b" * 64,
            uploaded_by=self.owner,
        )
        add_proposal_file(proposal, new_so)

        # Submit proposal for committee review
        submitted_proposal = submit_proposal(proposal, self.owner, ChangeType.MINOR)
        self.assertEqual(submitted_proposal.status, DatasetProposal.Status.PENDING_REVIEW)

        # Reviewer 1 votes approve via API
        self.client.force_authenticate(user=self.reviewers[0])
        vote_res1 = self.client.post(
            f"/api/datasets/proposals/{proposal.id}/vote/",
            {"vote": "approve", "reason": "Good improvements."},
            format="json",
        )
        self.assertEqual(vote_res1.status_code, 200)
        self.assertEqual(vote_res1.data["status"], DatasetProposal.Status.PENDING_REVIEW)

        # Reviewer 2 votes approve via API
        self.client.force_authenticate(user=self.reviewers[1])
        vote_res2 = self.client.post(
            f"/api/datasets/proposals/{proposal.id}/vote/",
            {"vote": "approve", "reason": "Approved."},
            format="json",
        )
        self.assertEqual(vote_res2.status_code, 200)
        self.assertEqual(vote_res2.data["status"], DatasetProposal.Status.PENDING_REVIEW)

        # Reviewer 3 votes approve via API -> Quorum (3 approvals) reached!
        self.client.force_authenticate(user=self.reviewers[2])
        vote_res3 = self.client.post(
            f"/api/datasets/proposals/{proposal.id}/vote/",
            {"vote": "approve", "reason": "Final approval."},
            format="json",
        )
        self.assertEqual(vote_res3.status_code, 200)

        # Proposal must be auto-published!
        self.assertEqual(vote_res3.data["status"], DatasetProposal.Status.PUBLISHED)
        self.assertIsNotNone(vote_res3.data["release_id"])
        self.assertEqual(vote_res3.data["version"], "1.1.0")

        # Dataset published_release pointer must now point to the new release
        dataset.refresh_from_db()
        self.assertEqual(dataset.published_release.version, "1.1.0")
        self.assertEqual(dataset.published_release.status, DatasetRelease.Status.PUBLISHED)

        # Verify base release remains immutable
        base_release.refresh_from_db()
        self.assertEqual(base_release.version, "1.0.0")
        self.assertEqual(base_release.metadata_snapshot["title"], "Workflow B Published Dataset")
        self.assertEqual(base_release.files.count(), 1)

        # Verify new release has both files
        new_release = dataset.published_release
        self.assertEqual(new_release.files.count(), 2)
        self.assertEqual(new_release.metadata_snapshot["description"], "Updated research methodology and findings.")

        # Verify proposal reached PUBLISHED with resulting_release linked
        proposal.refresh_from_db()
        self.assertEqual(proposal.status, DatasetProposal.Status.PUBLISHED)
        self.assertEqual(proposal.resulting_release_id, new_release.id)

    def test_visibility_transition_and_audit_rules(self):
        """Test strict authorization, status guards, and reason rules on visibility changes."""
        dataset, so, file_row = self._create_dataset_with_files(
            title="Visibility Test Dataset", status=Dataset.Status.PUBLISHED
        )

        # 1. Bypassing through update_dataset endpoint is rejected
        self.client.force_authenticate(user=self.owner)
        bypass_res = self.client.patch(
            f"/api/datasets/{dataset.id}/update/",
            {"visibility": "private"},
            format="json",
        )
        self.assertEqual(bypass_res.status_code, 400)
        self.assertIn("Direct modification of visibility", bypass_res.data["detail"])

        # 2. Transition without reason or with reason < 5 chars is rejected
        short_reason_res = self.client.post(
            f"/api/datasets/{dataset.id}/visibility/",
            {"visibility": "restricted", "reason": "bad"},
            format="json",
        )
        self.assertEqual(short_reason_res.status_code, 400)
        self.assertIn("at least 5 characters", short_reason_res.data["detail"])

        # 3. Non-owner (random user) cannot change visibility
        self.client.force_authenticate(user=self.random_user)
        unauth_res = self.client.post(
            f"/api/datasets/{dataset.id}/visibility/",
            {"visibility": "restricted", "reason": "Legitimate reason from unauthorized user."},
            format="json",
        )
        self.assertEqual(unauth_res.status_code, 403)

        # 4. Public dataset cannot be toggled while under review
        pending_dataset, _, _ = self._create_dataset_with_files(
            title="Pending Review Dataset", status=Dataset.Status.PENDING
        )
        self.client.force_authenticate(user=self.owner)
        pending_vis_res = self.client.post(
            f"/api/datasets/{pending_dataset.id}/visibility/",
            {"visibility": "private", "reason": "Attempt to hide pending review."},
            format="json",
        )
        self.assertEqual(pending_vis_res.status_code, 400)
        self.assertIn("while it is under peer review", pending_vis_res.data["detail"])

        # 5. Owner changing public -> restricted with valid reason succeeds
        valid_res = self.client.post(
            f"/api/datasets/{dataset.id}/visibility/",
            {"visibility": "restricted", "reason": "Sensitive proprietary data discovered."},
            format="json",
        )
        self.assertEqual(valid_res.status_code, 200)
        dataset.refresh_from_db()
        self.assertEqual(dataset.visibility, Dataset.Visibility.RESTRICTED)
