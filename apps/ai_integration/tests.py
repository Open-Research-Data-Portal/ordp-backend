import threading
import uuid
from datetime import timedelta
from unittest.mock import patch

from django.contrib.auth import get_user_model
from django.db import connection, transaction
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone
from rest_framework.test import APITestCase

from apps.accounts.models import ActivityLog
from apps.datasets.models import Dataset, StoredObject, DatasetFile, DatasetProposal, DatasetProposalFile, DatasetRelease, DatasetReleaseFile
from apps.ai_integration.models import AnalysisJob, FileAnalysis
from apps.ai_integration.services.job_service import (
    enqueue_analysis_job,
    claim_next_job,
    fail_and_retry,
    complete_job,
    release_stale_locks,
)
from apps.ai_integration.services.analysis_service import save_analysis_result

User = get_user_model()
TEST_WORKER_TOKEN = "test-secret-token"


class JobServiceUnitTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="test_owner",
            email="owner@example.com",
            first_name="Test",
            last_name="Owner",
            password="password123",
        )
        self.dataset = Dataset.objects.create(
            title="AI Test Dataset",
            owner=self.user,
            visibility=Dataset.Visibility.PRIVATE,
        )
        self.stored_obj = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key="objects/test/1.csv",
            original_filename="1.csv",
            file_type="csv",
            file_size=1024,
            checksum_sha256="a" * 64,
            uploaded_by=self.user,
        )

    def test_duplicate_job_key_is_idempotent(self):
        """Enqueuing twice with the same checksum returns the same job and creates only one."""
        job1 = enqueue_analysis_job(self.stored_obj)
        job2 = enqueue_analysis_job(self.stored_obj)

        self.assertIsNotNone(job1)
        self.assertEqual(job1.id, job2.id)
        self.assertEqual(AnalysisJob.objects.filter(key=f"analyse_file:{'a'*64}").count(), 1)
        self.assertEqual(FileAnalysis.objects.filter(stored_object=self.stored_obj).count(), 1)

    def test_existing_checksum_reuses_finished_analysis(self):
        """If a finished analysis exists for that checksum, copy it and create no new job."""
        # Create an initial completed analysis for the first object
        save_analysis_result(
            checksum=self.stored_obj.checksum_sha256,
            result_data={
                "status": "done",
                "level": "A",
                "detected_type": "csv",
                "coverage": "fully_analysed",
                "checks": [{"name": "not_empty", "result": "pass", "detail": ""}],
                "warnings": [],
                "technical": {"size_bytes": 1024, "sha256": "a" * 64},
                "error": None,
            },
        )

        # Create a second distinct StoredObject with the identical checksum
        second_obj = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key="objects/test/2.csv",
            original_filename="2.csv",
            file_type="csv",
            file_size=1024,
            checksum_sha256="a" * 64,
            uploaded_by=self.user,
        )

        initial_job_count = AnalysisJob.objects.count()
        job = enqueue_analysis_job(second_obj)

        # No new job is created
        self.assertIsNone(job)
        self.assertEqual(AnalysisJob.objects.count(), initial_job_count)

        # Second object has a completed FileAnalysis copied over
        second_analysis = FileAnalysis.objects.get(stored_object=second_obj)
        self.assertEqual(second_analysis.status, "done")
        self.assertEqual(second_analysis.level, "A")
        self.assertEqual(second_analysis.detected_type, "csv")

    def test_retry_and_backoff_schedule(self):
        """Verify back-off schedule (1m, 5m, 15m) and failure on max_attempts."""
        job = enqueue_analysis_job(self.stored_obj)
        self.assertEqual(job.attempts, 0)

        # Attempt 1 claim and failure -> backoff 1 min
        claimed_1 = claim_next_job(worker_id="w1")
        self.assertEqual(claimed_1.attempts, 1)
        fail_and_retry(claimed_1.id, "Attempt 1 failed")
        job.refresh_from_db()
        self.assertEqual(job.status, "queued")
        self.assertGreater(job.run_after, timezone.now())

        # Fast forward time to permit attempt 2
        AnalysisJob.objects.filter(pk=job.pk).update(run_after=timezone.now() - timedelta(seconds=1))
        claimed_2 = claim_next_job(worker_id="w1")
        self.assertEqual(claimed_2.attempts, 2)
        fail_and_retry(claimed_2.id, "Attempt 2 failed")
        job.refresh_from_db()
        self.assertEqual(job.status, "queued")

        # Fast forward time to permit attempt 3
        AnalysisJob.objects.filter(pk=job.pk).update(run_after=timezone.now() - timedelta(seconds=1))
        claimed_3 = claim_next_job(worker_id="w1")
        self.assertEqual(claimed_3.attempts, 3)
        fail_and_retry(claimed_3.id, "Attempt 3 failed")
        job.refresh_from_db()
        self.assertEqual(job.status, "failed")
        self.assertEqual(job.error, "Attempt 3 failed")

        # Associated FileAnalysis is also marked failed
        analysis = FileAnalysis.objects.get(stored_object=self.stored_obj)
        self.assertEqual(analysis.status, "failed")
        self.assertEqual(analysis.error["code"], "MAX_ATTEMPTS_EXCEEDED")

    def test_stale_lock_release(self):
        """Locks older than 10 minutes are released back to queued."""
        job = enqueue_analysis_job(self.stored_obj)
        claimed = claim_next_job(worker_id="worker_crashed")
        self.assertEqual(claimed.status, "running")

        # Simulate job locked 11 minutes ago
        AnalysisJob.objects.filter(pk=job.pk).update(
            locked_at=timezone.now() - timedelta(minutes=11)
        )

        released = release_stale_locks(timeout_minutes=10)
        self.assertEqual(released, 1)

        job.refresh_from_db()
        self.assertEqual(job.status, "queued")
        self.assertIsNone(job.locked_by)
        self.assertIsNone(job.locked_at)


