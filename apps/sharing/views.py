from django.contrib.auth import get_user_model
from django.db import models as django_models, transaction
from django.shortcuts import get_object_or_404
from rest_framework.decorators import api_view, permission_classes
from rest_framework.permissions import IsAuthenticated
from rest_framework.response import Response


from apps.accounts.models import ActivityLog
from apps.datasets.licensing import (
    get_dataset_license_context,
    has_user_accepted_license,
    is_dataset_license_restricted,
    record_license_acceptance,
)
from apps.datasets.models import Dataset, DatasetRelease, Contributor, DatasetInvitation, PermissionLevel
from apps.datasets.permissions import IsDatasetOwner, can_access_private_dataset
from apps.datasets.services.storage import presigned_download_url
from apps.datasets.services.invitations import create_invitation, accept_invitation
from apps.notifications.services import notify
from apps.notifications.models import Notification
from apps.access_control.models import AccessRequest, AccessRequestPermission, Permission
from apps.access_control.services import (
    _system_grant_user,
    grant_to_user,
    has_permission as has_scoped_permission,
)

from .models import UsabilityFormResponse, RestrictedAccessJustification, DatasetAccessRequest, SharePermission
from .serializers import RequestAccessSerializer
from apps.accounts.utils import is_institutional_email
from .services import (
    user_can_freely_download, user_can_access_dataset, user_meets_access_requirements,
    claim_share_access,
)

User = get_user_model()

_LEGACY_REVIEW_GONE = {
    "detail": "Access request reviews moved to /api/access-control/requests/",
}


def _download_action_for(user, dataset, is_reviewer=False):
    if dataset.owner_id == user.id:
        return "owner_download"
    if has_scoped_permission(user, "user.manage"):
        return "admin_download"
    if is_reviewer:
        return "reviewer_download"
    if Contributor.objects.filter(dataset=dataset, user=user).exists():
        return "contributor_download"
    return "dataset_download"


def _license_log_extra(dataset, release=None, **more):
    ctx = get_dataset_license_context(dataset, release=release)
    extra = {
        "license_key": ctx["key"],
        "license_name": ctx.get("name", ""),
        "is_restricted": ctx["is_restricted"],
    }
    extra.update(more)
    return extra, ctx


def _parse_bool_flag(raw):
    if raw is None:
        return None
    if isinstance(raw, bool):
        return raw
    s = str(raw).strip().lower()
    if s in {"1", "true", "yes", "on"}:
        return True
    if s in {"0", "false", "no", "off"}:
        return False
    return None


def _ensure_license_acceptance(request, dataset, *, release=None, context="download"):
    """Enforce and record license acceptance when required or explicitly provided."""
    ctx = get_dataset_license_context(dataset, release=release)
    raw_flag = (
        request.data.get("license_accepted")
        if hasattr(request, "data") and isinstance(request.data, dict) and "license_accepted" in request.data
        else request.query_params.get("license_accepted")
    )
    accepted_flag = _parse_bool_flag(raw_flag)
    ip = request.META.get("REMOTE_ADDR", "unknown")

    if accepted_flag is False:
        return Response(
            {
                "detail": "You must accept the dataset license terms before proceeding.",
                "code": "license_acceptance_required",
                "license": ctx,
            },
            status=403,
        )

    if accepted_flag is True:
        record_license_acceptance(
            request.user, dataset, release=release, context=context, ip_address=ip,
        )
        return None

    if has_user_accepted_license(request.user, dataset, release=release):
        return None

    # Owners confirmed license rights at submission; non-owners must accept
    # restricted or custom-term licenses explicitly before downloading/claiming.
    if not dataset.is_owned_by(request.user) and (
        ctx["is_restricted"] or bool((ctx.get("custom_terms") or "").strip())
    ):
        return Response(
            {
                "detail": "You must accept the dataset license terms before downloading or accessing this dataset.",
                "code": "license_acceptance_required",
                "license": ctx,
            },
            status=403,
        )
    return None


def _download_url_response(request, dataset, is_reviewer=False):
    if dataset.current_version is None:
        return Response({"detail": "This dataset has no published file yet."}, status=404)

    license_extra, license_ctx = _license_log_extra(dataset)
    ActivityLog.objects.create(
        user=request.user,
        action=_download_action_for(request.user, dataset, is_reviewer=is_reviewer),
        target_object=f"Dataset:{dataset.id}",
        ip_address=request.META.get("REMOTE_ADDR", "unknown"),
        extra=license_extra,
    )
    Dataset.objects.filter(id=dataset.id).update(download_count=django_models.F("download_count") + 1)

    return Response({
        "download_url": presigned_download_url(dataset.current_version.file_key),
        "license": license_ctx,
        "citation_url": f"/api/datasets/{dataset.id}/citation/download/?format=txt",
    })


