import uuid
from django.test import override_settings
from django.utils import timezone
from unittest.mock import patch
from rest_framework import status
from rest_framework.test import APITestCase

from apps.datasets.factories import make_user
from apps.datasets.serializers import DatasetSerializer
from apps.datasets.models import (
    Dataset, DatasetFile, DatasetRelease, DatasetReleaseFile, StoredObject,
    ContributorAttribution, ResourceIdentifier, DatasetProposal, DatasetProposalFile,
    DOIRegistrationAttempt,
)
from apps.metadata.models import Category, Metadata
from apps.datasets.services.storage import StorageVerificationError


class V2ReleaseAndMetadataAuditAPITests(APITestCase):
    def setUp(self):
        self.owner = make_user("v2-api-owner", "v2-api-owner@aastu.edu.et")
        self.dataset = Dataset.objects.create(
            title="V2 API dataset", owner=self.owner,
            status=Dataset.Status.PUBLISHED,
        )
        category = Category.objects.create(name="V2 API category")
        self.metadata = Metadata.objects.create(
            dataset=self.dataset, description="Before", category=category
        )
        self.object = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key=f"objects/{self.dataset.pk}/{uuid.uuid4()}/api.csv",
            original_filename="api.csv", file_type="csv", file_size=3,
            checksum_sha256="a" * 64,
        )
        self.file = DatasetFile.objects.create(
            dataset=self.dataset, file_key=self.object.storage_key,
            original_filename="api.csv", file_type="csv", file_size=3,
            checksum="a" * 64, stored_object=self.object,
        )
        self.release = DatasetRelease.objects.create(
            dataset=self.dataset, major=1, minor=0, patch=0,
            metadata_snapshot={
                "schema_version": 1, "title": self.dataset.title,
                "description": "Published snapshot description", "category": {"id": str(category.pk), "name": category.name, "description": ""},
                "creator": {"name": "V2 Api Owner", "affiliation": "AASTU"},
                "contributors": [], "keywords": [], "languages": [], "characteristics": [],
                "coverage": {"geographic": "", "temporal": ""},
                "methodology": {}, "citation": {}, "resources": {"related_resources": ""},
            },
        )
        DatasetReleaseFile.objects.create(
            release=self.release, stored_object=self.object,
            logical_file_id=self.file.pk,
        )
        self.release.status = DatasetRelease.Status.PUBLISHED
        self.release.save(update_fields=["status"])
        self.dataset.published_release = self.release
        self.dataset.save(update_fields=["published_release"])
        self.client.force_authenticate(self.owner)

    def test_safe_metadata_correction_creates_before_after_audit(self):
        response = self.client.patch(
            f"/api/datasets/{self.dataset.pk}/update/",
            {"description": "Corrected description"}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        audit = self.dataset.metadata_edit_audits.get()
        self.assertEqual(audit.before_snapshot["description"], "Published snapshot description")
        self.assertEqual(audit.after_snapshot["description"], "Corrected description")
        self.assertEqual(DatasetSerializer(self.dataset).data["description"], "Corrected description")

    def test_title_change_requires_a_new_release_proposal(self):
        response = self.client.patch(
            f"/api/datasets/{self.dataset.pk}/update/",
            {"title": "Changed title"}, format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.title, "V2 API dataset")

    def test_dataset_serializer_reads_current_v2_metadata_from_release_snapshot(self):
        data = DatasetSerializer(self.dataset).data
        self.assertEqual(data["description"], "Published snapshot description")
        self.assertEqual(data["version"], "1.0.0")
        self.assertEqual(data["metadata"]["description"], "Published snapshot description")

    def test_release_history_exposes_v2_release(self):
        response = self.client.get(f"/api/datasets/{self.dataset.pk}/releases/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data[0]["version"], "1.0.0")

    def test_release_history_exposes_release_specific_contributor_attributions(self):
        ContributorAttribution.objects.create(
            dataset=self.dataset,
            release=self.release,
            user=self.owner,
            name="V2 API Owner",
            affiliation="AASTU",
            contribution_description="Prepared the published revision.",
        )

        response = self.client.get(f"/api/datasets/{self.dataset.pk}/releases/")

        self.assertEqual(response.status_code, status.HTTP_200_OK)
        attribution = response.data[0]["attributions"][0]
        self.assertEqual(attribution["name"], "V2 API Owner")
        self.assertEqual(attribution["affiliation"], "AASTU")
        self.assertEqual(
            attribution["contribution_description"],
            "Prepared the published revision.",
        )
        self.assertNotIn("user", attribution)

    def test_existing_versions_endpoint_returns_v2_releases(self):
        response = self.client.get(f"/api/datasets/{self.dataset.pk}/versions/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data[0]["version"], "1.0.0")

    @override_settings(ORDP_DATACITE_PUBLISHER="Open Research Data Platform")
    def test_pid_metadata_preview_is_provider_independent_and_does_not_forge_doi(self):
        from apps.datasets.models import ResourceIdentifier
        identifier = ResourceIdentifier.objects.create(
            dataset=self.dataset,
            role=ResourceIdentifier.Role.CONCEPT,
            landing_page_url=f"https://example.test/datasets/{self.dataset.pk}",
            registration_status=ResourceIdentifier.RegistrationStatus.PENDING,
        )
        response = self.client.get(
            f"/api/datasets/{self.dataset.pk}/identifiers/{identifier.pk}/datacite-metadata/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertTrue(response.data["ready"])
        self.assertEqual(response.data["attributes"]["version"], "1.0.0")
        self.assertNotIn("doi", response.data["attributes"])

    @override_settings(ORDP_DATACITE_PUBLISHER="Open Research Data Platform")
    def test_datacite_preview_maps_registered_relationships_to_canonical_types(self):
        from apps.datasets.models import (
            DOIRegistrationAttempt, ResourceIdentifier, ResourceRelationship,
        )
        concept = ResourceIdentifier.objects.create(
            dataset=self.dataset, role=ResourceIdentifier.Role.CONCEPT,
            landing_page_url=f"https://example.test/datasets/{self.dataset.pk}",
        )
        version = ResourceIdentifier.objects.create(
            release=self.release, role=ResourceIdentifier.Role.VERSION,
        )
        attempt = DOIRegistrationAttempt.objects.create(identifier=version, attempt_number=1)
        attempt.status = DOIRegistrationAttempt.Status.SUCCEEDED
        attempt.save(update_fields=["status"])
        version.identifier_value = "10.5555/registered-version"
        version.registration_status = ResourceIdentifier.RegistrationStatus.REGISTERED
        version.registered_at = timezone.now()
        version.save(update_fields=["identifier_value", "registration_status", "registered_at", "updated_at"])
        ResourceRelationship.objects.create(
            subject_identifier=concept, related_identifier=version,
            relationship_type=ResourceRelationship.Type.HAS_VERSION,
        )
        response = self.client.get(
            f"/api/datasets/{self.dataset.pk}/identifiers/{concept.pk}/datacite-metadata/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["attributes"]["relatedIdentifiers"][0]["relationType"],
            "HasVersion",
        )
        self.assertEqual(
            response.data["attributes"]["relatedIdentifiers"][0]["relatedIdentifier"],
            "10.5555/registered-version",
        )

    def test_release_detail_exposes_datacite_identifier_relationships(self):
        from apps.datasets.models import ResourceIdentifier, ResourceRelationship
        concept = ResourceIdentifier.objects.create(
            dataset=self.dataset, role=ResourceIdentifier.Role.CONCEPT,
            registration_status=ResourceIdentifier.RegistrationStatus.PENDING,
        )
        version = ResourceIdentifier.objects.create(
            release=self.release, role=ResourceIdentifier.Role.VERSION,
            registration_status=ResourceIdentifier.RegistrationStatus.PENDING,
        )
        ResourceRelationship.objects.create(
            subject_identifier=concept, related_identifier=version,
            relationship_type=ResourceRelationship.Type.HAS_VERSION,
        )
        response = self.client.get(
            f"/api/datasets/{self.dataset.pk}/releases/{self.release.pk}/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(
            response.data["identifier_relationships"][0]["relationship_type"],
            "hasVersion",
        )


class DatasetIdentifierVisibilityAPITests(APITestCase):
    def setUp(self):
        from apps.datasets.models import ResourceIdentifier
        self.owner = make_user("identifier-owner", "identifier-owner@aastu.edu.et")
        self.other = make_user("identifier-outsider", "identifier-outsider@aastu.edu.et")
        self.dataset = Dataset.objects.create(
            title="Restricted identifier dataset", owner=self.owner,
            status=Dataset.Status.PUBLISHED,
            visibility=Dataset.Visibility.RESTRICTED,
        )
        ResourceIdentifier.objects.create(
            dataset=self.dataset,
            scheme="doi",
            role=ResourceIdentifier.Role.CONCEPT,
            provider="unconfigured",
            registration_status=ResourceIdentifier.RegistrationStatus.NOT_REQUESTED,
        )

    def test_unauthorized_user_cannot_read_restricted_identifiers(self):
        self.client.force_authenticate(self.other)
        response = self.client.get(f"/api/datasets/{self.dataset.pk}/identifiers/")
        self.assertEqual(response.status_code, 404)
        self.assertNotIn("identifier_value", str(response.data))

    def test_owner_can_read_restricted_identifiers(self):
        self.client.force_authenticate(self.owner)
        response = self.client.get(f"/api/datasets/{self.dataset.pk}/identifiers/")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(len(response.data), 1)

    def test_coowner_can_read_restricted_identifiers(self):
        from apps.datasets.models import Contributor
        coowner = make_user("identifier-coowner", "identifier-coowner@aastu.edu.et")
        Contributor.objects.create(
            dataset=self.dataset, user=coowner,
            contributor_type=Contributor.ContributorType.OWNER,
        )
        self.client.force_authenticate(coowner)
        response = self.client.get(f"/api/datasets/{self.dataset.pk}/identifiers/")
        self.assertEqual(response.status_code, 200)

    def test_authorized_share_collaborator_can_read_restricted_identifiers(self):
        from apps.access_control.models import UserPermissionGrant
        collaborator = make_user("identifier-shared", "identifier-shared@aastu.edu.et")
        UserPermissionGrant.objects.create(
            user=collaborator,
            permission_id="dataset.view",
            resource_type="dataset",
            resource_id=self.dataset.id,
            granted_by=self.owner,
        )
        self.client.force_authenticate(collaborator)
        response = self.client.get(f"/api/datasets/{self.dataset.pk}/identifiers/")
        self.assertEqual(response.status_code, 200)

    def test_private_identifier_access_matches_private_version_access(self):
        self.dataset.visibility = Dataset.Visibility.PRIVATE
        self.dataset.save(update_fields=["visibility"])
        self.client.force_authenticate(self.other)
        denied = self.client.get(f"/api/datasets/{self.dataset.pk}/identifiers/")
        self.assertEqual(denied.status_code, 404)
        self.client.force_authenticate(self.owner)
        allowed = self.client.get(f"/api/datasets/{self.dataset.pk}/identifiers/")
        self.assertEqual(allowed.status_code, 200)


class ReleaseFileDownloadAPITests(APITestCase):
    def setUp(self):
        self.owner = make_user("release-download-owner", "release-download-owner@aastu.edu.et")
        self.other = make_user("release-download-outsider", "release-download-outsider@aastu.edu.et")
        self.dataset = Dataset.objects.create(
            title="Release download dataset", owner=self.owner,
            status=Dataset.Status.PUBLISHED,
        )
        self.object = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key=f"objects/{self.dataset.pk}/{uuid.uuid4()}/release.csv",
            original_filename="release.csv", file_type="csv", file_size=3,
            checksum_sha256="a" * 64,
        )
        self.release = DatasetRelease.objects.create(
            dataset=self.dataset, major=1, minor=0, patch=0,
            metadata_snapshot={"schema_version": 1},
        )
        self.logical_file_id = uuid.uuid4()
        DatasetReleaseFile.objects.create(
            release=self.release, stored_object=self.object,
            logical_file_id=self.logical_file_id,
        )
        self.release.status = DatasetRelease.Status.PUBLISHED
        self.release.save(update_fields=["status"])

    @patch("apps.datasets.services.file_integrity.open_verified_object_for_download")
    def test_release_file_download_uses_selected_release_manifest(self, _open_verified):
        from io import BytesIO
        _open_verified.return_value = BytesIO(b"abc")
        self.client.force_authenticate(self.owner)
        response = self.client.get(
            f"/api/datasets/{self.dataset.pk}/releases/{self.release.pk}/files/{self.logical_file_id}/download/"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(b"".join(response.streaming_content), b"abc")
        self.assertIn("release.csv", response["Content-Disposition"])
        _open_verified.assert_called_once_with(self.object)

    def test_release_file_download_does_not_disclose_restricted_files(self):
        self.dataset.visibility = Dataset.Visibility.RESTRICTED
        self.dataset.save(update_fields=["visibility"])
        self.client.force_authenticate(self.other)
        response = self.client.get(
            f"/api/datasets/{self.dataset.pk}/releases/{self.release.pk}/files/{self.logical_file_id}/download/"
        )
        self.assertEqual(response.status_code, 404)

    def test_release_file_download_rejects_file_not_in_selected_release(self):
        self.client.force_authenticate(self.owner)
        response = self.client.get(
            f"/api/datasets/{self.dataset.pk}/releases/{self.release.pk}/files/{uuid.uuid4()}/download/"
        )
        self.assertEqual(response.status_code, 404)

    @patch(
        "apps.datasets.services.file_integrity.open_verified_object_for_download",
        side_effect=StorageVerificationError("checksum mismatch"),
    )
    def test_release_file_download_returns_unavailable_for_corrupt_object(self, _open_verified):
        self.client.force_authenticate(self.owner)
        response = self.client.get(
            f"/api/datasets/{self.dataset.pk}/releases/{self.release.pk}/files/{self.logical_file_id}/download/"
        )
        self.assertEqual(response.status_code, 503)


class V2ComparisonAndWithdrawalAPITests(APITestCase):
    def setUp(self):
        self.owner = make_user("compare-owner", "compare-owner@aastu.edu.et")
        self.reviewer = make_user("compare-reviewer", "compare-reviewer@aastu.edu.et", role="reviewer")
        self.admin = make_user("compare-admin", "compare-admin@aastu.edu.et", role="admin")
        self.outsider = make_user("compare-outsider", "compare-outsider@aastu.edu.et")
        self.dataset = Dataset.objects.create(
            title="Comparison dataset", owner=self.owner,
            status=Dataset.Status.PUBLISHED,
            visibility=Dataset.Visibility.PUBLIC,
        )
        self.obj1 = StoredObject.objects.create(
            dataset=self.dataset, storage_key=f"objects/{self.dataset.pk}/{uuid.uuid4()}/file1.csv",
            original_filename="file1.csv", file_type="csv", file_size=100, checksum_sha256="1" * 64,
        )
        self.logical_id1 = uuid.uuid4()
        self.release_1 = DatasetRelease.objects.create(
            dataset=self.dataset, major=1, minor=0, patch=0,
            metadata_snapshot={
                "schema_version": 1, "title": self.dataset.title,
                "description": "Initial release description", "keywords": ["first"],
                "creator": {"name": "Compare Owner", "affiliation": "AASTU"},
            },
        )
        DatasetReleaseFile.objects.create(
            release=self.release_1, stored_object=self.obj1, logical_file_id=self.logical_id1,
        )
        self.release_1.status = DatasetRelease.Status.PUBLISHED
        self.release_1.save(update_fields=["status"])
        self.dataset.published_release = self.release_1
        self.dataset.save(update_fields=["published_release"])

        self.obj2 = StoredObject.objects.create(
            dataset=self.dataset, storage_key=f"objects/{self.dataset.pk}/{uuid.uuid4()}/file2.csv",
            original_filename="file2.csv", file_type="csv", file_size=200, checksum_sha256="2" * 64,
        )
        self.logical_id2 = uuid.uuid4()

    def test_dataset_serializer_doi_only_returns_registered_doi(self):
        # 1. Unregistered (pending) DOI -> serializer returns None (never Concept PID or unregistered DOI)
        ri = ResourceIdentifier.objects.create(
            dataset=self.dataset, scheme=ResourceIdentifier.Scheme.DOI,
            role=ResourceIdentifier.Role.CONCEPT,
            registration_status=ResourceIdentifier.RegistrationStatus.PENDING,
        )
        data = DatasetSerializer(self.dataset).data
        self.assertIsNone(data["doi"])

        # 2. Registered DOI -> serializer returns the registered DOI value
        DOIRegistrationAttempt.objects.create(
            identifier=ri, attempt_number=1, status=DOIRegistrationAttempt.Status.SUCCEEDED,
        )
        ri.identifier_value = "10.1234/concept.1"
        ri.registered_at = timezone.now()
        ri.registration_status = ResourceIdentifier.RegistrationStatus.REGISTERED
        ri.save()
        data_reg = DatasetSerializer(self.dataset).data
        self.assertEqual(data_reg["doi"], "10.1234/concept.1")

    def test_proposal_comparison_endpoint(self):
        proposal = DatasetProposal.objects.create(
            dataset=self.dataset, base_release=self.release_1,
            submitted_by=self.owner, status=DatasetProposal.Status.DRAFT,
            declared_change_type="minor", change_summary="Added file2 and updated keywords",
            proposed_metadata={"keywords": ["first", "second"]},
        )
        DatasetProposalFile.objects.create(proposal=proposal, stored_object=self.obj1, logical_file_id=self.logical_id1)
        DatasetProposalFile.objects.create(proposal=proposal, stored_object=self.obj2, logical_file_id=self.logical_id2)

        self.client.force_authenticate(self.owner)
        response = self.client.get(f"/api/datasets/proposals/{proposal.pk}/comparison/")
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data
        self.assertEqual(data["proposal_id"], str(proposal.pk))
        self.assertEqual(data["base_release_version"], "1.0.0")
        self.assertEqual(data["classification"]["minimum_change_type"], "minor")

        # Verify metadata diff
        meta_items = data["metadata_diff"]["items"]
        paths = [item["path"] for item in meta_items]
        self.assertIn("keywords", paths)
        kw_item = next(item for item in meta_items if item["path"] == "keywords")
        self.assertEqual(kw_item["previous"], ["first"])
        self.assertEqual(kw_item["proposed"], ["first", "second"])
        self.assertEqual(kw_item["change_type"], "modified")

        # Verify file diff
        self.assertEqual(len(data["file_diff"]["added"]), 1)
        self.assertEqual(data["file_diff"]["added"][0]["logical_file_id"], str(self.logical_id2))
        self.assertEqual(len(data["file_diff"]["unchanged"]), 1)
        self.assertEqual(data["file_diff"]["unchanged"][0]["logical_file_id"], str(self.logical_id1))

    def test_proposal_comparison_requires_permission(self):
        proposal = DatasetProposal.objects.create(
            dataset=self.dataset, base_release=self.release_1,
            submitted_by=self.owner, status=DatasetProposal.Status.DRAFT,
        )
        self.client.force_authenticate(self.outsider)
        response = self.client.get(f"/api/datasets/proposals/{proposal.pk}/comparison/")
        self.assertEqual(response.status_code, status.HTTP_403_FORBIDDEN)

        # Reviewer cannot see private unsubmitted drafts
        self.client.force_authenticate(self.reviewer)
        response_reviewer_draft = self.client.get(f"/api/datasets/proposals/{proposal.pk}/comparison/")
        self.assertEqual(response_reviewer_draft.status_code, status.HTTP_403_FORBIDDEN)

        # Once submitted, reviewer can inspect the proposal comparison
        from apps.datasets.services.proposals import submit_proposal
        submit_proposal(proposal, submitted_by=self.owner)
        response_reviewer = self.client.get(f"/api/datasets/proposals/{proposal.pk}/comparison/")
        self.assertEqual(response_reviewer.status_code, status.HTTP_200_OK)

    def test_release_compare_endpoint(self):
        release_2 = DatasetRelease.objects.create(
            dataset=self.dataset, major=1, minor=1, patch=0,
            metadata_snapshot={
                "schema_version": 1, "title": self.dataset.title,
                "description": "Updated v1.1.0 description", "keywords": ["first", "second"],
            },
        )
        DatasetReleaseFile.objects.create(
            release=release_2, stored_object=self.obj1, logical_file_id=self.logical_id1,
        )
        DatasetReleaseFile.objects.create(
            release=release_2, stored_object=self.obj2, logical_file_id=self.logical_id2,
        )
        release_2.status = DatasetRelease.Status.PUBLISHED
        release_2.save(update_fields=["status"])

        response = self.client.get(
            f"/api/datasets/{self.dataset.pk}/releases/compare/?base={self.release_1.pk}&target={release_2.pk}"
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        data = response.data
        self.assertEqual(data["base_release"]["version"], "1.0.0")
        self.assertEqual(data["target_release"]["version"], "1.1.0")
        self.assertEqual(len(data["file_diff"]["added"]), 1)
        self.assertEqual(data["file_diff"]["added"][0]["logical_file_id"], str(self.logical_id2))

    def test_withdraw_release_endpoint(self):
        self.client.force_authenticate(self.owner)
        response = self.client.post(
            f"/api/datasets/{self.dataset.pk}/releases/{self.release_1.pk}/withdraw/",
            {"reason": "Critical methodology defect discovered"},
            format="json",
        )
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        self.assertEqual(response.data["status"], "withdrawn")
        self.assertEqual(response.data["withdrawal_reason"], "Critical methodology defect discovered")

        self.release_1.refresh_from_db()
        self.assertEqual(self.release_1.status, DatasetRelease.Status.WITHDRAWN)
        self.dataset.refresh_from_db()
        self.assertEqual(self.dataset.status, Dataset.Status.WITHDRAWN)
        self.assertIsNone(self.dataset.published_release)

        # Second withdrawal fails with 409 Conflict
        response2 = self.client.post(
            f"/api/datasets/{self.dataset.pk}/releases/{self.release_1.pk}/withdraw/",
            {"reason": "Duplicate attempt"},
            format="json",
        )
        self.assertEqual(response2.status_code, status.HTTP_409_CONFLICT)

    def test_withdraw_release_requires_reason_and_permission(self):
        # Empty reason returns 400
        self.client.force_authenticate(self.owner)
        response_empty = self.client.post(
            f"/api/datasets/{self.dataset.pk}/releases/{self.release_1.pk}/withdraw/",
            {"reason": ""}, format="json",
        )
        self.assertEqual(response_empty.status_code, status.HTTP_400_BAD_REQUEST)

        # Outsider returns 403
        self.client.force_authenticate(self.outsider)
        response_outsider = self.client.post(
            f"/api/datasets/{self.dataset.pk}/releases/{self.release_1.pk}/withdraw/",
            {"reason": "Unauthorized"}, format="json",
        )
        self.assertEqual(response_outsider.status_code, status.HTTP_403_FORBIDDEN)

    def test_group_a_classification_matrix(self):
        from apps.datasets.services.change_classification import classify_proposal

        # 1. Affiliation correction -> PATCH
        p_affil = DatasetProposal.objects.create(
            dataset=self.dataset, base_release=self.release_1,
            submitted_by=self.owner, status=DatasetProposal.Status.DRAFT,
            proposed_metadata={"creator.affiliation": "AASTU Department of Software Engineering"},
        )
        DatasetProposalFile.objects.create(proposal=p_affil, stored_object=self.obj1, logical_file_id=self.logical_id1)
        self.assertEqual(classify_proposal(p_affil).minimum_change_type, "patch")
        p_affil.delete()

        # 2. Adding a contributor -> MINOR
        p_add_contrib = DatasetProposal.objects.create(
            dataset=self.dataset, base_release=self.release_1,
            submitted_by=self.owner, status=DatasetProposal.Status.DRAFT,
            proposed_metadata={
                "contributors": [
                    {"name": "Original Author", "order": 1, "contributor_type": "owner", "affiliation": "AASTU"},
                    {"name": "New Contributor", "order": 2, "contributor_type": "contributor", "affiliation": "AASTU"},
                ]
            },
        )
        DatasetProposalFile.objects.create(proposal=p_add_contrib, stored_object=self.obj1, logical_file_id=self.logical_id1)
        self.assertEqual(classify_proposal(p_add_contrib).minimum_change_type, "minor")
        p_add_contrib.delete()

        # 3. Adding a funding/grant -> MINOR
        p_funding_add = DatasetProposal.objects.create(
            dataset=self.dataset, base_release=self.release_1,
            submitted_by=self.owner, status=DatasetProposal.Status.DRAFT,
            proposed_metadata={"citation.sponsor_or_grant": "AASTU Research Grant 2026"},
        )
        DatasetProposalFile.objects.create(proposal=p_funding_add, stored_object=self.obj1, logical_file_id=self.logical_id1)
        self.assertEqual(classify_proposal(p_funding_add).minimum_change_type, "minor")
        p_funding_add.delete()

        # 4. Methodology change -> MAJOR
        p_method = DatasetProposal.objects.create(
            dataset=self.dataset, base_release=self.release_1,
            submitted_by=self.owner, status=DatasetProposal.Status.DRAFT,
            proposed_metadata={"methodology.collection_method": "Automated LiDAR sensor scanning"},
        )
        DatasetProposalFile.objects.create(proposal=p_method, stored_object=self.obj1, logical_file_id=self.logical_id1)
        self.assertEqual(classify_proposal(p_method).minimum_change_type, "major")
        p_method.delete()

    def test_voting_tie_detection_and_admin_resolution(self):
        from apps.datasets.services.proposals import submit_proposal_vote, resolve_proposal_tie

        # Create a second reviewer user
        reviewer2 = make_user("reviewer2", "reviewer2@aastu.edu.et", role="reviewer")

        proposal = DatasetProposal.objects.create(
            dataset=self.dataset, base_release=self.release_1,
            submitted_by=self.owner, status=DatasetProposal.Status.DRAFT,
            declared_change_type="minor",
            proposed_metadata={"keywords": ["first", "second"]},
        )
        DatasetProposalFile.objects.create(proposal=proposal, stored_object=self.obj1, logical_file_id=self.logical_id1)

        # Transition to PENDING_REVIEW
        DatasetProposal.objects.transition(
            proposal.pk, DatasetProposal.Status.PENDING_REVIEW,
            submitted_at=timezone.now(), computed_min_change_type="minor",
        )
        proposal.refresh_from_db()

        # Reviewer 1 approves
        res1 = submit_proposal_vote(proposal, self.reviewer, "approve")
        self.assertEqual(res1["status"], "pending_review")

        # Reviewer 2 rejects with reason -> tie (1 approve, 1 reject)
        res2 = submit_proposal_vote(proposal, reviewer2, "reject", reason="Methodology clarification required.")
        self.assertEqual(res2["status"], "pending_review")
        self.assertTrue(res2["is_tied"])

        # Non-admin cannot resolve tie
        self.client.force_authenticate(self.outsider)
        resp_forbid = self.client.post(
            f"/api/datasets/proposals/{proposal.pk}/resolve-tie/",
            {"decision": "approved", "reason": "Admin override"},
            format="json",
        )
        self.assertEqual(resp_forbid.status_code, status.HTTP_400_BAD_REQUEST)

        # Admin resolves tie via API
        self.client.force_authenticate(self.admin)
        resp_admin = self.client.post(
            f"/api/datasets/proposals/{proposal.pk}/resolve-tie/",
            {"decision": "approved", "reason": "Committee lead approved after methodology review."},
            format="json",
        )
        self.assertEqual(resp_admin.status_code, status.HTTP_200_OK)
        self.assertEqual(resp_admin.data["status"], "approved")

        proposal.refresh_from_db()
        self.assertEqual(proposal.status, DatasetProposal.Status.APPROVED)

