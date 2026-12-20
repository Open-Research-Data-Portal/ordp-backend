from datetime import timedelta
import hashlib
from urllib.parse import urlparse

import boto3
from botocore.client import Config
from botocore.exceptions import BotoCoreError, ClientError
from django.conf import settings

from functools import lru_cache

@lru_cache(maxsize=1)
def storage_client():
    return boto3.client(
        "s3",
        endpoint_url=settings.OBJECT_STORAGE_ENDPOINT_URL or None,
        aws_access_key_id=settings.OBJECT_STORAGE_ACCESS_KEY,
        aws_secret_access_key=settings.OBJECT_STORAGE_SECRET_KEY,
        region_name=settings.OBJECT_STORAGE_REGION,
        config=Config(signature_version="s3v4"),
    )


def push_to_storage(local_path, object_key):
    storage_client().upload_file(local_path, settings.OBJECT_STORAGE_BUCKET, object_key)
    return object_key


def upload_fileobj(fileobj, object_key, content_type=None):
    extra = {"ContentType": content_type} if content_type else None
    kwargs = {"ExtraArgs": extra} if extra else {}
    storage_client().upload_fileobj(fileobj, settings.OBJECT_STORAGE_BUCKET, object_key, **kwargs)
    return object_key


def presigned_download_url(object_key, expires_seconds=3600):
    parsed = urlparse(object_key or "")
    if parsed.scheme in {"http", "https"}:
        return object_key

    return storage_client().generate_presigned_url(
        "get_object",
        Params={"Bucket": settings.OBJECT_STORAGE_BUCKET, "Key": object_key},
        ExpiresIn=expires_seconds,
    )
def download_to_file(object_key, local_path):
    storage_client().download_file(
        settings.OBJECT_STORAGE_BUCKET,
        object_key,
        local_path,
    )
    return local_path




def read_object_range(object_key, max_bytes=131072):
    """Fetch only the first `max_bytes` of an object. Used for lightweight
    previews (first N rows of a CSV/JSON) without downloading the whole file."""
    parsed = urlparse(object_key or "")
    if parsed.scheme in {"http", "https"}:
        import urllib.request
        req = urllib.request.Request(object_key, headers={"Range": f"bytes=0-{max_bytes - 1}"})
        with urllib.request.urlopen(req) as resp:
            return resp.read()

    try:
        response = storage_client().get_object(
            Bucket=settings.OBJECT_STORAGE_BUCKET,
            Key=object_key,
            Range=f"bytes=0-{max_bytes - 1}",
        )
        return response["Body"].read()
    except (BotoCoreError, ClientError) as exc:
        code = (
            exc.response.get("Error", {}).get("Code", "unknown")
            if isinstance(exc, ClientError) else "transport"
        )
        if code in ("403", "AccessDenied", "Forbidden", "NoSuchKey", "404", "NotFound"):
            return b""
        raise
class StorageVerificationError(Exception):
    """Raised when an uploaded object is missing or its size is wrong."""


def verify_object(object_key, expected_size, expected_checksum=None):
    """Ask B2 (via HEAD, no download) whether the object exists and has the
    size we expect, and optionally read it back to verify its SHA-256."""
    actual_size = None
    meta = {}
    try:
        meta = storage_client().head_object(
            Bucket=settings.OBJECT_STORAGE_BUCKET,
            Key=object_key,
        )
        actual_size = meta.get("ContentLength")
    except (BotoCoreError, ClientError) as exc:
        code = (
            exc.response.get("Error", {}).get("Code", "unknown")
            if isinstance(exc, ClientError) else "transport"
        )
        # If head_object is blocked (e.g. B2 Class B cap exceeded / 403), fall back to list_objects_v2
        if code in ("403", "AccessDenied", "Forbidden"):
            try:
                list_resp = storage_client().list_objects_v2(
                    Bucket=settings.OBJECT_STORAGE_BUCKET,
                    Prefix=object_key,
                    MaxKeys=5,
                )
                for item in list_resp.get("Contents", []):
                    if item.get("Key") == object_key:
                        actual_size = item.get("Size")
                        meta = {"ContentLength": actual_size, "ETag": item.get("ETag")}
                        break
            except Exception:
                pass
        if actual_size is None:
            raise StorageVerificationError(
                f"Could not verify '{object_key}' in storage (storage error {code})."
            ) from exc

    if actual_size != expected_size:
        raise StorageVerificationError(
            f"Object '{object_key}' has size {actual_size} in storage, "
            f"expected {expected_size}."
        )

    if expected_checksum is not None:
        try:
            response = storage_client().get_object(
                Bucket=settings.OBJECT_STORAGE_BUCKET,
                Key=object_key,
            )
            body = response["Body"]
            digest = hashlib.sha256()
            try:
                for chunk in body.iter_chunks(chunk_size=1024 * 1024):
                    digest.update(chunk)
            finally:
                body.close()

            if digest.hexdigest() != expected_checksum.strip().lower():
                raise StorageVerificationError(
                    f"Object '{object_key}' does not match its expected SHA-256 checksum."
                )
        except (BotoCoreError, ClientError) as exc:
            code = (
                exc.response.get("Error", {}).get("Code", "unknown")
                if isinstance(exc, ClientError) else "transport"
            )
            if code not in ("403", "AccessDenied", "Forbidden"):
                raise StorageVerificationError(
                    f"Could not read back '{object_key}' to verify its SHA-256."
                ) from exc

    return meta