def _actor_can_grant_dataset_access(actor, dataset):
    return has_scoped_permission(actor, "user.permission.grant") and (
        has_scoped_permission(actor, "user.manage")
        or has_scoped_permission(actor, "dataset.download", "dataset", dataset.id)
    )


def _grant_view_and_download(actor, user, dataset, expires_at=None):
    for code in ("dataset.view", "dataset.download"):
        permission = Permission.objects.get(pk=code)
        try:
            grant_to_user(actor, user, permission, "dataset", dataset.id, expires_at=expires_at)
        except PermissionError:
            _system_grant_user(user, code, "dataset", dataset.id, expires_at=expires_at, actor=actor)
        except ValueError:
            # Active grant already exists — treat as success.
            pass


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def download_dataset(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    scoped_download = has_scoped_permission(request.user, "dataset.download", "dataset", dataset.id)
    is_manager = has_scoped_permission(request.user, "user.manage")
    if (
        dataset.visibility == Dataset.Visibility.PRIVATE
        and dataset.owner_id != request.user.id
        and not scoped_download
        and not is_manager
    ):
        return Response({"detail": "You don't have access to this dataset."}, status=403)

    if not user_meets_access_requirements(request.user):
        return Response(
            {"detail": "Please complete your profile before downloading datasets."}, status=403,
        )

    is_reviewer = has_scoped_permission(request.user, "dataset.approve")
    is_free_access = user_can_freely_download(request.user, dataset)

    can_download = is_free_access or scoped_download or is_manager
    if not can_download:
        return Response({"detail": "You don't have access to this dataset."}, status=403)

    license_error = _ensure_license_acceptance(request, dataset, context="download")
    if license_error is not None:
        return license_error

    return _download_url_response(request, dataset, is_reviewer=is_reviewer)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def download_dataset_release(request, dataset_id, release_id):
    """Download the immutable files belonging to a published V2 release."""
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    release = get_object_or_404(
        DatasetRelease,
        id=release_id,
        dataset=dataset,
        status=DatasetRelease.Status.PUBLISHED,
    )
    is_private = dataset.visibility == Dataset.Visibility.PRIVATE
    has_private_access = is_private and can_access_private_dataset(request.user, dataset)
    if is_private and not has_private_access:
        return Response({"detail": "You don't have access to this dataset."}, status=403)
    if not has_private_access and not user_meets_access_requirements(request.user):
        return Response(
            {"detail": "Please complete your profile before downloading datasets."}, status=403,
        )

    is_free_access = user_can_freely_download(request.user, dataset)
    share = SharePermission.objects.filter(
        dataset=dataset, shared_with_user=request.user,
    ).first()
    has_active_share = bool(share and share.is_active_grant())
    scoped_download = has_scoped_permission(
        request.user, "dataset.download", "dataset", dataset.id,
    )
    if not (has_private_access or is_free_access or has_active_share or scoped_download):
        return Response({"detail": "You don't have access to this dataset."}, status=403)

    license_error = _ensure_license_acceptance(
        request, dataset, release=release, context="download",
    )
    if license_error is not None:
        return license_error

    files = [
        {
            "logical_file_id": str(entry.logical_file_id),
            "filename": entry.stored_object.original_filename,
            "download_url": presigned_download_url(entry.stored_object.storage_key),
        }
        for entry in release.files.select_related("stored_object").order_by("display_order", "id")
    ]
    if not files:
        return Response({"detail": "This release has no published files."}, status=404)
    license_extra, license_ctx = _license_log_extra(
        dataset, release=release, release_version=release.version,
    )
    ActivityLog.objects.create(
        user=request.user,
        action=_download_action_for(request.user, dataset),
        target_object=f"DatasetRelease:{release.id}",
        ip_address=request.META.get("REMOTE_ADDR", "unknown"),
        extra=license_extra,
    )
    Dataset.objects.filter(id=dataset.id).update(
        download_count=django_models.F("download_count") + 1,
    )
    return Response({
        "release": release.version,
        "files": files,
        "license": license_ctx,
        "citation_file": {
            "filename": "CITATION.txt",
            "download_url": f"/api/datasets/{dataset.id}/citation/download/?release_id={release.id}&format=txt",
            "bibtex_url": f"/api/datasets/{dataset.id}/citation/download/?release_id={release.id}&format=bibtex",
            "ris_url": f"/api/datasets/{dataset.id}/citation/download/?release_id={release.id}&format=ris",
        },
        "package_download_url": f"/api/sharing/{dataset.id}/releases/{release.id}/package/",
    })


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def request_share_access(request, dataset_id):
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    if dataset.visibility == Dataset.Visibility.PRIVATE:
        return Response({"detail": "This dataset is private."}, status=404)

    serializer = RequestAccessSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    UsabilityFormResponse.objects.create(
        dataset=dataset, user=request.user, purpose=serializer.validated_data["purpose"],
    )

    is_restricted_license = is_dataset_license_restricted(dataset)
    if _parse_bool_flag(request.data.get("license_accepted")) is False:
        return Response(
            {
                "detail": "You must accept the dataset license terms before requesting access.",
                "code": "license_acceptance_required",
                "license": get_dataset_license_context(dataset),
            },
            status=403,
        )
    if _parse_bool_flag(request.data.get("license_accepted")) is True:
        record_license_acceptance(
            request.user,
            dataset,
            context="share_request",
            ip_address=request.META.get("REMOTE_ADDR", "unknown"),
        )

    if dataset.visibility == Dataset.Visibility.PUBLIC and not is_restricted_license:
        if not user_meets_access_requirements(request.user):
            return Response(
                {"detail": "Please complete your profile before accessing this dataset."}, status=403,
            )
        for code in ("dataset.view", "dataset.download"):
            _system_grant_user(request.user, code, "dataset", dataset.id, actor=None)
        response = _download_url_response(request, dataset)
        if response.status_code != 200:
            return response
        response.data["status"] = "approved"
        response.data["share_ready"] = True
        return response

    if not request.user.profile.is_profile_complete():
        return Response(
            {"detail": "Please complete your profile before requesting access to a restricted dataset."},
            status=403,
        )

    justification_text = (serializer.validated_data.get("justification") or "").strip()
    if not justification_text:
        return Response({"detail": "Please complete the restricted-access justification form."}, status=400)

    purpose = serializer.validated_data["purpose"]
    justification = f"{purpose}\n\n{justification_text}".strip()
    RestrictedAccessJustification.objects.create(
        dataset=dataset, requester=request.user, justification=justification_text,
    )
    with transaction.atomic():
        access_request = AccessRequest.objects.create(
            requester=request.user,
            kind=AccessRequest.Kind.PERMISSION,
            resource_type="dataset",
            resource_id=dataset.id,
            justification=justification,
        )
        AccessRequestPermission.objects.bulk_create([
            AccessRequestPermission(request=access_request, permission_id="dataset.view"),
            AccessRequestPermission(request=access_request, permission_id="dataset.download"),
        ])

    license_extra, license_ctx = _license_log_extra(
        dataset, request_id=str(access_request.id),
    )
    ActivityLog.objects.create(
        user=request.user,
        action="access_requested",
        target_object=f"Dataset:{dataset.id}",
        ip_address=request.META.get("REMOTE_ADDR", "unknown"),
        extra=license_extra,
    )

    notify(
        user=dataset.owner, notification_type=Notification.NotificationType.ACCESS_REQUEST,
        message=(
            f'{request.user.profile.full_name} requested sharing access to your dataset '
            f'"{dataset.title}". Review it in Access Management.'
        ),
        dataset=dataset, link_path=f"/access-management/requests/{access_request.id}",
    )
    return Response({"status": "pending", "request_id": access_request.id, "license": license_ctx})


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def share_with_user(request, dataset_id):
    """Grant access to an existing user when authorized, or create a claim-token
    invite via DatasetAccessRequest when the email has no account yet."""
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    if not user_can_access_dataset(request.user, dataset):
        return Response({"detail": "You don't have access to this dataset to share it."}, status=403)

    recipient_email = (request.data.get("email") or "").strip().lower()
    if not recipient_email:
        return Response({"detail": "email is required."}, status=400)
    if not is_institutional_email(recipient_email):
        return Response({"detail": "You can only share datasets with an AASTU email address."}, status=400)

    recipient = User.objects.filter(email__iexact=recipient_email).first()
    if recipient and recipient.id == request.user.id:
        return Response({"detail": "You can't share a dataset with yourself."}, status=400)

    if dataset.visibility == Dataset.Visibility.PRIVATE:
        return Response({"detail": "Private datasets can't be shared."}, status=403)

    is_restricted_dataset = (
        dataset.visibility == Dataset.Visibility.RESTRICTED
        or is_dataset_license_restricted(dataset)
    )
    if is_restricted_dataset and not (
        dataset.is_owned_by(request.user)
        or has_scoped_permission(request.user, "user.manage")
    ):
        return Response(
            {"detail": "Only the dataset owner or an administrator can share a restricted dataset."},
            status=403,
        )

    serializer = RequestAccessSerializer(data=request.data)
    serializer.is_valid(raise_exception=True)

    justification_text = (serializer.validated_data.get("justification") or "").strip()
    if is_restricted_dataset and not justification_text:
        return Response(
            {"detail": "Please complete the restricted-access justification form."},
            status=400,
        )

    if recipient:
        if not _actor_can_grant_dataset_access(request.user, dataset):
            return Response(
                {"detail": "You don't have permission to grant access to this dataset."},
                status=403,
            )
        expires_at = None
        duration = serializer.validated_data.get("requested_duration_days")
        if duration:
            from django.utils import timezone
            from datetime import timedelta
            expires_at = timezone.now() + timedelta(days=duration)
        UsabilityFormResponse.objects.create(
            dataset=dataset, user=recipient, purpose=serializer.validated_data["purpose"],
        )
        _grant_view_and_download(request.user, recipient, dataset, expires_at=expires_at)
        license_extra, license_ctx = _license_log_extra(
            dataset, recipient_id=recipient.id, recipient_email=recipient_email,
        )
        ActivityLog.objects.create(
            user=request.user,
            action="dataset_shared",
            target_object=f"Dataset:{dataset.id}",
            ip_address=request.META.get("REMOTE_ADDR", "unknown"),
            extra=license_extra,
        )
        notify(
            user=recipient, notification_type=Notification.NotificationType.DATASET_APPROVED,
            message=f'{request.user.profile.full_name} shared "{dataset.title}" with you.',
            dataset=dataset, link_path=f"/datasets/{dataset.id}",
        )
        return Response({"status": "granted", "user_id": recipient.id, "license": license_ctx})

    # Email-only invite: DatasetAccessRequest is claim-token vehicle only (no votes).
    usability_form = UsabilityFormResponse.objects.create(
        dataset=dataset, user=None, email=recipient_email,
        purpose=serializer.validated_data["purpose"],
    )
    justification = None
    if is_restricted_dataset:
        justification = RestrictedAccessJustification.objects.create(
            dataset=dataset, requester=None, email=recipient_email, justification=justification_text,
        )

    access_request = DatasetAccessRequest.objects.create(
        dataset=dataset, requester=None, requester_email=recipient_email, shared_by=request.user,
        usability_form=usability_form, restricted_justification=justification,
        purpose_type=serializer.validated_data["purpose_type"],
        requested_duration_days=serializer.validated_data.get("requested_duration_days"),
        status=DatasetAccessRequest.Status.PENDING,
        owner_decision=DatasetAccessRequest.OwnerDecision.APPROVED,
    )
    from .services import _approve
    _approve(access_request)
    license_extra, license_ctx = _license_log_extra(
        dataset, recipient_email=recipient_email, claim_required=True,
    )
    ActivityLog.objects.create(
        user=request.user,
        action="dataset_shared",
        target_object=f"Dataset:{dataset.id}",
        ip_address=request.META.get("REMOTE_ADDR", "unknown"),
        extra=license_extra,
    )
    return Response({"status": "approved", "claim_required": True, "license": license_ctx})


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def access_request_queue(request):
    return Response(_LEGACY_REVIEW_GONE, status=410)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def vote_on_access_request(request, request_id):
    return Response(_LEGACY_REVIEW_GONE, status=410)


@api_view(["POST"])
@permission_classes([IsAuthenticated])
def owner_decide_access_request(request, request_id):
    return Response(_LEGACY_REVIEW_GONE, status=410)


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsDatasetOwner])
def invite_coauthor(request, dataset_id):
    """Owner enters an email (or picks a user the frontend looked up by
    name/email) and a permission level. The invitation is created right away
    — it's only actually emailed to the invitee once the dataset is approved;
"""
    dataset = get_object_or_404(Dataset, id=dataset_id)
    email = (request.data.get("email") or "").strip()
    if not email:
        return Response({"detail": "email is required."}, status=400)

    permission = (request.data.get("permission") or PermissionLevel.VIEW).strip().lower()
    if permission not in PermissionLevel.values:
        return Response({"detail": "permission must be 'edit' or 'view'."}, status=400)

    invitation = create_invitation(
        dataset, request.user, email, DatasetInvitation.Role.CO_AUTHOR, permission,
    )
    existing_user = User.objects.filter(email__iexact=email).select_related("profile").first()
    return Response({
        "status": "invited",
        "invitation_id": invitation.id,
        "permission": invitation.permission,
        "invited_email": invitation.invited_email,
        "matched_user": {
            "id": existing_user.id,
            "email": existing_user.email,
            "full_name": existing_user.profile.full_name if hasattr(existing_user, "profile") else "",
        } if existing_user else None,
    }, status=201)





