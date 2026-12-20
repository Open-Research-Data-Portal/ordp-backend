import uuid
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.datasets.factories import make_user
from apps.datasets.models import (
    Dataset, DatasetFile, DatasetProposal, DatasetProposalVote,
    StoredObject, ChangeType
)
from apps.datasets.services.publication import (
    create_dataset_proposal, publish_initial_dataset
)
from apps.datasets.services.proposals import (
    submit_proposal, cancel_proposal
)
from apps.metadata.models import Category, Metadata, Keyword


class DraftPrivacyAndProposalsTests(APITestCase):
    def setUp(self):
        self.owner = make_user("propowner", "propowner@aastu.edu.et")
        self.researcher_a = make_user("researchera", "researchera@aastu.edu.et")
        self.researcher_b = make_user("researcherb", "researcherb@aastu.edu.et")
        self.reviewer = make_user("propreviewer", "propreviewer@aastu.edu.et", role="reviewer")

        self.category = Category.objects.create(name="Earth Sciences", status=Category.Status.APPROVED)
        self.dataset = Dataset.objects.create(
            title="Geological Survey Data",
            owner=self.owner,
            status=Dataset.Status.APPROVED,
            visibility=Dataset.Visibility.PUBLIC,
        )
        self.metadata = Metadata.objects.create(
            dataset=self.dataset,
            description="Base Geological Survey Description",
            category=self.category,
            geographic_coverage="East Africa",
        )
        kw, _ = Keyword.objects.get_or_create(word="Geology")
        self.metadata.keywords.set([kw])

        so = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key=f"objects/{self.dataset.id}/survey.csv",
            original_filename="survey.csv",
            file_type="csv",
            file_size=1024,
            checksum_sha256="a" * 64,
            verified_at=timezone.now(),
        )
        DatasetFile.objects.create(
            dataset=self.dataset,
            file_key=so.storage_key,
            original_filename="survey.csv",
            file_type="csv",
            file_size=1024,
            checksum="a" * 64,
            stored_object=so,
        )
        self.base_release = publish_initial_dataset(self.dataset, published_by=self.owner, require_verified=False)
        self.dataset.refresh_from_db()

    def test_multiple_users_can_create_independent_drafts(self):
        draft_a = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_a,
            change_summary="User A Draft Notes",
            proposed_metadata={"title": "Title by A"},
        )
        draft_b = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_b,
            change_summary="User B Draft Notes",
            proposed_metadata={"title": "Title by B"},
        )

        self.assertEqual(draft_a.status, DatasetProposal.Status.DRAFT)
        self.assertEqual(draft_b.status, DatasetProposal.Status.DRAFT)
        self.assertNotEqual(draft_a.pk, draft_b.pk)
        self.assertEqual(draft_a.submitted_by, self.researcher_a)
        self.assertEqual(draft_b.submitted_by, self.researcher_b)

    def test_draft_visibility_isolation_in_proposals_list(self):
        draft_a = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_a,
            change_summary="User A Private Draft",
        )
        draft_b = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_b,
            change_summary="User B Private Draft",
        )

        # 1. Researcher A only sees Draft A
        self.client.force_authenticate(user=self.researcher_a)
        res_a = self.client.get(f"/api/datasets/{self.dataset.id}/proposals/")
        self.assertEqual(res_a.status_code, status.HTTP_200_OK)
        ids_a = [item["id"] for item in res_a.data]
        self.assertIn(str(draft_a.pk), ids_a)
        self.assertNotIn(str(draft_b.pk), ids_a)

        # 2. Researcher B only sees Draft B
        self.client.force_authenticate(user=self.researcher_b)
        res_b = self.client.get(f"/api/datasets/{self.dataset.id}/proposals/")
        self.assertEqual(res_b.status_code, status.HTTP_200_OK)
        ids_b = [item["id"] for item in res_b.data]
        self.assertIn(str(draft_b.pk), ids_b)
        self.assertNotIn(str(draft_a.pk), ids_b)

        # 3. Dataset Owner sees NEITHER unsubmitted draft
        self.client.force_authenticate(user=self.owner)
        res_owner = self.client.get(f"/api/datasets/{self.dataset.id}/proposals/")
        self.assertEqual(res_owner.status_code, status.HTTP_200_OK)
        ids_owner = [item["id"] for item in res_owner.data]
        self.assertNotIn(str(draft_a.pk), ids_owner)
        self.assertNotIn(str(draft_b.pk), ids_owner)

        # 4. Reviewer sees NEITHER unsubmitted draft
        self.client.force_authenticate(user=self.reviewer)
        res_rev = self.client.get(f"/api/datasets/{self.dataset.id}/proposals/")
        self.assertEqual(res_rev.status_code, status.HTTP_200_OK)
        ids_rev = [item["id"] for item in res_rev.data]
        self.assertNotIn(str(draft_a.pk), ids_rev)
        self.assertNotIn(str(draft_b.pk), ids_rev)

    def test_direct_draft_access_denied_to_non_creators(self):
        draft_a = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_a,
            change_summary="User A Private Draft",
        )

        # Researcher B forbidden
        self.client.force_authenticate(user=self.researcher_b)
        res_detail = self.client.get(f"/api/datasets/proposals/{draft_a.pk}/")
        self.assertEqual(res_detail.status_code, status.HTTP_403_FORBIDDEN)
        res_diff = self.client.get(f"/api/datasets/proposals/{draft_a.pk}/comparison/")
        self.assertEqual(res_diff.status_code, status.HTTP_403_FORBIDDEN)

        # Reviewer forbidden
        self.client.force_authenticate(user=self.reviewer)
        res_detail_rev = self.client.get(f"/api/datasets/proposals/{draft_a.pk}/")
        self.assertEqual(res_detail_rev.status_code, status.HTTP_403_FORBIDDEN)
        res_diff_rev = self.client.get(f"/api/datasets/proposals/{draft_a.pk}/comparison/")
        self.assertEqual(res_diff_rev.status_code, status.HTTP_403_FORBIDDEN)

        # Owner forbidden
        self.client.force_authenticate(user=self.owner)
        res_detail_owner = self.client.get(f"/api/datasets/proposals/{draft_a.pk}/")
        self.assertEqual(res_detail_owner.status_code, status.HTTP_403_FORBIDDEN)

        # Researcher A allowed
        self.client.force_authenticate(user=self.researcher_a)
        res_detail_a = self.client.get(f"/api/datasets/proposals/{draft_a.pk}/")
        self.assertEqual(res_detail_a.status_code, status.HTTP_200_OK)
        res_diff_a = self.client.get(f"/api/datasets/proposals/{draft_a.pk}/comparison/")
        self.assertEqual(res_diff_a.status_code, status.HTTP_200_OK)

    def test_cannot_edit_cancel_or_submit_another_users_draft(self):
        draft_a = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_a,
            change_summary="User A Draft",
        )

        self.client.force_authenticate(user=self.researcher_b)
        # Edit attempt
        res_edit = self.client.patch(
            f"/api/datasets/proposals/{draft_a.pk}/edit/",
            {"change_summary": "Malicious edit"},
            format="json",
        )
        self.assertEqual(res_edit.status_code, status.HTTP_403_FORBIDDEN)

        # Cancel attempt
        res_cancel = self.client.post(
            f"/api/datasets/proposals/{draft_a.pk}/cancel/",
            {"reason": "Malicious cancel"},
            format="json",
        )
        self.assertEqual(res_cancel.status_code, status.HTTP_403_FORBIDDEN)

        # Submit attempt
        res_submit = self.client.post(f"/api/datasets/proposals/{draft_a.pk}/submit/")
        self.assertEqual(res_submit.status_code, status.HTTP_403_FORBIDDEN)

        # Owner cannot cancel researcher's unsubmitted draft
        self.client.force_authenticate(user=self.owner)
        res_owner_cancel = self.client.post(
            f"/api/datasets/proposals/{draft_a.pk}/cancel/",
            {"reason": "Owner cancelling unsubmitted draft"},
            format="json",
        )
        self.assertEqual(res_owner_cancel.status_code, status.HTTP_403_FORBIDDEN)

    def test_reopens_and_updates_own_draft(self):
        draft_1 = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_a,
            change_summary="Original draft summary",
            proposed_metadata={"description": "Original draft description"},
        )
        draft_2 = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_a,
            change_summary="Updated draft summary",
            proposed_metadata={"description": "Updated draft description"},
        )

        self.assertEqual(draft_1.pk, draft_2.pk)
        draft_1.refresh_from_db()
        self.assertEqual(draft_1.change_summary, "Updated draft summary")
        self.assertEqual(draft_1.proposed_metadata["description"], "Updated draft description")
        self.assertEqual(
            DatasetProposal.objects.filter(dataset=self.dataset, submitted_by=self.researcher_a).count(),
            1,
        )

    def test_cannot_submit_second_proposal_when_one_is_pending_review(self):
        draft_a = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_a,
            change_summary="User A Revision",
            proposed_metadata={"description": "Revision by A"},
        )
        draft_b = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_b,
            change_summary="User B Revision",
            proposed_metadata={"description": "Revision by B"},
        )

        # User A submits proposal
        self.client.force_authenticate(user=self.researcher_a)
        res_sub_a = self.client.post(f"/api/datasets/proposals/{draft_a.pk}/submit/")
        self.assertEqual(res_sub_a.status_code, status.HTTP_200_OK)
        draft_a.refresh_from_db()
        self.assertEqual(draft_a.status, DatasetProposal.Status.PENDING_REVIEW)

        # User B attempts to submit proposal while User A's is pending review
        self.client.force_authenticate(user=self.researcher_b)
        res_sub_b = self.client.post(f"/api/datasets/proposals/{draft_b.pk}/submit/")
        self.assertEqual(res_sub_b.status_code, status.HTTP_409_CONFLICT)
        self.assertIn("undergoing review", res_sub_b.data["detail"])
        # Ensure User A's private details are not leaked
        self.assertNotIn(str(draft_a.pk), res_sub_b.data["detail"])
        self.assertNotIn(self.researcher_a.username, res_sub_b.data["detail"])

        draft_b.refresh_from_db()
        self.assertEqual(draft_b.status, DatasetProposal.Status.DRAFT)

    def test_cancelled_or_rejected_proposal_unblocks_new_submission(self):
        draft_a = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_a,
            change_summary="User A Revision",
            proposed_metadata={"description": "Changed description by A"},
        )
        draft_b = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.researcher_b,
            change_summary="User B Revision",
            proposed_metadata={"description": "Changed description by B"},
        )

        submit_proposal(draft_a, self.researcher_a)
        draft_a.refresh_from_db()
        self.assertEqual(draft_a.status, DatasetProposal.Status.PENDING_REVIEW)

        # Cancel proposal A
        cancel_proposal(draft_a, self.researcher_a, "Author cancelled")
        draft_a.refresh_from_db()
        self.assertEqual(draft_a.status, DatasetProposal.Status.CANCELLED)

        # Now proposal B can be submitted
        self.client.force_authenticate(user=self.researcher_b)
        res_sub_b = self.client.post(f"/api/datasets/proposals/{draft_b.pk}/submit/")
        self.assertEqual(res_sub_b.status_code, status.HTTP_200_OK)
        draft_b.refresh_from_db()
        self.assertEqual(draft_b.status, DatasetProposal.Status.PENDING_REVIEW)
