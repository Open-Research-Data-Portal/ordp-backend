from rest_framework import status
from rest_framework.test import APITestCase

from apps.accounts.models import ActivityLog
from apps.datasets.factories import make_user
from apps.datasets.models import Dataset, Contributor
from apps.metadata.models import Category, Metadata


class VisibilityManagementTests(APITestCase):
    def setUp(self):
        self.owner = make_user("visowner", "visowner@aastu.edu.et")
        self.coauthor_editor = make_user("viscoeditor", "viscoeditor@aastu.edu.et")
        self.coauthor_viewer = make_user("viscoviewer", "viscoviewer@aastu.edu.et")
        self.outsider = make_user("visoutsider", "visoutsider@aastu.edu.et")

        self.category = Category.objects.create(name="VisCat", status=Category.Status.APPROVED)
        self.public_dataset = Dataset.objects.create(
            title="Public DS",
            owner=self.owner,
            visibility=Dataset.Visibility.PUBLIC,
            status=Dataset.Status.PUBLISHED,
        )
        Metadata.objects.create(dataset=self.public_dataset, description="desc", category=self.category)

        # Attach coauthors
        Contributor.objects.create(
            dataset=self.public_dataset,
            user=self.coauthor_editor,
            name="Coauthor Editor",
            contributor_type=Contributor.ContributorType.CO_AUTHOR,
            permission="edit",
        )
        Contributor.objects.create(
            dataset=self.public_dataset,
            user=self.coauthor_viewer,
            name="Coauthor Viewer",
            contributor_type=Contributor.ContributorType.CO_AUTHOR,
            permission="view",
        )

        self.private_dataset = Dataset.objects.create(
            title="Private DS",
            owner=self.owner,
            visibility=Dataset.Visibility.PRIVATE,
            status=Dataset.Status.PUBLISHED,
        )
        Metadata.objects.create(dataset=self.private_dataset, description="desc", category=self.category)
        Contributor.objects.create(
            dataset=self.private_dataset,
            user=self.coauthor_editor,
            name="Coauthor Editor",
            contributor_type=Contributor.ContributorType.CO_AUTHOR,
            permission="edit",
        )

    def test_unauthenticated_user_cannot_change_visibility(self):
        resp = self.client.post(
            f"/api/datasets/{self.public_dataset.id}/visibility/",
            {"visibility": "private", "reason": "Confidential data"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_401_UNAUTHORIZED)

    def test_outsider_cannot_change_visibility(self):
        self.client.force_authenticate(self.outsider)
        resp = self.client.post(
            f"/api/datasets/{self.public_dataset.id}/visibility/",
            {"visibility": "private", "reason": "Trying to make private"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_view_coauthor_cannot_change_visibility(self):
        self.client.force_authenticate(self.coauthor_viewer)
        resp = self.client.post(
            f"/api/datasets/{self.public_dataset.id}/visibility/",
            {"visibility": "restricted", "reason": "I only have view rights"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)

    def test_coauthor_editor_cannot_transition_public_to_private(self):
        # Public-to-Private transition requires owner authorization
        self.client.force_authenticate(self.coauthor_editor)
        resp = self.client.post(
            f"/api/datasets/{self.public_dataset.id}/visibility/",
            {"visibility": "private", "reason": "Coauthor attempting to hide public dataset"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_403_FORBIDDEN)
        self.assertIn("owner", resp.data["detail"].lower())

    def test_visibility_change_requires_reason(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.post(
            f"/api/datasets/{self.public_dataset.id}/visibility/",
            {"visibility": "private", "reason": ""},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)
        self.assertIn("reason is required", resp.data["detail"].lower())

    def test_invalid_visibility_value_is_rejected(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.post(
            f"/api/datasets/{self.public_dataset.id}/visibility/",
            {"visibility": "secret_classified", "reason": "Test invalid"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_setting_same_visibility_is_rejected(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.post(
            f"/api/datasets/{self.public_dataset.id}/visibility/",
            {"visibility": "public", "reason": "Already public"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_400_BAD_REQUEST)

    def test_owner_valid_visibility_change_updates_dataset_and_creates_audit_record(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.post(
            f"/api/datasets/{self.public_dataset.id}/visibility/",
            {"visibility": "restricted", "reason": "Contains sensitive institutional research data"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)
        self.assertEqual(resp.data["visibility"], "restricted")

        self.public_dataset.refresh_from_db()
        self.assertEqual(self.public_dataset.visibility, Dataset.Visibility.RESTRICTED)

        # Check audit activity log
        log_entry = ActivityLog.objects.filter(
            action="dataset_visibility_changed",
            target_object=f"Dataset:{self.public_dataset.id}",
        ).first()
        self.assertIsNotNone(log_entry)
        self.assertEqual(log_entry.extra["from_visibility"], "public")
        self.assertEqual(log_entry.extra["to_visibility"], "restricted")
        self.assertEqual(log_entry.extra["reason"], "Contains sensitive institutional research data")

    def test_coauthor_editor_can_transition_private_to_restricted(self):
        self.client.force_authenticate(self.coauthor_editor)
        resp = self.client.post(
            f"/api/datasets/{self.private_dataset.id}/visibility/",
            {"visibility": "restricted", "reason": "Moving private draft to restricted for institutional review"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        self.private_dataset.refresh_from_db()
        self.assertEqual(self.private_dataset.visibility, Dataset.Visibility.RESTRICTED)
