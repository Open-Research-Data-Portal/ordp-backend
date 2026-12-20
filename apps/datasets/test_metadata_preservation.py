import uuid
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APITestCase

from apps.datasets.factories import make_user
from apps.datasets.models import (
    Dataset, DatasetFile, DatasetProposal, DatasetRelease,
    DatasetReleaseFile, StoredObject
)
from apps.datasets.services.publication import (
    create_dataset_proposal, materialize_proposed_metadata, publish_initial_dataset
)
from apps.datasets.services.snapshots import generate_metadata_snapshot
from apps.metadata.models import Category, Metadata, Keyword


class MetadataPreservationTests(APITestCase):
    def setUp(self):
        self.owner = make_user("metaowner", "metaowner@aastu.edu.et")
        self.category = Category.objects.create(name="Computer Science", status=Category.Status.APPROVED)
        self.dataset = Dataset.objects.create(
            title="Original Dataset Title",
            owner=self.owner,
            status=Dataset.Status.DRAFT,
            visibility=Dataset.Visibility.PUBLIC,
        )
        self.metadata = Metadata.objects.create(
            dataset=self.dataset,
            description="Original Description that should be preserved.",
            category=self.category,
            geographic_coverage="Addis Ababa, Ethiopia",
            temporal_coverage="2020-2024",
            collaborators_text="Original Collaborator",
            related_resources="https://example.org/resource1",
            citation_notes="Original Citation Notes",
            has_header=True,
            has_missing_values=False,
            instances_represent="Original Instances",
            collection_method="Original Collection Method",
            recommended_data_splits="80/20",
            sensitive_data_disclosure="None",
            data_preprocessing="Cleaned and normalized",
        )
        kw1, _ = Keyword.objects.get_or_create(word="OriginalTag1")
        kw2, _ = Keyword.objects.get_or_create(word="OriginalTag2")
        self.metadata.keywords.set([kw1, kw2])

    def test_updating_only_title_preserves_description_and_all_metadata(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.patch(
            f"/api/datasets/{self.dataset.id}/update/",
            {"title": "Updated Title Only"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        self.dataset.refresh_from_db()
        self.metadata.refresh_from_db()

        # Title changed
        self.assertEqual(self.dataset.title, "Updated Title Only")
        # All other metadata strictly preserved
        self.assertEqual(self.metadata.description, "Original Description that should be preserved.")
        self.assertEqual(self.metadata.category, self.category)
        self.assertEqual(self.metadata.geographic_coverage, "Addis Ababa, Ethiopia")
        self.assertEqual(self.metadata.temporal_coverage, "2020-2024")
        self.assertEqual(self.metadata.collaborators_text, "Original Collaborator")
        self.assertEqual(self.metadata.related_resources, "https://example.org/resource1")
        self.assertEqual(self.metadata.citation_notes, "Original Citation Notes")
        self.assertEqual(self.metadata.has_header, True)
        self.assertEqual(self.metadata.has_missing_values, False)
        self.assertEqual(self.metadata.instances_represent, "Original Instances")
        self.assertEqual(self.metadata.collection_method, "Original Collection Method")
        self.assertEqual(self.metadata.recommended_data_splits, "80/20")
        self.assertEqual(self.metadata.sensitive_data_disclosure, "None")
        self.assertEqual(self.metadata.data_preprocessing, "Cleaned and normalized")
        self.assertEqual(set(self.metadata.keywords.values_list("word", flat=True)), {"OriginalTag1", "OriginalTag2"})

    def test_updating_only_description_preserves_title_and_all_metadata(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.patch(
            f"/api/datasets/{self.dataset.id}/update/",
            {"description": "Newly Updated Description Only"},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        self.dataset.refresh_from_db()
        self.metadata.refresh_from_db()

        # Title preserved
        self.assertEqual(self.dataset.title, "Original Dataset Title")
        # Description changed
        self.assertEqual(self.metadata.description, "Newly Updated Description Only")
        # Everything else preserved
        self.assertEqual(self.metadata.category, self.category)
        self.assertEqual(self.metadata.geographic_coverage, "Addis Ababa, Ethiopia")
        self.assertEqual(self.metadata.citation_notes, "Original Citation Notes")
        self.assertEqual(set(self.metadata.keywords.values_list("word", flat=True)), {"OriginalTag1", "OriginalTag2"})

    def test_updating_only_keywords_preserves_title_and_description(self):
        self.client.force_authenticate(self.owner)
        resp = self.client.patch(
            f"/api/datasets/{self.dataset.id}/update/",
            {"keywords": ["NewTagA", "NewTagB"]},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        self.dataset.refresh_from_db()
        self.metadata.refresh_from_db()

        self.assertEqual(self.dataset.title, "Original Dataset Title")
        self.assertEqual(self.metadata.description, "Original Description that should be preserved.")
        self.assertEqual(set(self.metadata.keywords.values_list("word", flat=True)), {"NewTagA", "NewTagB"})

    def test_intentionally_cleared_field_is_distinguishable_from_omitted_field(self):
        self.client.force_authenticate(self.owner)
        # Clear citation_notes intentionally by sending empty string
        resp = self.client.patch(
            f"/api/datasets/{self.dataset.id}/update/",
            {"citation_notes": ""},
            format="json",
        )
        self.assertEqual(resp.status_code, status.HTTP_200_OK)

        self.metadata.refresh_from_db()
        # citation_notes cleared
        self.assertEqual(self.metadata.citation_notes, "")
        # Other fields were omitted, so they were NOT cleared
        self.assertEqual(self.metadata.description, "Original Description that should be preserved.")
        self.assertEqual(self.metadata.geographic_coverage, "Addis Ababa, Ethiopia")


class ProposalCreationBasePreservationTests(APITestCase):
    def setUp(self):
        self.owner = make_user("propowner", "propowner@aastu.edu.et")
        self.category = Category.objects.create(name="Physics", status=Category.Status.APPROVED)
        self.dataset = Dataset.objects.create(
            title="Published Base Dataset",
            owner=self.owner,
            status=Dataset.Status.PUBLISHED,
            visibility=Dataset.Visibility.PUBLIC,
        )
        self.metadata = Metadata.objects.create(
            dataset=self.dataset,
            description="Base Published Description",
            category=self.category,
            geographic_coverage="National",
            collaborators_text="Dr. Alice",
            related_resources="https://doi.org/10.1234/test",
            citation_notes="Base notes",
        )
        kw, _ = Keyword.objects.get_or_create(word="Quantum")
        self.metadata.keywords.set([kw])

        # Create stored object and dataset file
        self.so = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key=f"objects/{self.dataset.id}/file.csv",
            original_filename="file.csv",
            file_type="csv",
            file_size=1024,
            checksum_sha256="b" * 64,
            verified_at=timezone.now(),
        )
        self.ds_file = DatasetFile.objects.create(
            dataset=self.dataset,
            file_key=self.so.storage_key,
            original_filename="file.csv",
            file_type="csv",
            file_size=1024,
            checksum="b" * 64,
            stored_object=self.so,
        )

        # Publish initial dataset release
        self.base_release = publish_initial_dataset(self.dataset, self.owner, require_verified=False)

    def test_create_proposal_preserves_complete_base_metadata_and_manifest(self):
        # Create a proposal where only the description is proposed to change
        proposal = create_dataset_proposal(
            dataset=self.dataset,
            base_release=self.base_release,
            submitted_by=self.owner,
            proposed_metadata={"description": "Proposed New Description"},
            change_summary="Updating description",
        )

        # The base file manifest was fully copied into the proposal
        self.assertEqual(proposal.files.count(), 1)
        prop_file = proposal.files.first()
        self.assertEqual(prop_file.stored_object, self.so)

        # When materialized, unchanged fields from base_release.metadata_snapshot remain intact
        materialized = materialize_proposed_metadata(
            self.base_release.metadata_snapshot,
            proposal.proposed_metadata
        )

        # Proposed field updated
        self.assertEqual(materialized["description"], "Proposed New Description")
        # All unchanged fields preserved from base release
        self.assertEqual(materialized["title"], self.base_release.metadata_snapshot["title"])
        self.assertEqual(materialized["keywords"], self.base_release.metadata_snapshot["keywords"])
        self.assertEqual(materialized["category"], self.base_release.metadata_snapshot["category"])
        self.assertEqual(materialized["coverage"], self.base_release.metadata_snapshot["coverage"])
        self.assertEqual(materialized["citation"], self.base_release.metadata_snapshot["citation"])
        self.assertEqual(materialized["resources"], self.base_release.metadata_snapshot["resources"])
