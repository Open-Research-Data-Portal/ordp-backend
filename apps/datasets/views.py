from datetime import timedelta
import os
import uuid
import math
import hashlib
from django.http import Http404


from apps.accounts.models import ActivityLog
from apps.datasets.services.file_validation import FileTypeMismatchError
from .models import (
    Bookmark, Contributor, DatasetVersion, DatasetWatcher, UploadSession,
    ResourceIdentifier, MetadataEditAudit,
)
from django.shortcuts import get_object_or_404
from apps.accounts.permissions import CanUploadDatasets
from apps.notifications.services import notify
from apps.notifications.models import Notification
from .services.diffing import compute_diff
from .serializers import PrepareUploadSerializer
from django.db import models as django_models, transaction
from django.db.models import Q
from django.conf import settings
from django.utils import timezone
from rest_framework import status
from rest_framework.decorators import api_view, permission_classes, parser_classes
from rest_framework.parsers import MultiPartParser
from rest_framework.permissions import IsAuthenticated, AllowAny
from rest_framework.response import Response
from .services.assignment import assign_reviewers


from apps.accounts.views import log_activity, get_client_ip
from .services.storage import (
    presigned_download_url,
    upload_fileobj,
    download_to_file,
)
from .permissions import IsDatasetOwner, IsDatasetOwnerOrScopedDelete, can_access_private_dataset
from apps.access_control.services import has_permission as has_scoped_permission
from .models import PendingContentUpdate
from .services.revisions import bump_version_and_notify, route_change, request_revision_permission as create_request
from .models import Dataset


from .serializers import (
    DatasetSerializer,
    InitUploadSerializer,
    TermsAcceptanceSerializer,
    DatasetVersionSerializer,
    ResourceIdentifierSerializer,
)

from apps.metadata.serializers import MetadataSerializer
from .services.assembly import (
    finalize_upload,
    session_dir,
    running_total,
    UploadTooLargeError,
    MissingChunksError,
)
from apps.search.services import apply_common_filters, FILE_SIZE_MAP, apply_ordering, InvalidFilterError

def _profile_file_url(request, file_field):
    if not file_field:
        return None
    try:
        url = file_field.url
    except ValueError:
        return None
    return request.build_absolute_uri(url)


def _can_view_dataset_reviewers(user, dataset):
    if not user or not getattr(user, "is_authenticated", False):
        return False
    return dataset.is_owned_by(user) or has_scoped_permission(user, "user.manage")


def _reviewer_contact_payload(request, reviewer, decided_at=None):
    profile = reviewer.profile
    return {
        "id": reviewer.id,
        "username": reviewer.username,
        "full_name": profile.full_name,
        "email": reviewer.email,
        "contact_email": reviewer.email,
        "contact_url": f"mailto:{reviewer.email}",
        "affiliation": profile.affiliation,
        "academic_title": profile.academic_title,
        "academic_rank": profile.academic_rank,
        "highest_degree": profile.highest_degree,
        "college": profile.college.name if profile.college else None,
        "center_of_excellence": (
            profile.center_of_excellence.name
            if profile.center_of_excellence
            else None
        ),
        "profile_picture_url": _profile_file_url(request, profile.profile_picture),
        "interests": [
            {"id": str(interest.id), "name": interest.name}
            for interest in profile.interests.all()
        ],
        "assigned_at": None,
        "decision_submitted_at": decided_at,
    }


@api_view(["POST"])
@permission_classes([CanUploadDatasets])
def init_upload(request):
    """
    Step 1:
    Create the Dataset shell and open a chunked upload session.

    Visibility is optional during draft creation.
    It must be selected before final submission.
    """

    serializer = InitUploadSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    from apps.datasets.licensing import get_system_default_license
    dataset_license = serializer.validated_data.get("license") or get_system_default_license()
    license_confirmed = serializer.validated_data.get("license_rights_confirmed", False)
    license_custom_terms = serializer.validated_data.get("license_custom_terms", "")

    dataset = Dataset.objects.create(
        title=serializer.validated_data["title"],
        owner=request.user,
        visibility=serializer.validated_data.get("visibility"),
        license=dataset_license,
        license_rights_confirmed=license_confirmed,
        license_custom_terms=license_custom_terms,
    )

    upload_session_id = uuid.uuid4().hex

    UploadSession.objects.create(
        id=upload_session_id,
        dataset=dataset,
        uploader=request.user,
    )

    os.makedirs(
        session_dir(upload_session_id),
        exist_ok=True,
    )

    log_activity(
        user=request.user,
        action="dataset_upload_initiated",
        target_object=f"Dataset:{dataset.id}",
        ip_address=get_client_ip(request),
    )

    return Response(
        {
            "dataset_id": dataset.id,
            "upload_session_id": upload_session_id,
        },
        status=201,
    )

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def init_existing_draft_upload(request, dataset_id):
    """
    Resume an existing editable dataset upload.

    Reuses the latest unfinished upload session when available.
    Otherwise, creates a new upload session.
    """

    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    can_upload = (
        dataset.owner_id == request.user.id
        or has_scoped_permission(request.user, "dataset.upload", "dataset", dataset.id)
        or CanUploadDatasets().has_permission(request, None)
    )
    if not can_upload:
        return Response({"detail": "You don't have permission to upload to this dataset."}, status=403)

    # Only editable datasets can start/resume an upload.
    if dataset.status not in (
        Dataset.Status.DRAFT,
        Dataset.Status.CHANGES_REQUESTED,
    ):
        return Response(
            {
                "detail": (
                    "You can only resume uploads for draft datasets "
                    "or datasets with requested changes."
                )
            },
            status=400,
        )

    # Look for the latest unfinished upload session.
    session = (
        UploadSession.objects
        .filter(
            dataset=dataset,
            uploader=request.user,
            completed_at__isnull=True,
        )
        .order_by("-created_at")
        .first()
    )

    # No unfinished session exists, so create one.
    if session is None:
        upload_session_id = uuid.uuid4().hex

        session = UploadSession.objects.create(
            id=upload_session_id,
            dataset=dataset,
            uploader=request.user,
        )

        os.makedirs(
            session_dir(upload_session_id),
            exist_ok=True,
        )

        log_activity(
            user=request.user,
            action="dataset_upload_session_initiated",
            target_object=f"Dataset:{dataset.id}",
            ip_address=get_client_ip(request),
        )

        status_code = 201

    else:
        # Make sure the directory still exists.
        os.makedirs(
            session_dir(session.id),
            exist_ok=True,
        )

        status_code = 200

    return Response(
        {
            "dataset_id": str(dataset.id),
            "upload_session_id": session.id,
        },
        status=status_code,
    )


