import uuid
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.datasets.factories import make_user
from apps.datasets.models import (
    Dataset, DatasetFile, DatasetProposal, DatasetRelease,
    StoredObject, ChangeType
)
from apps.datasets.services.publication import (
    create_dataset_proposal, add_proposal_file, replace_proposal_file,
    remove_proposal_file, publish_initial_dataset
)
from apps.datasets.services.proposals import submit_proposal
from apps.metadata.models import Category, Metadata, Keyword


class ProposalDiffTests(APITestCase):
    def setUp(self):
        self.owner = make_user("diffowner", "diffowner@aastu.edu.et")
        self.reviewer = make_user("diffreviewer", "diffreviewer@aastu.edu.et", role="reviewer")
        self.outsider = make_user("diffoutsider", "diffoutsider@aastu.edu.et")

        self.category = Category.objects.create(name="Data Science", status=Category.Status.APPROVED)
        self.dataset = Dataset.objects.create(
            title="Base Dataset Title",
            owner=self.owner,
            status=Dataset.Status.APPROVED,
            visibility=Dataset.Visibility.PUBLIC,
        )
        self.metadata = Metadata.objects.create(
            dataset=self.dataset,
            description="Initial Base Description",
            category=self.category,
            geographic_coverage="Addis Ababa",
            temporal_coverage="2024",
            collaborators_text="Collaborator A",
            related_resources="https://example.com/res1",
            citation_notes="Initial citation note",
        )
        kw, _ = Keyword.objects.get_or_create(word="InitialTag")
        self.metadata.keywords.set([kw])

        # Create two base files
        self.so1 = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key=f"objects/{self.dataset.id}/base1.csv",
            original_filename="base1.csv",
            file_type="csv",
            file_size=2048,
            checksum_sha256="1" * 64,
            verified_at=timezone.now(),
        )
        self.df1 = DatasetFile.objects.create(
            dataset=self.dataset,
            file_key=self.so1.storage_key,
            original_filename="base1.csv",
            file_type="csv",
            file_size=2048,
            checksum="1" * 64,
            stored_object=self.so1,
        )

        self.so2 = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key=f"objects/{self.dataset.id}/base2.csv",
            original_filename="base2.csv",
            file_type="csv",
            file_size=4096,
            checksum_sha256="2" * 64,
            verified_at=timezone.now(),
        )
        self.df2 = DatasetFile.objects.create(
            dataset=self.dataset,
            file_key=self.so2.storage_key,
            original_filename="base2.csv",
            file_type="csv",
            file_size=4096,
            checksum="2" * 64,
            stored_object=self.so2,
        )

        self.base_release = publish_initial_dataset(self.dataset, self.owner, require_verified=False)

    def test_metadata_comparison_returns_exact_modified_fields_and_no_unchanged_fields(self):
        """Only edited metadata fields should appear in metadata_diff. Unchanged fields must not."""
        proposal = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.owner,
            proposed_metadata={"description": "Updated Description For Proposal"},
            change_summary="Only description modified",
        )

        submit_proposal(proposal, self.owner)
        self.client.force_authenticate(self.reviewer)
        resp = self.client.get(f"/api/datasets/proposals/{proposal.id}/comparison/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.json()
        meta_diff = data["metadata_diff"]
        self.assertTrue(meta_diff["has_changes"])
        self.assertEqual(meta_diff["changed_count"], 1)

        items = meta_diff["items"]
        self.assertEqual(len(items), 1)
        self.assertEqual(items[0]["path"], "description")
        self.assertEqual(items[0]["change_type"], "modified")
        self.assertEqual(items[0]["previous"], "Initial Base Description")
        self.assertEqual(items[0]["proposed"], "Updated Description For Proposal")

    def test_file_comparison_returns_added_removed_replaced_unchanged_with_checksums(self):
        """File diff accurately distinguishes added, removed, replaced, and unchanged files."""
        # New object for replacement
        so_replaced = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key=f"objects/{self.dataset.id}/base1_v2.csv",
            original_filename="base1_v2.csv",
            file_type="csv",
            file_size=3000,
            checksum_sha256="3" * 64,
            verified_at=timezone.now(),
        )
        # New object for addition
        so_added = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key=f"objects/{self.dataset.id}/extra.csv",
            original_filename="extra.csv",
            file_type="csv",
            file_size=1000,
            checksum_sha256="4" * 64,
            verified_at=timezone.now(),
        )

        proposal = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.owner,
            proposed_metadata={},
            change_summary="File updates",
        )

        # Replace base1
        replace_proposal_file(proposal, self.df1.pk, so_replaced)
        # Add extra
        add_proposal_file(proposal, so_added, logical_file_id=uuid.uuid4())
        # Remove base2
        remove_proposal_file(proposal, self.df2.pk)

        submit_proposal(proposal, self.owner)
        self.client.force_authenticate(self.reviewer)
        resp = self.client.get(f"/api/datasets/proposals/{proposal.id}/comparison/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        file_diff = resp.json()["file_diff"]
        self.assertTrue(file_diff["has_changes"])

        # Check added
        self.assertEqual(len(file_diff["added"]), 1)
        self.assertEqual(file_diff["added"][0]["filename"], "extra.csv")
        self.assertEqual(file_diff["added"][0]["checksum_sha256"], "4" * 64)

        # Check removed
        self.assertEqual(len(file_diff["removed"]), 1)
        self.assertEqual(file_diff["removed"][0]["filename"], "base2.csv")
        self.assertEqual(file_diff["removed"][0]["checksum_sha256"], "2" * 64)

        # Check replaced
        self.assertEqual(len(file_diff["replaced"]), 1)
        rep = file_diff["replaced"][0]
        self.assertEqual(rep["base_filename"], "base1.csv")
        self.assertEqual(rep["target_filename"], "base1_v2.csv")
        self.assertEqual(rep["base_size"], 2048)
        self.assertEqual(rep["target_size"], 3000)
        self.assertEqual(rep["base_checksum"], "1" * 64)
        self.assertEqual(rep["target_checksum"], "3" * 64)

    def test_classification_reasons_and_semver_minimum_change_type(self):
        """Classification computes the minimum SemVer change type and lists human-readable reasons."""
        proposal = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.owner,
            proposed_metadata={"description": "Minor correction in description"},
            change_summary="Fixed typo in description",
            declared_change_type=ChangeType.PATCH,
        )

        submit_proposal(proposal, self.owner)
        self.client.force_authenticate(self.reviewer)
        resp = self.client.get(f"/api/datasets/proposals/{proposal.id}/comparison/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        classification = resp.json()["classification"]
        self.assertEqual(classification["minimum_change_type"], "patch")
        self.assertTrue(len(classification["reasons"]) > 0)
        self.assertIn("description", classification["reasons"][0].lower())
        self.assertIn("PATCH", classification["reasons"][0])

    def test_reviewer_can_fetch_comparison_before_voting(self):
        """A reviewer can access the full diff comparison endpoint before submitting a vote."""
        proposal = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.owner,
            proposed_metadata={"geographic_coverage": "Dire Dawa, Ethiopia"},
            change_summary="Coverage update",
        )

        submit_proposal(proposal, self.owner)
        self.client.force_authenticate(self.reviewer)
        resp = self.client.get(f"/api/datasets/proposals/{proposal.id}/comparison/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.json()
        self.assertIn("proposal_id", data)
        self.assertIn("metadata_diff", data)
        self.assertIn("file_diff", data)
        self.assertIn("classification", data)
        self.assertIn("release_notes", data)
        self.assertIn("change_summary", data)

    def test_unauthorized_user_cannot_view_proposal_comparison(self):
        """Users who are not submitter, dataset owner, or reviewers are denied access (403)."""
        proposal = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.owner,
            proposed_metadata={"description": "Secret edit"},
            change_summary="Secret",
        )

        self.client.force_authenticate(self.outsider)
        resp = self.client.get(f"/api/datasets/proposals/{proposal.id}/comparison/")
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_empty_comparison_handles_gracefully(self):
        """When a proposal has identical metadata and manifest to base, comparison does not crash."""
        proposal = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.owner,
            proposed_metadata={},
            change_summary="No changes",
        )

        self.client.force_authenticate(self.owner)
        resp = self.client.get(f"/api/datasets/proposals/{proposal.id}/comparison/")
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        data = resp.json()
        self.assertFalse(data["metadata_diff"]["has_changes"])
        self.assertFalse(data["file_diff"]["has_changes"])
        self.assertIn("reasons", data["classification"])