@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def view_invitation(request, token):
    invitation = get_object_or_404(DatasetInvitation, token=token)

    if request.method == "GET":
        return Response({
            "dataset_title": invitation.dataset.title, "role": invitation.role,
            "invited_by": invitation.invited_by.profile.full_name,
            "status": invitation.status, "expires_at": invitation.expires_at,
            "valid": invitation.is_valid(),
        })

    try:
        contributor = accept_invitation(token, request.user)
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=400)
    return Response({"status": "accepted", "contributor_type": contributor.contributor_type})


@api_view(["POST"])
@permission_classes([IsAuthenticated, IsDatasetOwner])
def revoke_invitation(request, dataset_id, invitation_id):
    invitation = get_object_or_404(DatasetInvitation, id=invitation_id, dataset_id=dataset_id)
    if invitation.status != DatasetInvitation.Status.PENDING:
        return Response({"detail": "Only a pending invitation can be revoked."}, status=400)
    invitation.status = DatasetInvitation.Status.REVOKED
    invitation.save(update_fields=["status"])
    return Response({"status": "revoked"})



@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def claim_access(request, token):
    if request.method == "GET":
        access_request = get_object_or_404(
            DatasetAccessRequest.objects.select_related("dataset"),
            claim_token=token,
        )
        dataset = access_request.dataset
        license_ctx = get_dataset_license_context(dataset)
        return Response({
            "dataset_id": str(dataset.id),
            "dataset_title": dataset.title,
            "visibility": dataset.visibility,
            "purpose_required": access_request.shared_by_id is not None,
            "license": license_ctx,
            "license_accepted_by_user": has_user_accepted_license(request.user, dataset),
        })

    access_request = DatasetAccessRequest.objects.select_related("dataset").filter(claim_token=token).first()
    if access_request is not None:
        license_error = _ensure_license_acceptance(
            request, access_request.dataset, context="share_claim",
        )
        if license_error is not None:
            return license_error

    try:
        dataset = claim_share_access(token, request.user, purpose=request.data.get("purpose"))
    except ValueError as exc:
        return Response({"detail": str(exc)}, status=400)

    license_extra, license_ctx = _license_log_extra(dataset, claim_token_used=True)
    ActivityLog.objects.create(
        user=request.user,
        action="share_access_claimed",
        target_object=f"Dataset:{dataset.id}",
        ip_address=request.META.get("REMOTE_ADDR", "unknown"),
        extra=license_extra,
    )
    return Response({"status": "claimed", "dataset_id": dataset.id, "license": license_ctx})