@api_view(["POST"])
@permission_classes([CanUploadDatasets])
def prepare_upload(request, upload_session_id):
    """
    Prepare a file upload after the user has selected a file.

    The dataset remains a draft. This endpoint only determines
    the chunk size and total number of chunks.
    """

    serializer = PrepareUploadSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    try:
        session = UploadSession.objects.select_related(
            "dataset",
            "uploader",
        ).get(
            id=upload_session_id,
            uploader=request.user,
        )
    except UploadSession.DoesNotExist:
        return Response(
            {"detail": "Unknown upload session."},
            status=404,
        )

    if session.completed_at is not None:
        return Response(
            {"detail": "This upload session has already been completed."},
            status=400,
        )

    filename = serializer.validated_data["filename"]
    file_size = serializer.validated_data["file_size"]
    file_checksum = serializer.validated_data["file_checksum"]

    if file_size > settings.MAX_DATASET_UPLOAD_SIZE:
        return Response(
            {"detail": "File exceeds maximum allowed size."},
            status=413,
        )

    chunk_size = calculate_chunk_size(file_size)
    total_chunks = math.ceil(file_size / chunk_size)

    session.original_filename = filename
    session.total_chunks = total_chunks
    session.file_checksum = file_checksum

    session.save(
        update_fields=[
            "original_filename",
            "total_chunks",
            "file_checksum",
            "updated_at",
        ]
    )

    return Response(
        {
            "upload_session_id": session.id,
            "chunk_size": chunk_size,
            "total_chunks": total_chunks,
        },
        status=200,
    )

@api_view(["POST"])
@permission_classes([CanUploadDatasets])
@parser_classes([MultiPartParser])
def upload_chunk(request, upload_session_id):
    """
    Step 2:
    Upload one chunk with checksum verification.

    Behavior:
    - Validates chunk_index.
    - Rejects indexes outside the expected range.
    - Verifies the received chunk checksum.
    - Detects identical duplicate chunks.
    - Rejects a duplicate index containing different data.
    """

    chunk_index = request.data.get("chunk_index")
    chunk_checksum = request.data.get("chunk_checksum")
    chunk_file = request.FILES.get("chunk")

    if chunk_file is None or chunk_index is None or not chunk_checksum:
        return Response(
            {
                "detail": (
                    "chunk, chunk_index, and chunk_checksum "
                    "are required."
                )
            },
            status=400,
        )

    try:
        chunk_index = int(chunk_index)
    except (TypeError, ValueError):
        return Response(
            {"detail": "chunk_index must be an integer."},
            status=400,
        )

    try:
        session = UploadSession.objects.select_related(
            "dataset",
            "uploader",
        ).get(
            id=upload_session_id,
            uploader=request.user,
        )
    except UploadSession.DoesNotExist:
        return Response(
            {"detail": "Unknown upload session."},
            status=404,
        )

    if session.completed_at is not None:
        return Response(
            {
                "detail": (
                    "This upload session has already been completed."
                )
            },
            status=400,
        )

    # ---------------------------------------------------------
    # 1. Validate chunk index
    # ---------------------------------------------------------

    if session.total_chunks is None:
        return Response(
            {
                "detail": (
                    "Upload must be prepared before chunks "
                    "can be uploaded."
                )
            },
            status=400,
        )

    if chunk_index < 0 or chunk_index >= session.total_chunks:
        return Response(
            {
                "detail": (
                    f"chunk_index must be between 0 and "
                    f"{session.total_chunks - 1}."
                )
            },
            status=400,
        )

    # ---------------------------------------------------------
    # 2. Calculate checksum of received chunk
    # ---------------------------------------------------------

    sha256 = hashlib.sha256()

    for part in chunk_file.chunks():
        sha256.update(part)

    received_checksum = sha256.hexdigest()

    # Reset the uploaded file so it can be read again below.
    chunk_file.seek(0)

    # Normalize the supplied checksum.
    chunk_checksum = str(chunk_checksum).strip().lower()

    if received_checksum != chunk_checksum:
        return Response(
            {
                "detail": "Chunk checksum mismatch.",
                "chunk_index": chunk_index,
            },
            status=400,
        )

    # ---------------------------------------------------------
    # 3. Determine chunk path
    # ---------------------------------------------------------

    d = session_dir(upload_session_id)
    os.makedirs(d, exist_ok=True)

    chunk_path = os.path.join(
        d,
        f"chunk_{chunk_index:06d}",
    )

    # ---------------------------------------------------------
    # 4. Duplicate detection
    # ---------------------------------------------------------

    if os.path.exists(chunk_path):
        existing_sha256 = hashlib.sha256()

        with open(chunk_path, "rb") as existing_chunk:
            while True:
                data = existing_chunk.read(1024 * 1024)

                if not data:
                    break

                existing_sha256.update(data)

        existing_checksum = existing_sha256.hexdigest()

        if existing_checksum == received_checksum:
            return Response(
                {
                    "status": "duplicate",
                    "chunk_index": chunk_index,
                },
                status=200,
            )

        return Response(
            {
                "detail": (
                    "A different chunk already exists at "
                    "this chunk_index."
                ),
                "chunk_index": chunk_index,
            },
            status=409,
        )

    # ---------------------------------------------------------
    # 5. Check total upload size
    # ---------------------------------------------------------

    if (
        running_total(upload_session_id) + chunk_file.size
        > settings.MAX_DATASET_UPLOAD_SIZE
    ):
        return Response(
            {"detail": "Upload exceeds maximum allowed size."},
            status=413,
        )

    # ---------------------------------------------------------
    # 6. Save chunk
    # ---------------------------------------------------------

    with open(chunk_path, "wb") as f:
        for part in chunk_file.chunks():
            f.write(part)

    return Response(
        {
            "status": "chunk received",
            "chunk_index": chunk_index,
            "checksum": received_checksum,
        },
        status=200,
    )

@api_view(["POST"])
@permission_classes([IsAuthenticated, IsDatasetOwner])
def upload_thumbnail(request, dataset_id):
    dataset = get_object_or_404(
        Dataset,
        id=dataset_id,
        owner=request.user,
    )

    image = request.FILES.get("thumbnail")

    if image is None:
        return Response(
            {"detail": "thumbnail file is required."},
            status=400,
        )

    key = f"thumbnails/{dataset.id}/{image.name}"

    upload_fileobj(
        image,
        key,
        getattr(image, "content_type", None),
    )

    dataset.thumbnail_key = key
    dataset.thumbnail_source = Dataset.ThumbnailSource.UPLOADED

    dataset.save(
        update_fields=[
            "thumbnail_key",
            "thumbnail_source",
        ]
    )

    return Response(
        {"status": "thumbnail uploaded"},
        status=200,
    )

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def get_thumbnail_url(request, dataset_id):
    dataset = get_object_or_404(
        Dataset,
        id=dataset_id,
        is_active=True,
    )

    if not dataset.thumbnail_key:
        return Response({
            "thumbnail_url": None,
            "thumbnail_url_expires_at": None,
        })

    expires_at = timezone.now() + timedelta(hours=1)

    thumbnail_url = presigned_download_url(
        dataset.thumbnail_key,
        expires_seconds=3600,
    )

    return Response({
        "thumbnail_url": thumbnail_url,
        "thumbnail_url_expires_at": expires_at,
    })