@override_settings(ORDP_WORKER_TOKEN=TEST_WORKER_TOKEN)
class InternalAIWorkerAPITests(APITestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="test_researcher",
            email="researcher@example.com",
            first_name="R",
            last_name="User",
            password="pass",
        )
        self.dataset = Dataset.objects.create(
            title="Worker API Test",
            owner=self.user,
            visibility=Dataset.Visibility.PRIVATE,
        )
        self.stored_obj = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key="objects/test/api.csv",
            original_filename="api.csv",
            file_type="csv",
            file_size=2048,
            checksum_sha256="b" * 64,
            uploaded_by=self.user,
        )

    def test_wrong_worker_token_gives_401(self):
        """Worker endpoint rejects invalid or missing bearer token with 401."""
        resp = self.client.get("/internal/ai-jobs/next/", HTTP_AUTHORIZATION="Bearer wrong-token")
        self.assertEqual(resp.status_code, 401)

        resp2 = self.client.get("/internal/ai-jobs/next/")
        self.assertEqual(resp2.status_code, 401)

    def test_unset_token_returns_401_even_with_header(self):
        """Unset or empty ORDP_WORKER_TOKEN rejects requests even when a Bearer token header is sent."""
        with override_settings(ORDP_WORKER_TOKEN=""):
            resp = self.client.get(
                "/internal/ai-jobs/next/",
                HTTP_AUTHORIZATION=f"Bearer {TEST_WORKER_TOKEN}",
            )
            self.assertEqual(resp.status_code, 401)

    def test_placeholder_token_returns_401(self):
        """When ORDP_WORKER_TOKEN equals the default placeholder, all requests return 401."""
        with override_settings(ORDP_WORKER_TOKEN="changeme-worker-token"):
            resp = self.client.get(
                "/internal/ai-jobs/next/",
                HTTP_AUTHORIZATION="Bearer changeme-worker-token",
            )
            self.assertEqual(resp.status_code, 401)

    def test_empty_bearer_value_returns_401(self):
        """Empty Bearer value in header returns 401."""
        resp = self.client.get(
            "/internal/ai-jobs/next/",
            HTTP_AUTHORIZATION="Bearer ",
        )
        self.assertEqual(resp.status_code, 401)

    def test_correct_token_works(self):
        """A correct token authenticates successfully."""
        resp = self.client.get(
            "/internal/ai-jobs/next/",
            HTTP_AUTHORIZATION=f"Bearer {TEST_WORKER_TOKEN}",
        )
        self.assertIn(resp.status_code, [200, 204])

    def test_claim_next_and_post_result_is_idempotent(self):
        """Worker claims job (200), posts result (200), and duplicate posts are idempotent."""
        job = enqueue_analysis_job(self.stored_obj)

        # Claim job
        resp = self.client.get(
            "/internal/ai-jobs/next/",
            HTTP_AUTHORIZATION=f"Bearer {TEST_WORKER_TOKEN}",
            HTTP_X_WORKER_ID="worker-1",
        )
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["id"], str(job.id))
        self.assertEqual(resp.data["checksum"], "b" * 64)
        self.assertIn("file_url", resp.data)

        # Post result
        result_payload = {
            "status": "done",
            "level": "A",
            "detected_type": "csv",
            "extension_matches": True,
            "coverage": "fully_analysed",
            "checks": [
                {"name": "not_empty", "result": "pass", "detail": ""},
                {"name": "checksum_verified", "result": "pass", "detail": ""},
            ],
            "warnings": [],
            "technical": {"size_bytes": 2048, "sha256": "b" * 64},
            "error": None,
        }
        post_resp = self.client.post(
            f"/internal/ai-jobs/{job.id}/result/",
            data=result_payload,
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {TEST_WORKER_TOKEN}",
        )
        self.assertEqual(post_resp.status_code, 200)
        self.assertTrue(post_resp.data.get("saved"))

        # Verify DB state
        analysis = FileAnalysis.objects.get(stored_object=self.stored_obj)
        self.assertEqual(analysis.status, "done")
        self.assertEqual(analysis.level, "A")

        # Repeat posting is idempotent
        post_resp2 = self.client.post(
            f"/internal/ai-jobs/{job.id}/result/",
            data=result_payload,
            format="json",
            HTTP_AUTHORIZATION=f"Bearer {TEST_WORKER_TOKEN}",
        )
        self.assertEqual(post_resp2.status_code, 200)