@api_view(["GET", "POST"])
@permission_classes([IsAuthenticated])
def dataset_license_acceptance(request, dataset_id):
    """Check or record a user's acceptance of a dataset's active license terms."""
    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    release_id = (
        request.data.get("release_id")
        if request.method == "POST" and isinstance(request.data, dict)
        else request.query_params.get("release_id")
    )
    release = None
    if release_id:
        release = get_object_or_404(DatasetRelease, id=release_id, dataset=dataset)

    ctx = get_dataset_license_context(dataset, release=release)
    if request.method == "GET":
        return Response({
            "dataset_id": str(dataset.id),
            "license": ctx,
            "accepted": has_user_accepted_license(request.user, dataset, release=release),
        })

    raw_context = (request.data.get("context") or "download").strip() if isinstance(request.data, dict) else "download"
    if raw_context not in {"download", "share_claim", "share_request"}:
        raw_context = "download"
    acceptance = record_license_acceptance(
        request.user,
        dataset,
        release=release,
        context=raw_context,
        ip_address=request.META.get("REMOTE_ADDR", "unknown"),
    )
    return Response({
        "accepted": True,
        "acceptance_id": str(acceptance.id),
        "accepted_at": acceptance.accepted_at,
        "license": ctx,
    }, status=201)


@api_view(["GET"])
@permission_classes([IsAuthenticated])
def download_dataset_release_package(request, dataset_id, release_id):
    """Download a ZIP package of a published V2 release including CITATION.txt, CITATION.bib, and LICENSE.txt."""
    import io
    import zipfile
    from django.http import HttpResponse
    from apps.datasets.services.citation import build_dataset_citation, render_citation_export
    from apps.datasets.services.file_integrity import (
        open_verified_object_for_download, StorageVerificationError,
    )

    dataset = get_object_or_404(Dataset, id=dataset_id, is_active=True)
    release = get_object_or_404(
        DatasetRelease,
        id=release_id,
        dataset=dataset,
        status=DatasetRelease.Status.PUBLISHED,
    )
    is_private = dataset.visibility == Dataset.Visibility.PRIVATE
    has_private_access = is_private and can_access_private_dataset(request.user, dataset)
    if is_private and not has_private_access:
        return Response({"detail": "You don't have access to this dataset."}, status=403)
    if not has_private_access and not user_meets_access_requirements(request.user):
        return Response(
            {"detail": "Please complete your profile before downloading datasets."}, status=403,
        )

    is_free_access = user_can_freely_download(request.user, dataset)
    share = SharePermission.objects.filter(
        dataset=dataset, shared_with_user=request.user,
    ).first()
    has_active_share = bool(share and share.is_active_grant())
    scoped_download = has_scoped_permission(
        request.user, "dataset.download", "dataset", dataset.id,
    )
    if not (has_private_access or is_free_access or has_active_share or scoped_download):
        return Response({"detail": "You don't have access to this dataset."}, status=403)

    license_error = _ensure_license_acceptance(
        request, dataset, release=release, context="download",
    )
    if license_error is not None:
        return license_error

    entries = list(release.files.select_related("stored_object").order_by("display_order", "id"))
    if not entries:
        return Response({"detail": "This release has no published files."}, status=404)

    citation_payload = build_dataset_citation(dataset, release=release)
    cit_txt, _, _ = render_citation_export(citation_payload, "txt")
    cit_bib, _, _ = render_citation_export(citation_payload, "bibtex")
    lic = citation_payload["license"]
    license_txt = (
        f"License: {lic['name']} ({lic['key']})\n"
        f"URL: {lic.get('url', '')}\n"
        f"Restricted: {'Yes' if lic['is_restricted'] else 'No'}\n\n"
        f"Summary:\n{lic.get('description', '')}\n\n"
        f"Credit Requirement:\n{lic.get('credit_requirement', '')}\n"
    )
    if lic.get("custom_terms"):
        license_txt += f"\nCustom Terms:\n{lic['custom_terms']}\n"

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        for entry in entries:
            stored = entry.stored_object
            try:
                verified_file = open_verified_object_for_download(stored)
                with verified_file as f:
                    zf.writestr(stored.original_filename, f.read())
            except StorageVerificationError:
                return Response(
                    {"detail": "The release file is unavailable or failed integrity verification."},
                    status=503,
                )
        zf.writestr("CITATION.txt", cit_txt)
        zf.writestr("CITATION.bib", cit_bib)
        zf.writestr("LICENSE.txt", license_txt)

    license_extra, _ = _license_log_extra(
        dataset, release=release, release_version=release.version, package="zip",
    )
    ActivityLog.objects.create(
        user=request.user,
        action=_download_action_for(request.user, dataset),
        target_object=f"DatasetRelease:{release.id}",
        ip_address=request.META.get("REMOTE_ADDR", "unknown"),
        extra=license_extra,
    )
    Dataset.objects.filter(id=dataset.id).update(
        download_count=django_models.F("download_count") + 1,
    )

    resp = HttpResponse(buf.getvalue(), content_type="application/zip")
    resp["Content-Disposition"] = f'attachment; filename="dataset-{dataset.id}-v{release.version}.zip"'
    return resp