def calculate_chunk_size(file_size):
    MB = 1024 * 1024

    if file_size <= 10 * MB:
        return file_size

    if file_size <= 100 * MB:
        return 5 * MB

    if file_size <= 500 * MB:
        return 10 * MB

    return 20 * MB

@api_view(["POST"])
@permission_classes([CanUploadDatasets])
def complete_upload(request, upload_session_id):
    """
    Step 3:
    Assemble chunks, validate the file, push it to storage,
    and create DatasetFile.

    A failed validation or temporary storage failure does NOT
    destroy the upload session.
    """

    try:
        session = UploadSession.objects.select_related(
            "dataset",
            "uploader",
        ).get(
            id=upload_session_id,
            uploader=request.user,
        )
    except UploadSession.DoesNotExist:
        return Response(
            {"detail": "Upload session not found."},
            status=404,
        )

    if session.completed_at is not None:
        return Response(
            {"detail": "This upload session has already been completed."},
            status=400,
        )

    dataset_id = request.data.get("dataset_id")

    if str(dataset_id) != str(session.dataset_id):
        return Response(
            {"detail": "This upload session does not belong to this dataset."},
            status=403,
        )

    filename = request.data.get("filename")
    file_type = request.data.get("file_type")

    if not filename:
        return Response(
            {"detail": "filename is required."},
            status=400,
        )

    if not file_type:
        return Response(
            {"detail": "file_type is required."},
            status=400,
        )

    try:
        dataset_file = finalize_upload(
            dataset_id=session.dataset_id,
            upload_session_id=upload_session_id,
            uploader=request.user,
            original_filename=filename,
            declared_file_type=file_type,
            is_structured=request.data.get(
                "is_structured",
                True,
            ),
            column_count=request.data.get("column_count"),
            feature_names=request.data.get("feature_names"),
            item_count=request.data.get("item_count"),
        )

    except MissingChunksError as exc:
        return Response(
            {
                "detail": "Missing chunks.",
                "missing_chunks": exc.missing_indexes,
            },
            status=400,
        )

    except FileNotFoundError:
        return Response(
            {
                "detail": (
                    "Upload session not found or contains no uploaded chunks."
                )
            },
            status=404,
        )

    except PermissionError:
        return Response(
            {
                "detail": (
                    "You do not have permission to complete this upload."
                )
            },
            status=403,
        )

    except UploadTooLargeError:
        return Response(
            {"detail": "File exceeds size limit."},
            status=413,
        )

    except FileTypeMismatchError as exc:
        # IMPORTANT:
        # Session remains available.
        return Response(
            {"detail": str(exc)},
            status=400,
        )

    except Exception:
        import logging

        logging.exception("Upload finalize failed")

        # IMPORTANT:
        # Session remains available for retry.
        return Response(
            {"detail": "Upload failed. You can retry the completion step."},
            status=500,
        )

    # Mark the session completed ONLY after everything succeeded.
    session.completed_at = timezone.now()
    session.save(update_fields=["completed_at"])

    return Response(
        {
            "file_id": dataset_file.id,
            "checksum": dataset_file.checksum,
        },
        status=201,
    )