class PublicAnalysisAPITests(APITestCase):
    def setUp(self):
        self.owner = User.objects.create_user(
            username="test_dataset_owner",
            email="dataset_owner@example.com",
            first_name="Owner",
            last_name="One",
            password="password",
        )
        self.stranger = User.objects.create_user(
            username="test_stranger",
            email="stranger@example.com",
            first_name="Stranger",
            last_name="Two",
            password="password",
        )
        self.dataset = Dataset.objects.create(
            title="Private Dataset with Analysis",
            owner=self.owner,
            visibility=Dataset.Visibility.PRIVATE,
        )
        self.stored_obj = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key="objects/test/public.csv",
            original_filename="public.csv",
            file_type="csv",
            file_size=512,
            checksum_sha256="c" * 64,
            uploaded_by=self.owner,
        )

    def test_owner_sees_analysis_and_stranger_gets_404(self):
        """Owner can view analysis; unauthorized stranger gets 404."""
        # Create completed analysis
        FileAnalysis.objects.create(
            stored_object=self.stored_obj,
            checksum_sha256="c" * 64,
            level="A",
            detected_type="csv",
            status="done",
            coverage="fully_analysed",
            checks=[{"name": "not_empty", "result": "pass", "detail": ""}],
            technical={"size_bytes": 512, "sha256": "c" * 64},
        )

        url = f"/api/files/{self.stored_obj.id}/analysis/"

        # 1. Owner sees analysis
        self.client.force_authenticate(user=self.owner)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["status"], "done")
        self.assertEqual(resp.data["level"], "A")
        self.assertEqual(resp.data["coverage"], "fully_analysed")

        # 2. Stranger gets 404
        self.client.force_authenticate(user=self.stranger)
        resp_stranger = self.client.get(url)
        self.assertEqual(resp_stranger.status_code, 404)

        # 3. Unauthenticated on private dataset gets 404
        self.client.logout()
        resp_anon = self.client.get(url)
        self.assertEqual(resp_anon.status_code, 404)

    def test_running_analysis_returns_null_level(self):
        """While running or queued, returns status and level=null."""
        FileAnalysis.objects.create(
            stored_object=self.stored_obj,
            checksum_sha256="c" * 64,
            status="running",
            level=None,
        )

        url = f"/api/files/{self.stored_obj.id}/analysis/"
        self.client.force_authenticate(user=self.owner)
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["status"], "running")
        self.assertIsNone(resp.data["level"])

    def test_resolve_analysis_via_proposal_and_release_files(self):
        """V2 files can be queried using DatasetProposalFile.id, logical_file_id, or DatasetReleaseFile.id."""
        FileAnalysis.objects.create(
            stored_object=self.stored_obj,
            checksum_sha256="c" * 64,
            level="A",
            detected_type="csv",
            status="done",
            coverage="fully_analysed",
            checks=[{"name": "not_empty", "result": "pass", "detail": ""}],
            technical={"size_bytes": 512, "sha256": "c" * 64},
        )
        self.client.force_authenticate(user=self.owner)

        # 1. DatasetRelease setup
        release = DatasetRelease.objects.create(
            dataset=self.dataset,
            major=1,
            minor=0,
            patch=0,
            created_by=self.owner,
            status=DatasetRelease.Status.DRAFT,
        )
        logical_id = uuid.uuid4()
        release_file = DatasetReleaseFile.objects.create(
            release=release,
            stored_object=self.stored_obj,
            logical_file_id=logical_id,
        )

        resp_rel_id = self.client.get(f"/api/files/{release_file.id}/analysis/")
        self.assertEqual(resp_rel_id.status_code, 200)
        self.assertEqual(resp_rel_id.data["status"], "done")

        # 2. DatasetProposalFile lookup by proposal file ID and logical_file_id
        proposal = DatasetProposal.objects.create(
            dataset=self.dataset,
            base_release=release,
            source=DatasetProposal.Source.OWNER_EDIT,
            submitted_by=self.owner,
            status=DatasetProposal.Status.DRAFT,
        )
        prop_file = DatasetProposalFile.objects.create(
            proposal=proposal,
            stored_object=self.stored_obj,
            logical_file_id=logical_id,
        )

        resp_prop_id = self.client.get(f"/api/files/{prop_file.id}/analysis/")
        self.assertEqual(resp_prop_id.status_code, 200)
        self.assertEqual(resp_prop_id.data["status"], "done")
        self.assertEqual(resp_prop_id.data["level"], "A")

        resp_logical = self.client.get(f"/api/files/{logical_id}/analysis/")
        self.assertEqual(resp_logical.status_code, 200)
        self.assertEqual(resp_logical.data["status"], "done")


