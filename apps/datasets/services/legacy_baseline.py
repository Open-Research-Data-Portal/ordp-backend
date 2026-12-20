"""Create first immutable V2 releases for verified, already-published V1 datasets."""
from django.db import transaction

from apps.datasets.models import Dataset
from apps.datasets.services.file_integrity import verify_stored_object_in_storage
from apps.datasets.services.publication import (
    PublicationError,
    publish_initial_dataset,
)
from apps.datasets.services.storage import StorageVerificationError


def backfill_legacy_baseline_releases(*, dataset_id=None, dry_run=False):
    queryset = Dataset.objects.filter(status=Dataset.Status.PUBLISHED).order_by("id")
    if dataset_id:
        queryset = queryset.filter(pk=dataset_id)

    result = {
        "scanned_count": queryset.count(),
        "created_count": 0,
        "would_create_count": 0,
        "skipped_count": 0,
        "unverifiable_dataset_ids": [],
        "eligible_datasets": [],
        "already_baselined_ids": [],
        "version_discrepancies": [],
        "remediation_report": [],
        "errors": [],
    }

    for dataset in queryset.iterator():
        legacy_version = dataset.version or 1
        expected_semver = f"{legacy_version}.0.0"

        if dataset.published_release_id:
            release = dataset.published_release
            if release and release.version != expected_semver:
                discrepancy = {
                    "dataset_id": str(dataset.pk),
                    "title": dataset.title,
                    "legacy_version": legacy_version,
                    "existing_v2_version": release.version,
                    "action": "preserved_existing_release",
                    "remediation": (
                        f"Dataset has legacy version {legacy_version} but V2 release {release.version}. "
                        "Preserved existing release. Administrative remediation advised."
                    ),
                }
                result["version_discrepancies"].append(discrepancy)
                result["remediation_report"].append(discrepancy)
            result["already_baselined_ids"].append(str(dataset.pk))
            result["skipped_count"] += 1
            continue

        try:
            locked_files = list(dataset.files.select_related("stored_object").order_by("uploaded_at", "id"))
            if not locked_files:
                remediation = {
                    "dataset_id": str(dataset.pk),
                    "title": dataset.title,
                    "legacy_version": legacy_version,
                    "action": "unbaselined_zero_files",
                    "reason": "Dataset has zero verified files. Cannot establish baseline release without files.",
                    "remediation": "Requires files to be uploaded or dataset status reviewed before baselining.",
                }
                result["unverifiable_dataset_ids"].append(str(dataset.pk))
                result["remediation_report"].append(remediation)
                continue

            for legacy_file in locked_files:
                stored_object = legacy_file.stored_object
                if stored_object is None:
                    raise StorageVerificationError(
                        f"Legacy file {legacy_file.pk} has no verified StoredObject. "
                        "Run backfill_legacy_stored_objects first."
                    )
                if stored_object.dataset_id != dataset.pk:
                    raise StorageVerificationError(
                        f"StoredObject {stored_object.pk} belongs to another dataset."
                    )
                if (
                    legacy_file.file_key != stored_object.storage_key
                    or legacy_file.file_size != stored_object.file_size
                    or (legacy_file.checksum or "").strip().lower()
                    != stored_object.checksum_sha256
                ):
                    raise StorageVerificationError(
                        f"Legacy DatasetFile {legacy_file.pk} does not match its StoredObject metadata."
                    )
                verify_stored_object_in_storage(
                    stored_object, update_timestamp=not dry_run
                )

            eligible_entry = {
                "dataset_id": str(dataset.pk),
                "title": dataset.title,
                "legacy_version": legacy_version,
                "target_semver": expected_semver,
                "file_count": len(locked_files),
            }

            if dry_run:
                result["would_create_count"] += 1
                result["eligible_datasets"].append(eligible_entry)
                continue

            with transaction.atomic():
                current = Dataset.objects.select_for_update().get(pk=dataset.pk)
                if current.published_release_id:
                    result["skipped_count"] += 1
                    continue
                release = publish_initial_dataset(
                    current,
                    published_by=current.owner,
                    require_verified=True,
                    initial_version=(legacy_version, 0, 0),
                )
                if release.version != expected_semver:
                    raise PublicationError(
                        f"Expected V2 baseline {expected_semver}, got {release.version}."
                    )
                result["created_count"] += 1
                result["eligible_datasets"].append(eligible_entry)
        except (StorageVerificationError, PublicationError, OSError, ValueError) as exc:
            err_entry = {
                "dataset_id": str(dataset.pk),
                "title": dataset.title,
                "legacy_version": legacy_version,
                "action": "unverifiable",
                "reason": str(exc),
                "remediation": "Storage or integrity error during verification. Manual inspection required.",
            }
            result["unverifiable_dataset_ids"].append(str(dataset.pk))
            result["remediation_report"].append(err_entry)
            result["errors"].append(f"{dataset.pk}: {exc}")

    return result