@api_view(["POST"])
@permission_classes([CanUploadDatasets])
def accept_terms_and_submit(request, dataset_id):
    """Step 4 (final step): accept dataset-level T&Cs, move draft/changes_requested -> pending.
    Also serves as the resubmit action after a reviewer requests changes."""
    dataset = get_object_or_404(Dataset, id=dataset_id, owner=request.user)
    if dataset.status not in (Dataset.Status.DRAFT, Dataset.Status.CHANGES_REQUESTED):
        return Response({"detail": f"Cannot submit a dataset with status '{dataset.status}'."}, status=400)
    if not hasattr(dataset, "metadata"):
        return Response({"detail": "Attach metadata before submitting."}, status=400)
    if not dataset.metadata.languages.exists():
        return Response({"detail": "At least one language is required before submitting."}, status=400)
    if not dataset.visibility:
        return Response(
            {"detail": "Select a visibility option before submitting the dataset."},
            status=400,
        )


    serializer = TermsAcceptanceSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)
    if not serializer.validated_data["terms_accepted"]:
        return Response({"detail": "You must accept the Terms & Conditions to submit a dataset."}, status=400)

    if serializer.validated_data.get("license"):
        dataset.license = serializer.validated_data["license"]
    if serializer.validated_data.get("license_rights_confirmed") is not None:
        dataset.license_rights_confirmed = serializer.validated_data["license_rights_confirmed"]
    if serializer.validated_data.get("license_custom_terms") is not None:
        dataset.license_custom_terms = serializer.validated_data["license_custom_terms"]

    from apps.datasets.licensing import get_system_default_license, is_valid_license
    if not dataset.license:
        dataset.license = get_system_default_license()
    if not is_valid_license(dataset.license):
        return Response({"detail": f"Invalid license '{dataset.license}'. Please choose an approved license."}, status=400)
    if not dataset.license_rights_confirmed:
        return Response({"detail": "You must confirm that you hold the legal rights or authorization to apply this license."}, status=400)

    dataset.terms_accepted = True
    dataset.terms_accepted_at = timezone.now()
    dataset.terms_version = settings.CURRENT_TERMS_VERSION
    dataset.status = Dataset.Status.PENDING
    dataset.save(update_fields=["terms_accepted", "terms_accepted_at", "terms_version", "status", "license", "license_rights_confirmed", "license_custom_terms"])

    assign_reviewers(dataset)

    log_activity(user=request.user, action="dataset_submitted",
                 target_object=f"Dataset:{dataset.id}", ip_address=get_client_ip(request))
    return Response({"status": "submitted for review"}, status=200)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def dataset_reviewers(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    if not _can_view_dataset_reviewers(request.user, dataset):
        return Response(
            {"detail": "You do not have permission to view this dataset's reviewers."},
            status=403,
        )

    from apps.admin_panel.models import DatasetReviewerAssignment, ModerationDecision

    if (
        dataset.status == Dataset.Status.PENDING
        and not DatasetReviewerAssignment.objects.filter(dataset=dataset).exists()
    ):
        assign_reviewers(dataset)

    assignments = (
        DatasetReviewerAssignment.objects
        .filter(dataset=dataset)
        .select_related(
            "reviewer",
            "reviewer__profile",
            "reviewer__profile__college",
            "reviewer__profile__center_of_excellence",
        )
        .prefetch_related("reviewer__profile__interests")
        .order_by("assigned_at")
    )
    decisions_by_reviewer_id = {
        decision.reviewer_id: decision.decided_at
        for decision in ModerationDecision.objects.filter(dataset=dataset)
    }

    reviewers = []
    seen = set()
    for assignment in assignments:
        reviewer = assignment.reviewer
        seen.add(reviewer.id)
        payload = _reviewer_contact_payload(
            request,
            reviewer,
            decisions_by_reviewer_id.get(reviewer.id),
        )
        payload["assigned_at"] = assignment.assigned_at
        reviewers.append(payload)

    if dataset.assigned_reviewer_id and dataset.assigned_reviewer_id not in seen:
        reviewer = dataset.assigned_reviewer
        reviewers.append(
            _reviewer_contact_payload(
                request,
                reviewer,
                decisions_by_reviewer_id.get(reviewer.id),
            )
        )

    return Response({
        "dataset_id": str(dataset.id),
        "dataset_title": dataset.title,
        "status": dataset.status,
        "reviewers": reviewers,
    })



@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_datasets(request):
    qs = (
        Dataset.objects
        .filter(owner=request.user, is_active=True)
        .prefetch_related("files", "contributors")
        .distinct()
    )

    # Status filter — owners can see all their own statuses
       
    status = request.query_params.get("status", "").strip()
    if status and status not in Dataset.Status.values:
        return Response(
            {"detail": f"status must be one of: {', '.join(Dataset.Status.values)}."},
            status=400,
        )
    if status:
        qs = qs.filter(status=status)

    # Visibility filter
    visibility = request.query_params.get("visibility", "").strip()
    if visibility and visibility in Dataset.Visibility.values:
        qs = qs.filter(visibility=visibility)

    # File size validation
    file_size = request.query_params.get("file_size", "").strip()
    if file_size and file_size not in FILE_SIZE_MAP:
        return Response({"detail": "file_size must be one of: small, medium, large."}, status=400)

    extra_params = {
        "file_type":             request.query_params.get("file_type", "").strip(),
        "date_from":             request.query_params.get("date_from", "").strip(),
        "date_to":               request.query_params.get("date_to", "").strip(),
        "file_size":             file_size,
        "has_contributors":      request.query_params.get("has_contributors", "").strip(),
        "bookmarked":            request.query_params.get("bookmarked", "").strip(),
        "has_multiple_versions": request.query_params.get("has_multiple_versions", "").strip(),
        "download_min":          request.query_params.get("download_min", "").strip(),
        "download_max":          request.query_params.get("download_max", "").strip(),
    }

    try:
        qs = apply_common_filters(qs, extra_params, request.user)
    except InvalidFilterError as exc:
        return Response({"detail": str(exc)}, status=400)
    order_by = request.query_params.get("order_by", "").strip()
    if order_by and order_by not in ("newest", "title", "popular", "downloads"):
        return Response({"detail": "order_by must be one of: newest, title, popular, downloads."}, status=400)

    qs = qs.distinct()
    return Response(DatasetSerializer(
        apply_ordering(qs, order_by) if order_by else qs.order_by("-created_at"),
        context={"request": request},
        many=True
    ).data)

@api_view(["GET"])
@permission_classes([AllowAny])
def dataset_detail(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)

    user = request.user
    is_owner = user.is_authenticated and dataset.owner_id == user.id
    is_reviewer_or_admin = user.is_authenticated and (
        has_scoped_permission(user, "user.manage")
        or has_scoped_permission(user, "dataset.approve")
        or has_scoped_permission(user, "access_request.review")
    )
    has_scoped_access = any(
        has_scoped_permission(user, code, "dataset", dataset.id)
        for code in ("dataset.view", "dataset.edit", "dataset.delete", "dataset.download")
    )

    if dataset.visibility == Dataset.Visibility.PRIVATE and not (is_owner or has_scoped_access):
        return Response({"detail": "Not found."}, status=404)

    if dataset.is_archived and not (is_owner or is_reviewer_or_admin or has_scoped_access):
        raise Http404

    Dataset.objects.filter(id=dataset.id).update(view_count=django_models.F("view_count") + 1)
    dataset.refresh_from_db(fields=["view_count"])

    if request.user.is_authenticated:
        ActivityLog.objects.create(
            user=request.user, action="dataset_view", target_object=f"Dataset:{dataset.id}",
            ip_address=request.META.get("REMOTE_ADDR", "unknown"),
        )
    return Response(DatasetSerializer(dataset, context={"request": request}).data)

def _can_view_dataset_versions(user, dataset):
    if dataset.is_owned_by(user):
        return True
    if has_scoped_permission(user, "dataset.view", "dataset", dataset.id):
        return True
    if has_scoped_permission(user, "dataset.version.view", "dataset", dataset.id):
        return True
    if (
        dataset.status == Dataset.Status.PUBLISHED
        and dataset.visibility in (Dataset.Visibility.PUBLIC, Dataset.Visibility.RESTRICTED)
    ):
        return True
    return False


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def dataset_identifiers(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    if dataset.visibility == Dataset.Visibility.PRIVATE:
        allowed = can_access_private_dataset(request.user, dataset)
    else:
        from apps.sharing.services import user_can_access_dataset
        allowed = user_can_access_dataset(request.user, dataset)
    if not allowed:
        return Response({"detail": "Not found."}, status=404)
    identifiers = ResourceIdentifier.objects.filter(
        Q(dataset=dataset) | Q(release__dataset=dataset)
    ).select_related("release").order_by("role", "created_at")
    return Response(ResourceIdentifierSerializer(identifiers, many=True).data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def dataset_versions(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    if not _can_view_dataset_versions(request.user, dataset):
        return Response({"detail": "You don't have permission to view versions for this dataset."}, status=403)
    if dataset.releases.exists():
        from .v2_views import _release_payload
        releases = dataset.releases.filter(
            status__in=["published", "withdrawn"]
        ).order_by("-major", "-minor", "-patch")
        return Response([_release_payload(release, include_snapshot=False) for release in releases])
    versions = dataset.versions.select_related("changed_by", "changed_by__profile")
    return Response(DatasetVersionSerializer(versions, many=True).data)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def download_dataset_file(request, dataset_id, file_id):
    """File-scoped download: dataset_file.download, parent dataset.download, or owner."""
    from .models import DatasetFile

    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    dataset_file = get_object_or_404(DatasetFile, id=file_id, dataset=dataset)
    allowed = (
        dataset.is_owned_by(request.user)
        or has_scoped_permission(request.user, "dataset_file.download", "dataset_file", dataset_file.id)
        or has_scoped_permission(request.user, "dataset.download", "dataset", dataset.id)
        or has_scoped_permission(request.user, "user.manage")
    )
    if not allowed:
        return Response({"detail": "You don't have permission to download this file."}, status=403)
    return Response({"download_url": presigned_download_url(dataset_file.file_key)})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def view_dataset_file(request, dataset_id, file_id):
    """Open one file through the dedicated dataset_file.view permission."""
    from .models import DatasetFile
    from .services.preview import preview_tabular_file, CSV_FILE_TYPES, JSON_FILE_TYPES

    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    dataset_file = get_object_or_404(DatasetFile, id=file_id, dataset=dataset)
    allowed = (
        dataset.is_owned_by(request.user)
        or has_scoped_permission(request.user, "dataset_file.view", "dataset_file", dataset_file.id)
        or has_scoped_permission(request.user, "user.manage")
        or (
            dataset.visibility == Dataset.Visibility.PUBLIC
            and dataset.status == Dataset.Status.PUBLISHED
        )
    )
    if not allowed:
        return Response({"detail": "You don't have permission to view this file."}, status=403)

    file_type = (dataset_file.file_type or "").lower()
    response = {
        "id": str(dataset_file.id),
        "filename": dataset_file.original_filename,
        "file_type": dataset_file.file_type,
        "file_size": dataset_file.file_size,
        "preview": None,
    }
    if file_type in (CSV_FILE_TYPES | JSON_FILE_TYPES):
        response["preview"] = preview_tabular_file(dataset_file)
    elif file_type in {"jpg", "jpeg", "png", "gif", "webp", "svg"}:
        response["file_url"] = presigned_download_url(dataset_file.file_key)
    return Response(response)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def restore_dataset_version(request, dataset_id, version_id):
    """Restore a previous DatasetVersion by copying its file_key as a new current version."""
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    version = get_object_or_404(DatasetVersion, id=version_id, dataset=dataset)

    can_restore = (
        dataset.is_owned_by(request.user)
        or has_scoped_permission(request.user, "dataset.version.restore", "dataset", dataset.id)
        or has_scoped_permission(request.user, "dataset.edit", "dataset", dataset.id)
    )
    if not can_restore:
        return Response({"detail": "You don't have permission to restore versions for this dataset."}, status=403)

    from .models import DatasetFile

    DatasetFile.objects.filter(dataset=dataset).update(file_key=version.file_key)
    bump_version_and_notify(dataset, changed_by=request.user)
    restored = DatasetVersion.objects.create(
        dataset=dataset,
        version_number=dataset.version,
        file_key=version.file_key,
        source=DatasetVersion.Source.OWNER_EDIT,
        changed_by=request.user,
        change_summary={
            "restored_from_version": version.version_number,
            "restored_from_id": str(version.id),
        },
    )
    log_activity(
        user=request.user,
        action="dataset_version_restored",
        target_object=f"Dataset:{dataset.id}",
        ip_address=get_client_ip(request),
        extra={"restored_from_version": version.version_number, "new_version": restored.version_number},
    )
    return Response(DatasetVersionSerializer(restored).data, status=201)

def _download_to_tmp(file_key):
    local_path = f"/tmp/{uuid_lib.uuid4().hex}"
    download_to_file(file_key, local_path)
    return local_path


def _build_proposed_metadata(dataset, request_data):
    if not hasattr(dataset, "metadata"):
        return {}

    changed = {}
    current = dataset.metadata

    for field in SHARED_EDITABLE_METADATA_FIELDS:
        new_value = request_data.get(field)
        old_value = getattr(current, field, None)

        if new_value is not None and str(new_value) != str(old_value):
            changed[field] = {
                "old": old_value,
                "new": new_value,
            }

    return changed


OWNER_EDITABLE_FIELDS = (
    "title",
    "visibility",
    "license",
    "license_rights_confirmed",
    "license_custom_terms",
)
SHARED_EDITABLE_METADATA_FIELDS = (
    "description",
    "keywords",
    "category_id",
    "sponsor_or_grant",
    "related_resources",
    "geographic_coverage",
    "temporal_coverage",
    "has_header",
    "has_missing_values",
    "instances_represent",
    "collection_method",
    "recommended_data_splits",
    "sensitive_data_disclosure",
    "data_preprocessing",
    "citation_notes",
)


@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def update_dataset(request, dataset_id):
    """Owner / dataset.edit can change title/visibility/license. Contributors with
    edit rights, dataset.edit, or dataset.metadata.edit can change descriptive
    metadata. Content uploads also accept dataset.upload / dataset.version.create."""
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    if dataset.published_release_id:
        semantic_fields = {
            "title", "category_id", "category",
            "geographic_coverage", "temporal_coverage",
            "instances_represent", "collection_method", "data_preprocessing",
            "recommended_data_splits", "sensitive_data_disclosure",
            "has_header", "has_missing_values",
            "language_ids", "characteristic_ids", "keyword_ids", "keywords",
            "citation_notes", "collaborators_text", "sponsor_or_grant",
            "related_resources", "doi_citation", "upload_session_id",
            "creator", "contributors",
        }
        blocked = sorted(semantic_fields.intersection(request.data.keys()))
        if blocked:
            return Response(
                {
                    "detail": (
                        "Published V2 content cannot be changed through the direct update endpoint. "
                        "Create a dataset proposal and publish a new immutable release instead."
                    ),
                    "proposal_required_fields": blocked,
                },
                status=409,
            )
    is_owner = dataset.is_owned_by(request.user)
    has_explicit_edit = has_scoped_permission(request.user, "dataset.edit", "dataset", dataset.id)
    has_metadata_edit = has_scoped_permission(request.user, "dataset.metadata.edit", "dataset", dataset.id)
    contributor = Contributor.objects.filter(dataset=dataset, user=request.user).first()
    contributor_can_edit = bool(contributor and contributor.can_edit())
    can_edit_core = is_owner or has_explicit_edit
    can_edit_metadata = can_edit_core or has_metadata_edit or contributor_can_edit
    can_upload_content = (
        can_edit_core
        or contributor_can_edit
        or has_scoped_permission(request.user, "dataset.upload", "dataset", dataset.id)
        or has_scoped_permission(request.user, "dataset.version.create", "dataset", dataset.id)
        or CanUploadDatasets().has_permission(request, None)
    )

    wants_core = any(field in request.data for field in OWNER_EDITABLE_FIELDS)
    wants_metadata = (
        any(field in request.data for field in SHARED_EDITABLE_METADATA_FIELDS)
        or "category_id" in request.data
        or "category" in request.data
        or "language_ids" in request.data
        or "characteristic_ids" in request.data
    )
    wants_upload = "upload_session_id" in request.data

    if wants_core and not can_edit_core:
        return Response({"detail": "You don't have permission to change title or visibility."}, status=403)
    if not is_owner and "visibility" in request.data:
        return Response({"detail": "Only the dataset owner can change visibility."}, status=403)
    if wants_metadata and not can_edit_metadata:
        return Response({"detail": "You don't have permission to edit this dataset's metadata."}, status=403)
    if wants_upload and not can_upload_content:
        return Response({"detail": "You don't have permission to upload content for this dataset."}, status=403)
    if not (wants_core or wants_metadata or wants_upload):
        if not (can_edit_core or can_edit_metadata or can_upload_content):
            return Response({"detail": "You don't have permission to update this dataset."}, status=403)

    if "visibility" in request.data:
        if dataset.published_release_id or dataset.status != Dataset.Status.DRAFT:
            return Response(
                {
                    "detail": (
                        "Direct modification of visibility via the update endpoint is not allowed for published or submitted datasets. "
                        "Use the dedicated visibility endpoint (/api/datasets/{id}/visibility/) "
                        "with an authorized justification."
                    )
                },
                status=400,
            )
        if request.data["visibility"] not in Dataset.Visibility.values:
            return Response(
                {"detail": f"visibility must be one of: {', '.join(Dataset.Visibility.values)}."}, status=400,
            )

    changed_fields = []
    with transaction.atomic():
        dataset = Dataset.objects.select_for_update().get(pk=dataset_id)
        before_snapshot = None
        if dataset.published_release_id:
            from copy import deepcopy
            from .services.snapshots import current_published_metadata_snapshot
            before_snapshot = deepcopy(current_published_metadata_snapshot(dataset))

        if can_edit_core and wants_core:
            core_fields = OWNER_EDITABLE_FIELDS if is_owner else ("title",)
            owner_changed = []
            for field in core_fields:
                if field in request.data:
                    setattr(dataset, field, request.data[field])
                    owner_changed.append(field)
                    changed_fields.append(field)
            if owner_changed:
                dataset.save(update_fields=owner_changed)

        metadata = None
        metadata_data = {}
        if can_edit_metadata:
            from apps.metadata.models import Metadata, Category
            metadata = Metadata.objects.filter(dataset=dataset).first()
            if not metadata:
                default_cat = Category.objects.filter(status=Category.Status.APPROVED).first()
                if default_cat:
                    metadata = Metadata.objects.create(dataset=dataset, category=default_cat)

            if metadata:
                metadata = type(metadata).objects.select_for_update().get(pk=metadata.pk)
                metadata_data = {
                    field: request.data[field]
                    for field in SHARED_EDITABLE_METADATA_FIELDS
                    if field in request.data
                }
                category_raw = request.data.get("category_id") or request.data.get("category")
                if category_raw is not None:
                    cat_pk = category_raw.get("id") if isinstance(category_raw, dict) else category_raw
                    category = get_object_or_404(
                        Category,
                        id=cat_pk,
                        status=Category.Status.APPROVED,
                    )
                    metadata_data["category"] = category.pk

                if metadata_data:
                    metadata_serializer = MetadataSerializer(
                        metadata,
                        data=metadata_data,
                        partial=True,
                    )
                    metadata_serializer.is_valid(raise_exception=True)
                    metadata_serializer.save()
                    changed_fields.extend(metadata_data.keys())

                if "language_ids" in request.data:
                    from apps.metadata.models import Language
                    metadata.languages.set(
                        Language.objects.filter(
                            id__in=request.data["language_ids"],
                            status=Language.Status.APPROVED,
                        )
                    )
                    changed_fields.append("languages")

                if "characteristic_ids" in request.data:
                    from apps.metadata.models import DatasetCharacteristic
                    metadata.characteristics.set(
                        DatasetCharacteristic.objects.filter(
                            id__in=request.data["characteristic_ids"],
                            status=DatasetCharacteristic.Status.APPROVED,
                        )
                    )
                    changed_fields.append("characteristics")

        if changed_fields and before_snapshot is not None:
            from copy import deepcopy
            from .services.snapshots import generate_metadata_snapshot
            live_snapshot = generate_metadata_snapshot(dataset)
            after_snapshot = deepcopy(before_snapshot)
            direct_correction_paths = {
                "title": ("title",),
                "description": ("description",),
                "keywords": ("keywords",),
                "sponsor_or_grant": ("citation", "sponsor_or_grant"),
                "related_resources": ("resources", "related_resources"),
                "has_header": ("methodology", "has_header"),
                "has_missing_values": ("methodology", "has_missing_values"),
                "recommended_data_splits": ("methodology", "recommended_data_splits"),
                "sensitive_data_disclosure": ("methodology", "sensitive_data_disclosure"),
                "citation_notes": ("citation", "citation_notes"),
            }
            for field in changed_fields:
                path = direct_correction_paths.get(field)
                if not path:
                    continue
                source = live_snapshot
                target = after_snapshot
                for part in path[:-1]:
                    source = source.get(part, {})
                    target = target.setdefault(part, {})
                target[path[-1]] = source.get(path[-1])
            audited_fields = sorted(set(changed_fields).intersection(direct_correction_paths))
            if before_snapshot != after_snapshot and audited_fields:
                MetadataEditAudit.objects.create(
                    dataset=dataset,
                    actor=request.user,
                    changed_fields=audited_fields,
                    before_snapshot=before_snapshot,
                    after_snapshot=after_snapshot,
                )

        if changed_fields:
            log_activity(
                user=request.user, action="dataset_metadata_updated",
                target_object=f"Dataset:{dataset.id}", ip_address=get_client_ip(request),
                extra={"fields_changed": changed_fields},
            )

    if wants_upload:
        current_file = dataset.files.latest("uploaded_at")
        try:
            new_dataset_file = finalize_upload(
                dataset_id=dataset_id, upload_session_id=request.data["upload_session_id"],
                uploader=request.user, original_filename=request.data.get("filename", "update"),
                declared_file_type=request.data.get("file_type", current_file.file_type),
            )
        except UploadTooLargeError:
            return Response({"detail": "File exceeds size limit."}, status=413)

        new_file_key = new_dataset_file.file_key
        old_local = _download_to_tmp(current_file.file_key)
        new_local = _download_to_tmp(new_file_key)
        diff_pct, summary = compute_diff(old_local, new_local, current_file.file_type)
        for p in (old_local, new_local):
            if os.path.exists(p):
                os.remove(p)

        source = (
            PendingContentUpdate.Source.OWNER_EDIT if dataset.owner_id == request.user.id
            else PendingContentUpdate.Source.CONTRIBUTOR_EDIT
        )
        result = route_change(
            dataset=dataset, source=source, submitted_by=request.user,
            new_file_key=new_file_key, diff_percentage=diff_pct, change_summary=summary,
            proposed_metadata=_build_proposed_metadata(dataset, request.data),
            ip_address=get_client_ip(request),
        )
        new_dataset_file.delete()
        return Response(result, status=202 if result["status"] == "pending_review" else 200)

    return Response(
        DatasetSerializer(dataset, context={"request": request}).data,
        status=200,
    )


@api_view(["POST", "PATCH"])
@permission_classes([IsAuthenticated])
def change_dataset_visibility(request, dataset_id):
    """
    Operational metadata update for dataset visibility.
    Validates visibility transitions, requires a non-empty reason,
    enforces authorization rules, records audit logs, and applies immediately.
    """
    dataset = get_object_or_404(Dataset, pk=dataset_id, is_active=True)
    new_visibility = request.data.get("visibility")
    reason = (request.data.get("reason") or "").strip()

    if not new_visibility or new_visibility not in Dataset.Visibility.values:
        return Response(
            {"detail": f"visibility must be one of: {', '.join(Dataset.Visibility.values)}."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if dataset.status in (Dataset.Status.PENDING, Dataset.Status.CHANGES_REQUESTED):
        return Response(
            {
                "detail": (
                    f"Dataset visibility cannot be changed while it is under peer review ({dataset.status}). "
                    "Wait for reviewer moderation to conclude."
                )
            },
            status=status.HTTP_400_BAD_REQUEST,
        )

    current_visibility = dataset.visibility
    if new_visibility == current_visibility:
        return Response(
            {"detail": f"Dataset visibility is already '{current_visibility}'."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    if not reason or len(reason) < 5:
        return Response(
            {"detail": "A documented reason is required (at least 5 characters) to change dataset visibility."},
            status=status.HTTP_400_BAD_REQUEST,
        )

    profile = getattr(request.user, "profile", None)
    is_admin = bool(request.user.is_superuser or request.user.is_staff or (profile and profile.has_role("admin")))
    is_owner = dataset.owner_id == request.user.id
    is_coauthor_editor = dataset.contributors.filter(
        user=request.user,
        contributor_type=Contributor.ContributorType.CO_AUTHOR,
        permission="edit",
    ).exists()

    # Rule: Public -> Private / Restricted requires dataset OWNER or Admin authorization
    if current_visibility == Dataset.Visibility.PUBLIC:
        if not (is_owner or is_admin):
            return Response(
                {"detail": "Only the dataset owner or an administrator can transition a public dataset to private or restricted."},
                status=status.HTTP_403_FORBIDDEN,
            )
    else:
        # Private <-> Restricted, or Private/Restricted -> Public: Owner, co-author with edit permission, or admin
        if not (is_owner or is_coauthor_editor or is_admin):
            return Response(
                {"detail": "You do not have permission to change this dataset's visibility."},
                status=status.HTTP_403_FORBIDDEN,
            )

    with transaction.atomic():
        dataset = Dataset.objects.select_for_update().get(pk=dataset.pk)
        old_vis = dataset.visibility
        dataset.visibility = new_visibility
        dataset.save(update_fields=["visibility", "updated_at"])

        log_activity(
            user=request.user,
            action="dataset_visibility_changed",
            target_object=f"Dataset:{dataset.id}",
            ip_address=get_client_ip(request),
            extra={
                "from_visibility": old_vis,
                "to_visibility": new_visibility,
                "reason": reason,
                "dataset_title": dataset.title,
                "is_published": bool(dataset.published_release_id),
            },
        )

        if dataset.owner_id != request.user.id:
            notify(
                user=dataset.owner,
                notification_type=Notification.NotificationType.DATASET_APPROVED if new_visibility == Dataset.Visibility.PUBLIC else Notification.NotificationType.SYSTEM_ANNOUNCEMENT,
                message=f'Visibility for dataset "{dataset.title}" was changed from {old_vis} to {new_visibility} by {request.user.email}. Reason: {reason}',
                dataset=dataset,
                link_path=f"/datasets/{dataset.id}",
            )

    return Response(
        DatasetSerializer(dataset, context={"request": request}).data,
        status=status.HTTP_200_OK,
    )




@api_view(["POST"])
@permission_classes([IsAuthenticated, IsDatasetOwner])
def decide_revision_request(request, request_id):
    from .models import RevisionRequest
    from .services.revisions import owner_decide_revision_request
    revision_request = get_object_or_404(RevisionRequest, id=request_id)
    decision = request.data.get("decision")
    if decision not in ("approve", "reject"):
        return Response({"detail": "decision must be 'approve' or 'reject'."}, status=400)

    result = owner_decide_revision_request(revision_request, approve=(decision == "approve"))
    return Response(result, status=200)

@api_view(["POST"])
@permission_classes([IsAuthenticated])
def request_revision_permission(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    if dataset.is_owned_by(request.user) or Contributor.objects.filter(dataset=dataset, user=request.user).exists():
        return Response({"detail": "You already have edit access to this dataset."}, status=400)

    reason = (request.data.get("reason") or "").strip()
    if not reason:
        return Response({"detail": "Please describe why you want to propose a change."}, status=400)

    additional_justification = ""
    if dataset.visibility == Dataset.Visibility.RESTRICTED:
        additional_justification = (request.data.get("additional_justification") or "").strip()
        if not additional_justification:
            return Response(
                {"detail": "Restricted datasets require the additional justification form."}, status=400,
            )


    req = create_request(dataset, request.user, reason, additional_justification)
    return Response({"status": "pending", "request_id": req.id}, status=201)



@api_view(["POST"])
@permission_classes([IsAuthenticated])
def propose_revision(request, dataset_id):
    """Phase 2: actually submitting the change, only allowed once Phase 1
    (RevisionRequest) has been approved for this user+dataset, and the
    submitter's profile is complete."""
    from .services.revisions import has_revision_permission, consume_revision_permission

    dataset = get_object_or_404(Dataset, id=dataset_id)

    can_propose = (
        dataset.is_owned_by(request.user)
        or CanUploadDatasets().has_permission(request, None)
        or has_scoped_permission(request.user, "dataset.upload", "dataset", dataset.id)
        or has_scoped_permission(request.user, "dataset.version.create", "dataset", dataset.id)
    )
    if not can_propose:
        return Response({"detail": "You don't have permission to propose a revision for this dataset."}, status=403)

    if not request.user.profile.is_profile_complete():
        return Response({"detail": "Please complete your profile before proposing a change."}, status=403)

    if not has_revision_permission(dataset, request.user):
        return Response({"detail": "You need reviewer-committee approval before proposing a change to this dataset."}, status=403)

    submitter_message = (request.data.get("submitter_message") or "").strip()
    if not submitter_message:
        return Response({"detail": "Please describe what you changed and why."}, status=400)

    current_file = dataset.files.latest("uploaded_at")
    try:
        new_dataset_file = finalize_upload(
            dataset_id=dataset_id, upload_session_id=request.data["upload_session_id"],
            uploader=request.user, original_filename=request.data["filename"],
            declared_file_type=request.data.get("file_type", current_file.file_type),
        )
    except UploadTooLargeError:
        return Response({"detail": "File exceeds size limit."}, status=413)

    new_file_key = new_dataset_file.file_key
    old_local = _download_to_tmp(current_file.file_key)
    new_local = _download_to_tmp(new_file_key)
    diff_pct, summary = compute_diff(old_local, new_local, current_file.file_type)
    for p in (old_local, new_local):
        if os.path.exists(p):
            os.remove(p)

    result = route_change(
        dataset=dataset, source=PendingContentUpdate.Source.REVISION, submitted_by=request.user,
        new_file_key=new_file_key, diff_percentage=diff_pct, change_summary=summary,
        proposed_metadata=_build_proposed_metadata(dataset, request.data),
    )
    new_dataset_file.delete()
    consume_revision_permission(dataset, request.user)
    return Response(result, status=202 if result["status"] == "pending_review" else 200)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def toggle_watch(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    watcher, created = DatasetWatcher.objects.get_or_create(dataset=dataset, user=request.user)
    if not created:
        watcher.delete()
        return Response({"watching": False})
    return Response({"watching": True}, status=201)

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def content_update_comparison(request, update_id):
    update = get_object_or_404(PendingContentUpdate.objects.select_related("dataset", "submitted_by"), id=update_id)
    is_reviewer = (
        has_scoped_permission(request.user, "dataset.approve")
        or has_scoped_permission(request.user, "user.manage")
    )
    if not (update.dataset.is_owned_by(request.user) or is_reviewer):
        return Response({"detail": "You don't have permission to view this."}, status=403)

    current_file = update.dataset.files.latest("uploaded_at")
    return Response({
        "dataset_title": update.dataset.title,
        "submitted_by": update.submitted_by.profile.full_name if update.submitted_by else None,
        "submitted_at": update.created_at,
        "source": update.source,
        "ai_change_summary": update.change_summary,
        "diff_percentage": update.diff_percentage,
        "previous_download_url": presigned_download_url(current_file.file_key),
        "new_download_url": presigned_download_url(update.new_file_key),
        "metadata_diff": update.proposed_metadata,
        "status": update.status,
        "approve_votes": update.votes.filter(vote="approve").count(),
        "reject_votes": update.votes.filter(vote="reject").count(),
    })




@api_view(["POST"])
@permission_classes([IsAuthenticated])
def toggle_bookmark(request, dataset_id):
    """Toggle: bookmarks it if not already bookmarked, removes it if it is."""
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    bookmark, created = Bookmark.objects.get_or_create(user=request.user, dataset=dataset)
    if not created:
        bookmark.delete()
        return Response({"bookmarked": False}, status=200)
    return Response({"bookmarked": True}, status=201)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def my_bookmarks(request):
    qs = (
        Dataset.objects
        .filter(bookmarked_by__user=request.user, is_active=True)
        .prefetch_related("files", "contributors")
        .order_by("-bookmarked_by__created_at")
    )
    return Response(DatasetSerializer(qs, many=True).data)

@api_view(["DELETE"])
@permission_classes([IsAuthenticated, IsDatasetOwnerOrScopedDelete])
def soft_delete_dataset(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    dataset.is_active = False
    dataset.save(update_fields=["is_active"])
    log_activity(
        user=request.user, action="dataset_soft_deleted",
        target_object=f"Dataset:{dataset.id}", ip_address=get_client_ip(request),
    )
    return Response(status=204)

@api_view(["PATCH"])
@permission_classes([IsAuthenticated])
def update_contributor_type(request, dataset_id, contributor_id):
    dataset = get_object_or_404(Dataset, id=dataset_id)
    if dataset.owner_id != request.user.id:
        return Response({"detail": "Only the original dataset owner can change contributor roles."}, status=403)

    contributor = get_object_or_404(Contributor, id=contributor_id, dataset=dataset)

    update_fields = []

    if "contributor_type" in request.data:
        new_type = request.data.get("contributor_type")
        if new_type not in (Contributor.ContributorType.OWNER, Contributor.ContributorType.CO_AUTHOR):
            return Response(
                {"detail": "contributor_type must be 'owner' or 'co_author'."}, status=400
            )
        contributor.contributor_type = new_type
        update_fields.append("contributor_type")

    if "permission" in request.data:
        from .models import PermissionLevel
        new_permission = request.data.get("permission")
        if new_permission not in PermissionLevel.values:
            return Response({"detail": "permission must be 'edit' or 'view'."}, status=400)
        contributor.permission = new_permission
        update_fields.append("permission")

    if not update_fields:
        return Response({"detail": "Nothing to update."}, status=400)

    contributor.save(update_fields=update_fields)
    return Response({
        "status": "updated",
        "contributor_type": contributor.contributor_type,
        "permission": contributor.permission,
    })


@api_view(["DELETE"])
@permission_classes([IsAuthenticated])
def remove_contributor(request, dataset_id, contributor_id):
    dataset = get_object_or_404(Dataset, id=dataset_id)
    if dataset.owner_id != request.user.id:
        return Response({"detail": "Only the original dataset owner can remove contributors."}, status=403)

    contributor = get_object_or_404(Contributor, id=contributor_id, dataset=dataset)
    contributor.delete()
    return Response(status=204)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def request_archive_dataset(request, dataset_id):
    from apps.admin_panel.models import DatasetArchiveRequest
    from .services.archiving import request_archive

    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)

    if dataset.owner_id != request.user.id:
        return Response({"detail": "Only the dataset owner can request archiving."}, status=403)

    if dataset.status != Dataset.Status.PUBLISHED:
        return Response({"detail": "Only published datasets can be archived."}, status=400)

    if dataset.is_archived:
        return Response({"detail": "This dataset is already archived."}, status=400)

    if DatasetArchiveRequest.objects.filter(dataset=dataset, status="pending").exists():
        return Response({"detail": "An archive request is already pending for this dataset."}, status=400)

    reason_category = (request.data.get("reason_category") or "").strip()
    if reason_category not in DatasetArchiveRequest.ReasonCategory.values:
        return Response({"detail": f"reason_category must be one of: {', '.join(DatasetArchiveRequest.ReasonCategory.values)}."}, status=400)

    reason = (request.data.get("reason") or "").strip()
    if not reason:
        return Response({"detail": "A reason is required to request archiving."}, status=400)

    archive_request = request_archive(dataset, request.user, reason_category, reason)
    return Response({"status": "pending", "request_id": archive_request.id}, status=201)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def request_unarchive_dataset(request, dataset_id):
    from apps.admin_panel.models import DatasetUnarchiveRequest
    from .services.archiving import request_unarchive

    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True, is_archived=True)

    if DatasetUnarchiveRequest.objects.filter(dataset=dataset, status="pending").exists():
        return Response({"detail": "An unarchive request is already pending for this dataset."}, status=400)

    intended_use = (request.data.get("intended_use") or "").strip()
    if intended_use not in DatasetUnarchiveRequest.IntendedUse.values:
        return Response({"detail": f"intended_use must be one of: {', '.join(DatasetUnarchiveRequest.IntendedUse.values)}."}, status=400)

    reason = (request.data.get("reason") or "").strip()
    if not reason:
        return Response({"detail": "A reason is required to request restoring this dataset."}, status=400)

    unarchive_request = request_unarchive(dataset, request.user, intended_use, reason)
    return Response({"status": "pending", "request_id": unarchive_request.id}, status=201)

@api_view(["GET"])
@permission_classes([IsAuthenticated])
def archived_datasets(request):
    """The 'Archived' sidebar listing — any authenticated user can browse
    archived datasets to find something worth requesting restoration for."""
    qs = (
        Dataset.objects
        .filter(is_archived=True, is_active=True)
        .prefetch_related("files", "contributors")
        .order_by("-archived_at")
    )
    return Response(DatasetSerializer(qs, many=True).data)



@api_view(["GET"])
@permission_classes([AllowAny])
def licensing_options(request):
    from apps.datasets.licensing import get_supported_licenses, get_system_default_license
    return Response({
        "supported_licenses": get_supported_licenses(),
        "default_license": get_system_default_license(),
    }, status=200)