class UploadResilienceTests(TestCase):
    def setUp(self):
        self.user = User.objects.create_user(
            username="test_uploader",
            email="uploader@example.com",
            first_name="Up",
            last_name="Loader",
            password="pass",
        )
        self.dataset = Dataset.objects.create(
            title="Upload Resilience Dataset",
            owner=self.user,
        )

    def test_upload_still_succeeds_when_enqueue_fails(self):
        """An AI queue failure inside transaction.on_commit must never break the upload."""
        with patch("apps.ai_integration.services.job_service.enqueue_analysis_job", side_effect=RuntimeError("AI Queue Down")):
            # Simulate what finalize_upload does
            with transaction.atomic():
                stored_obj = StoredObject.objects.create(
                    dataset=self.dataset,
                    storage_key="objects/test/resilience.csv",
                    original_filename="resilience.csv",
                    file_type="csv",
                    file_size=100,
                    checksum_sha256="d" * 64,
                    uploaded_by=self.user,
                )
                df = DatasetFile.objects.create(
                    dataset=self.dataset,
                    stored_object=stored_obj,
                    file_key=stored_obj.storage_key,
                    original_filename="resilience.csv",
                    file_type="csv",
                    file_size=100,
                    checksum="d" * 64,
                )
                try:
                    from apps.ai_integration.services.job_service import enqueue_analysis_job
                    transaction.on_commit(lambda so=stored_obj: enqueue_analysis_job(so))
                except Exception:
                    pass

            # StoredObject and DatasetFile still exist despite enqueue failure
            self.assertTrue(StoredObject.objects.filter(pk=stored_obj.pk).exists())
            self.assertTrue(DatasetFile.objects.filter(pk=df.pk).exists())


