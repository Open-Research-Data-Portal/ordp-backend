from unittest.mock import patch
import io
import zipfile

from django.contrib.auth import get_user_model
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import ActivityLog, UserProfile, UserRole
from apps.datasets.models import (
    CustomLicense,
    Dataset,
    DatasetRelease,
    DatasetVersion,
    LicenseAcceptance,
    ReleaseFile,
    ResourceIdentifier,
    StoredObject,
)

User = get_user_model()


def _make_complete_user(username, email, role="researcher"):
    user = User.objects.create_user(username=username, email=email, password="Password123!")
    profile, _ = UserProfile.objects.get_or_create(
        user=user,
        defaults={
            "full_name": username.title(),
            "affiliation": "AASTU",
            "research_interest": "Data Science",
            "phone_number": "0911000000",
        },
    )
    if not profile.full_name:
        profile.full_name = username.title()
        profile.affiliation = "AASTU"
        profile.research_interest = "Data Science"
        profile.phone_number = "0911000000"
        profile.save()
    UserRole.objects.get_or_create(profile=profile, role=role)
    return user


class LicensingEnforcementAndCitationTests(APITestCase):
    def setUp(self):
        self.owner = _make_complete_user("owner_user", "owner@aastu.edu.et")
        self.other = _make_complete_user("other_user", "other@aastu.edu.et")

    def _make_dataset(self, *, visibility=Dataset.Visibility.PUBLIC, license_key="CC-BY-4.0", custom_terms=""):
        ds = Dataset.objects.create(
            title="AASTU Weather Telemetry",
            owner=self.owner,
            visibility=visibility,
            status=Dataset.Status.PUBLISHED,
            license=license_key,
            license_rights_confirmed=True,
            license_custom_terms=custom_terms,
        )
        ver = DatasetVersion.objects.create(
            dataset=ds,
            version_number=1,
            file_key="datasets/weather_v1.csv",
            changed_by=self.owner,
        )
        ds.current_version = ver
        ds.save(update_fields=["current_version"])
        return ds

    def test_restricted_license_blocks_instant_public_share_and_requires_approval(self):
        ds = self._make_dataset(visibility=Dataset.Visibility.PUBLIC, license_key="AASTU-RESTRICTED")
        self.client.force_authenticate(user=self.other)

        resp = self.client.post(
            f"/api/sharing/{ds.id}/request-share/",
            {
                "purpose": "Academic replication",
                "purpose_type": "read",
                "justification": "Need access for climate modeling study at AASTU.",
                "license_accepted": True,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["status"], "pending")
        self.assertIn("request_id", resp.data)
        self.assertTrue(
            LicenseAcceptance.objects.filter(
                user=self.other, dataset=ds, license_key="AASTU-RESTRICTED"
            ).exists()
        )
        self.assertTrue(
            ActivityLog.objects.filter(
                user=self.other,
                action="access_requested",
                extra__license_key="AASTU-RESTRICTED",
            ).exists()
        )

    def test_deactivated_custom_license_still_resolves_and_enforces_restriction(self):
        custom = CustomLicense.objects.create(
            key="AASTU-LAB-ONLY",
            short_name="AASTU Lab",
            name="AASTU Lab Restricted License",
            description="Restricted to AASTU lab collaborators.",
            is_restricted=True,
            is_active=True,
            created_by=self.owner,
        )
        ds = self._make_dataset(
            visibility=Dataset.Visibility.PUBLIC,
            license_key="AASTU-LAB-ONLY",
            custom_terms="Must acknowledge AASTU Sensor Lab.",
        )
        # Deactivate the custom license afterwards
        custom.is_active = False
        custom.save(update_fields=["is_active"])

        self.client.force_authenticate(user=self.other)
        # Cannot auto-approve public dataset because deactivated license is still restricted
        resp = self.client.post(
            f"/api/sharing/{ds.id}/request-share/",
            {
                "purpose": "Lab evaluation",
                "purpose_type": "read",
                "justification": "Evaluating sensor calibration.",
                "license_accepted": True,
            },
            format="json",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["status"], "pending")

    def test_download_requires_license_acceptance_for_custom_terms_and_logs_license(self):
        ds = self._make_dataset(
            visibility=Dataset.Visibility.PUBLIC,
            license_key="CC-BY-4.0",
            custom_terms="Do not redistribute raw GPS coordinates.",
        )
        from apps.access_control.services import _system_grant_user

        _system_grant_user(self.other, "dataset.download", "dataset", ds.id, actor=self.owner)
        self.client.force_authenticate(user=self.other)

        with patch("apps.sharing.views.presigned_download_url", return_value="https://example.com/file.csv"):
            # Without license_accepted -> 403
            blocked = self.client.get(f"/api/sharing/{ds.id}/download/")
            self.assertEqual(blocked.status_code, 403)
            self.assertEqual(blocked.data["code"], "license_acceptance_required")

            # With license_accepted=true -> 200 and recorded
            allowed = self.client.get(f"/api/sharing/{ds.id}/download/?license_accepted=true")
            self.assertEqual(allowed.status_code, 200)
            self.assertEqual(allowed.data["download_url"], "https://example.com/file.csv")
            self.assertTrue(
                LicenseAcceptance.objects.filter(
                    user=self.other, dataset=ds, license_key="CC-BY-4.0"
                ).exists()
            )
            self.assertTrue(
                ActivityLog.objects.filter(
                    user=self.other,
                    action="dataset_download",
                    extra__license_key="CC-BY-4.0",
                ).exists()
            )

    def test_restricted_dataset_sharing_blocks_non_owner_and_requires_justification(self):
        ds = self._make_dataset(visibility=Dataset.Visibility.PUBLIC, license_key="AASTU-RESTRICTED")
        from apps.access_control.services import _system_grant_user

        _system_grant_user(self.other, "dataset.view", "dataset", ds.id, actor=self.owner)
        _system_grant_user(self.other, "dataset.download", "dataset", ds.id, actor=self.owner)
        _system_grant_user(self.other, "user.permission.grant", None, None, actor=self.owner)

        self.client.force_authenticate(user=self.other)
        non_owner_share = self.client.post(
            f"/api/sharing/{ds.id}/share-with/",
            {
                "email": "third@aastu.edu.et",
                "purpose": "Share onward",
                "purpose_type": "read",
                "justification": "Trying to delegate restricted data.",
            },
            format="json",
        )
        self.assertEqual(non_owner_share.status_code, 403)

        # Owner sharing without justification -> 400
        self.client.force_authenticate(user=self.owner)
        missing_just = self.client.post(
            f"/api/sharing/{ds.id}/share-with/",
            {
                "email": self.other.email,
                "purpose": "Granting access",
                "purpose_type": "read",
            },
            format="json",
        )
        self.assertEqual(missing_just.status_code, 400)

    def test_citation_formats_pid_fallback_export_logging_and_release_package(self):
        ds = self._make_dataset(
            visibility=Dataset.Visibility.PUBLIC,
            license_key="CC-BY-4.0",
            custom_terms="Cite AASTU Weather Lab.",
        )
        release = DatasetRelease.objects.create(
            dataset=ds,
            version="1.0.0",
            major=1,
            minor=0,
            patch=0,
            status=DatasetRelease.Status.PUBLISHED,
            published_by=self.owner,
            published_at=timezone.now(),
            license_snapshot={
                "name": "Creative Commons Attribution 4.0",
                "identifier": "CC-BY-4.0",
                "url": "https://creativecommons.org/licenses/by/4.0/",
                "custom_terms": "Cite AASTU Weather Lab.",
            },
            citation_snapshot={
                "title": "AASTU Weather Telemetry",
                "creator_name": "Owner_User",
            },
            metadata_snapshot={
                "title": "AASTU Weather Telemetry",
                "creator": {"name": "Dr. Abebe Tesfaye", "affiliation": "AASTU"},
                "contributors": [],
            },
        )
        ds.published_release = release
        ds.save(update_fields=["published_release"])

        ResourceIdentifier.objects.create(
            dataset=ds,
            release=release,
            scheme=ResourceIdentifier.Scheme.ORDP,
            role=ResourceIdentifier.Role.VERSION,
            identifier_value="ordp:aastu/weather-1.0.0",
            landing_page_url="https://ordp.aastu.edu.et/id/ordp:aastu/weather-1.0.0",
        )

        self.client.force_authenticate(user=self.other)
        cit_resp = self.client.get(f"/api/datasets/{ds.id}/citation/?release_id={release.id}")
        self.assertEqual(cit_resp.status_code, 200)
        self.assertTrue(cit_resp.data["is_doi_fallback"])
        self.assertEqual(cit_resp.data["identifier_type"], "ordp_pid")
        self.assertEqual(cit_resp.data["identifier"], "ordp:aastu/weather-1.0.0")
        self.assertIn("APA", " ".join(cit_resp.data["formats"].keys()).upper())
        self.assertIn("Tesfaye, D. A.", cit_resp.data["formats"]["apa"])
        self.assertIn("@dataset{", cit_resp.data["formats"]["bibtex"])
        self.assertIn("TY  - DATA", cit_resp.data["formats"]["ris"])
        self.assertIn("Attribution required", cit_resp.data["license"]["credit_requirement"])

        # Export logging
        log_resp = self.client.post(
            f"/api/datasets/{ds.id}/citation/export/",
            {"release_id": str(release.id), "format": "bibtex"},
            format="json",
        )
        self.assertEqual(log_resp.status_code, 200)
        self.assertTrue(
            ActivityLog.objects.filter(
                user=self.other,
                action="citation_exported",
                extra__format="bibtex",
            ).exists()
        )

        # Package ZIP includes CITATION.txt, CITATION.bib, LICENSE.txt
        stored = StoredObject.objects.create(
            dataset=ds,
            original_filename="weather.csv",
            storage_key="objects/weather.csv",
            file_size=11,
            file_type="csv",
            checksum_sha256="a" * 64,
        )
        ReleaseFile.objects.create(
            release=release,
            stored_object=stored,
            display_order=0,
        )
        with patch(
            "apps.datasets.services.file_integrity.open_verified_object_for_download",
            return_value=io.BytesIO(b"temp,humid\n"),
        ):
            pkg_resp = self.client.get(
                f"/api/sharing/{ds.id}/releases/{release.id}/package/?license_accepted=true"
            )
            self.assertEqual(pkg_resp.status_code, 200)
            self.assertEqual(pkg_resp["Content-Type"], "application/zip")
            zf = zipfile.ZipFile(io.BytesIO(pkg_resp.content))
            names = set(zf.namelist())
            self.assertIn("weather.csv", names)
            self.assertIn("CITATION.txt", names)
            self.assertIn("CITATION.bib", names)
            self.assertIn("LICENSE.txt", names)