class ConcurrentJobClaimTests(TransactionTestCase):
    """Test concurrent claiming with select_for_update(skip_locked=True)."""

    def setUp(self):
        self.user = User.objects.create_user(
            username="test_concurrency_user",
            email="concurrency@example.com",
            first_name="Conc",
            last_name="User",
            password="password",
        )
        self.dataset = Dataset.objects.create(
            title="Concurrent Claims Dataset",
            owner=self.user,
        )
        # Create 2 separate stored objects and queued jobs
        self.so1 = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key="objects/test/c1.csv",
            original_filename="c1.csv",
            file_type="csv",
            file_size=100,
            checksum_sha256="e" * 64,
            uploaded_by=self.user,
        )
        self.so2 = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key="objects/test/c2.csv",
            original_filename="c2.csv",
            file_type="csv",
            file_size=200,
            checksum_sha256="f" * 64,
            uploaded_by=self.user,
        )
        enqueue_analysis_job(self.so1)
        enqueue_analysis_job(self.so2)

    def test_two_workers_claiming_at_once_get_different_jobs(self):
        """Two concurrent workers claim distinct jobs simultaneously without conflict."""
        claimed = []
        errors = []

        def worker_claim(worker_name):
            try:
                job = claim_next_job(worker_id=worker_name)
                if job:
                    claimed.append(job.id)
            except Exception as exc:
                errors.append(exc)
            finally:
                connection.close()

        t1 = threading.Thread(target=worker_claim, args=("worker-A",))
        t2 = threading.Thread(target=worker_claim, args=("worker-B",))

        t1.start()
        t2.start()
        t1.join()
        t2.join()

        self.assertEqual(len(errors), 0, f"Thread errors: {errors}")
        self.assertEqual(len(claimed), 2, "Both workers should have claimed a job")
        self.assertNotEqual(claimed[0], claimed[1], "Workers must not claim the same job")


class MetadataAutofillTests(TestCase):
    """Test MetadataSuggestion model, endpoints, evidence extraction, and adapter."""

    def setUp(self):
        from rest_framework.test import APIClient
        self.client = APIClient()
        self.user = User.objects.create_user(
            username="autofill_tester",
            email="autofill@example.com",
            first_name="Auto",
            last_name="Fill",
            password="testpassword123",
        )
        self.dataset = Dataset.objects.create(
            title="Seismic Activity Patterns",
            owner=self.user,
        )
        self.so = StoredObject.objects.create(
            dataset=self.dataset,
            storage_key="objects/test/seismic.csv",
            original_filename="seismic.csv",
            file_type="csv",
            file_size=1024,
            checksum_sha256="1" * 64,
            uploaded_by=self.user,
        )

    def test_metadata_suggestion_model_creation(self):
        from apps.ai_integration.models import MetadataSuggestion

        sugg = MetadataSuggestion.objects.create(
            dataset=self.dataset,
            stored_object=self.so,
            field_name="title",
            suggested_value="High-Precision Seismic Measurements in Rift Valley",
            source=MetadataSuggestion.Source.AI,
            status=MetadataSuggestion.Status.PENDING,
            evidence="Header columns: timestamp, magnitude, depth",
        )
        self.assertEqual(sugg.status, MetadataSuggestion.Status.PENDING)
        self.assertEqual(sugg.field_name, "title")

    def test_metadata_suggestions_get_and_patch_endpoints(self):
        from apps.ai_integration.models import MetadataSuggestion

        MetadataSuggestion.objects.create(
            dataset=self.dataset,
            stored_object=self.so,
            field_name="title",
            suggested_value="Seismic Monitoring in Ethiopia",
            source=MetadataSuggestion.Source.AI,
            status=MetadataSuggestion.Status.PENDING,
        )
        MetadataSuggestion.objects.create(
            dataset=self.dataset,
            stored_object=self.so,
            field_name="keywords",
            suggested_value=["geology", "earthquake", "rift-valley"],
            source=MetadataSuggestion.Source.AI,
            status=MetadataSuggestion.Status.PENDING,
        )

        # GET suggestions
        url = f"/api/datasets/{self.dataset.id}/metadata-suggestions/"
        resp = self.client.get(url)
        self.assertEqual(resp.status_code, 200)
        self.assertEqual(resp.data["status"], "done")
        self.assertEqual(len(resp.data["suggestions"]), 2)

        # PATCH decision (accept)
        patch_url = f"/api/datasets/{self.dataset.id}/metadata-suggestions/title/"
        patch_resp = self.client.patch(patch_url, {"action": "accept"}, format="json")
        self.assertEqual(patch_resp.status_code, 200)
        self.assertEqual(patch_resp.data["status"], "accepted")

    def test_evidence_builder_tabular(self):
        import tempfile
        from ai_worker.extractors.evidence import build_evidence

        with tempfile.NamedTemporaryFile("w+", suffix=".csv", delete=False) as f:
            f.write("id,magnitude,depth_km,location\n1,4.2,10.5,Afar\n2,3.8,12.0,Hawassa\n")
            f.flush()
            temp_path = f.name

        try:
            ev = build_evidence(temp_path, "seismic.csv", level="A")
            self.assertEqual(ev["level"], "A")
            self.assertEqual(ev["file"], "seismic.csv")
            self.assertIn("column_names", ev)
            self.assertIn("magnitude", ev["column_names"])
            self.assertIn("depth_km", ev["column_names"])
            self.assertIn("sample_rows", ev)
        finally:
            import os
            if os.path.exists(temp_path):
                os.remove(temp_path)

    def test_ollama_adapter_fallback_on_failure(self):
        from ai_worker.llm.adapter import OllamaAdapter

        # Target an invalid port so network request fails and retries
        adapter = OllamaAdapter(base_url="http://127.0.0.1:9999")
        res = adapter.generate_metadata_suggestions(
            evidence={"filename": "test_dataset.csv", "columns": ["col_a", "col_b"]},
            fallback_title="Fallback Seismic Data",
        )
        self.assertEqual(res["title"], "Fallback Seismic Data")
        self.assertEqual(res["description"], "")
        self.assertEqual(res["keywords"], [])


class MetadataAutofillExtensionTests(TestCase):
    def test_data_format_mappings(self):
        from ai_worker.extractors.evidence import detect_data_formats, map_file_to_data_format

        # Individual mappings
        self.assertEqual(map_file_to_data_format("data.csv"), "CSV")
        self.assertEqual(map_file_to_data_format("data.tsv"), "TSV / Tab-separated values")
        self.assertEqual(map_file_to_data_format("data.xlsx"), "Excel (.xlsx, .xls)")
        self.assertEqual(map_file_to_data_format("data.xls"), "Excel (.xlsx, .xls)")
        self.assertEqual(map_file_to_data_format("payload.json"), "JSON")
        self.assertEqual(map_file_to_data_format("report.pdf"), "PDF / Document files")
        self.assertEqual(map_file_to_data_format("paper.docx"), "PDF / Document files")
        self.assertEqual(map_file_to_data_format("notes.txt"), "Plain text / Markdown")
        self.assertEqual(map_file_to_data_format("README.md"), "Plain text / Markdown")
        self.assertEqual(map_file_to_data_format("archive.zip"), "ZIP / Compressed archives")
        self.assertEqual(map_file_to_data_format("photo.png"), "Images (JPEG, PNG, TIFF, etc.)")
        self.assertEqual(map_file_to_data_format("image.jpg"), "Images (JPEG, PNG, TIFF, etc.)")

        # Multi-file proposal detection
        files = ["visits.csv", "summary.xlsx", "report.pdf", "notes.txt", "archive.zip"]
        formats, evidence = detect_data_formats(files)
        self.assertIn("CSV", formats)
        self.assertIn("Excel (.xlsx, .xls)", formats)
        self.assertIn("PDF / Document files", formats)
        self.assertIn("Plain text / Markdown", formats)
        self.assertIn("ZIP / Compressed archives", formats)
        self.assertIn("visits.csv", evidence["CSV"])

    def test_dataset_characteristics_detection(self):
        from ai_worker.extractors.evidence import detect_dataset_characteristics

        # Level A -> Tabular
        chars_a, ev_a = detect_dataset_characteristics(level="A", filenames=["data.csv"], column_names=["id", "name"])
        self.assertIn("Tabular", chars_a)

        # Level B1 -> Textual
        chars_b, ev_b = detect_dataset_characteristics(level="B1", filenames=["paper.pdf"], column_names=[])
        self.assertIn("Textual", chars_b)

        # Time-Series: date column and numeric column
        chars_ts, ev_ts = detect_dataset_characteristics(
            level="A",
            filenames=["climate.csv"],
            column_names=["record_date", "temperature_c"],
            has_date_col=True,
            has_numeric_col=True,
        )
        self.assertIn("Tabular", chars_ts)
        self.assertIn("Time-Series", chars_ts)

        # Spatial / GIS: latitude / longitude or geojson
        chars_gis, ev_gis = detect_dataset_characteristics(
            level="A",
            filenames=["locations.csv"],
            column_names=["station_id", "latitude", "longitude", "elevation"],
        )
        self.assertIn("Spatial / GIS", chars_gis)

        # Image format
        chars_img, ev_img = detect_dataset_characteristics(
            level="C",
            filenames=["xray1.png", "xray2.jpg"],
            column_names=[],
        )
        self.assertIn("Image", chars_img)

    def test_temporal_coverage_extraction_over_90_percent_threshold(self):
        from ai_worker.extractors.evidence import extract_temporal_coverage

        # >90% parse successfully -> coverage string returned
        rows_valid = [
            {"visit_date": "2024-01-15", "count": 10},
            {"visit_date": "2024-02-20", "count": 15},
            {"visit_date": "2024-03-25", "count": 20},
            {"visit_date": "2024-04-30", "count": 25},
            {"visit_date": "2024-05-10", "count": 30},
            {"visit_date": "2024-06-15", "count": 35},
            {"visit_date": "2024-07-20", "count": 40},
            {"visit_date": "2024-08-25", "count": 45},
            {"visit_date": "2024-09-30", "count": 50},
            {"visit_date": "2024-10-05", "count": 55},
        ]
        coverage, evidence = extract_temporal_coverage(["visit_date", "count"], rows_valid)
        self.assertIsNotNone(coverage)
        self.assertEqual(coverage, "2024-01-15 to 2024-10-05")
        self.assertIn("visit_date", evidence)
        self.assertIn("100% valid dates", evidence)

        # <90% parse (e.g. 5 out of 10) -> returns None, None
        rows_mixed = [
            {"visit_date": "2024-01-15"},
            {"visit_date": "not-a-date"},
            {"visit_date": "2024-02-20"},
            {"visit_date": "unknown"},
            {"visit_date": "2024-03-25"},
            {"visit_date": "invalid"},
            {"visit_date": "2024-04-30"},
            {"visit_date": "none"},
            {"visit_date": "2024-05-10"},
            {"visit_date": "pending"},
        ]
        coverage_fail, evidence_fail = extract_temporal_coverage(["visit_date"], rows_mixed)
        self.assertIsNone(coverage_fail)
        self.assertIsNone(evidence_fail)

        # 4-digit year format
        rows_years = [{"year": "2018"}, {"year": "2021"}, {"year": "2023"}]
        coverage_years, _ = extract_temporal_coverage(["year"], rows_years)
        self.assertEqual(coverage_years, "2018 - 2023")

    def test_geographic_coverage_extraction(self):
        from ai_worker.extractors.evidence import extract_geographic_coverage

        rows = [
            {"district": "Bole", "value": 1},
            {"district": "Kirkos", "value": 2},
            {"district": "Yeka", "value": 3},
            {"district": "Bole", "value": 4},  # duplicate
            {"district": "Nifas Silk", "value": 5},
            {"district": "Akaki Kaliti", "value": 6},
        ]
        coverage, evidence = extract_geographic_coverage(["district", "value"], rows)
        self.assertIsNotNone(coverage)
        self.assertEqual(coverage, "Bole, Kirkos, Yeka, Nifas Silk, Akaki Kaliti")
        self.assertIn("from column 'district'", evidence)
        self.assertIn("5 distinct values", evidence)

    def test_sensitive_columns_detection(self):
        from ai_worker.extractors.evidence import detect_sensitive_columns

        cols = ["visit_id", "patient_id", "full_name", "phone_number", "diagnosis"]
        sensitive, hint = detect_sensitive_columns(cols)
        self.assertIn("patient_id", sensitive)
        self.assertIn("full_name", sensitive)
        self.assertIn("phone_number", sensitive)
        self.assertNotIn("diagnosis", sensitive)
        self.assertIsNotNone(hint)
        self.assertIn("personal/identifying data", hint)

    def test_clinic_visits_2025_xlsx_fixture_never_mentions_patient(self):
        """Verify negative constraint: for clinic_visits_2025.xlsx, 'patient' NEVER appears."""
        import json
        from ai_worker.llm.adapter import OllamaAdapter

        clinic_columns = [
            "visit_id",
            "clinic_name",
            "district",
            "visit_date",
            "age_group",
            "diagnosis_category",
            "treatment_days",
        ]
        evidence = {
            "file": "clinic_visits_2025.xlsx",
            "column_names": clinic_columns,
            "sample_rows": [
                {
                    "visit_id": "V001",
                    "clinic_name": "Health Center A",
                    "district": "Bole",
                    "visit_date": "2025-01-10",
                    "age_group": "18-35",
                    "diagnosis_category": "Respiratory",
                    "treatment_days": 5,
                }
            ],
        }

        adapter = OllamaAdapter()

        # Test _sanitize_output directly with an output that deliberately hallucinated "patient"
        hallucinated_output = {
            "title": "Patient Visits and Clinical Diagnoses 2025",
            "description": "A comprehensive collection of patient identifiers and patient clinical visits across clinics.",
            "keywords": ["patient records", "2025", "treatment_days", "healthcare"],
            "instances_represent": "Each row represents a patient receiving medical care at a clinic.",
            "data_collection": "Recorded during patient intake at participating clinics.",
            "preprocessing": "patient identifiers removed.",
            "category": "Health",
            "academic_subject": "Public Health",
            "evidence": {
                "title": "from patient records in clinic_visits_2025.xlsx",
                "description": "summarized from patient visits",
            },
        }

        sanitized = adapter._sanitize_output(hallucinated_output, evidence)

        # Convert entire output structure to lowercase string to check every single field
        full_output_str = json.dumps(sanitized).lower()

        # 'patient' must NEVER appear
        self.assertNotIn("patient", full_output_str)

        # 4-digit year '2025' and raw column 'treatment_days' must be stripped from keywords
        self.assertNotIn("2025", sanitized["keywords"])
        self.assertNotIn("treatment_days", sanitized["keywords"])

