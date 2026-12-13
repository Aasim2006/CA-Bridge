from contextlib import contextmanager
import io
import logging
import mimetypes
import os
import shutil
import tempfile


def _clean_env(name):
    """Return environment variable value stripped of whitespace and CR/LF characters."""
    raw = os.environ.get(name) or ""
    return raw.replace("\r", "").replace("\n", "").strip()


def is_cloud_storage_enabled():
    """Return True when an S3/R2/B2 bucket is configured via S3_BUCKET_NAME."""
    return bool(_clean_env("S3_BUCKET_NAME"))


def _get_s3_settings():
    """Read and sanitize S3/R2/B2 environment configuration."""
    bucket = _clean_env("S3_BUCKET_NAME")
    endpoint_url = _clean_env("S3_ENDPOINT_URL") or None
    access_key = _clean_env("AWS_ACCESS_KEY_ID") or _clean_env("S3_ACCESS_KEY_ID") or None
    secret_key = _clean_env("AWS_SECRET_ACCESS_KEY") or _clean_env("S3_SECRET_ACCESS_KEY") or None
    region = _clean_env("AWS_REGION") or _clean_env("S3_REGION") or "us-east-005"
    return bucket, endpoint_url, access_key, secret_key, region


def _get_logger():
    """Return Flask app.logger when inside app context, otherwise module logger."""
    try:
        from flask import current_app, has_app_context

        if has_app_context():
            return current_app.logger
    except Exception:
        pass
    return logging.getLogger(__name__)


def _prepare_b2_request(request, **kwargs):
    """Strip Expect: 100-continue and force Connection: close for Backblaze B2 S3 gateway stability."""
    request.headers.pop("Expect", None)
    request.headers["Connection"] = "close"


def _get_s3_client():
    """Build a boto3 S3 client configured for Backblaze B2, Cloudflare R2, or AWS S3."""
    import boto3
    from botocore.config import Config

    os.environ.setdefault("AWS_REQUEST_CHECKSUM_CALCULATION", "when_required")
    os.environ.setdefault("AWS_RESPONSE_CHECKSUM_VALIDATION", "when_required")

    _, endpoint_url, access_key, secret_key, region = _get_s3_settings()

    try:
        s3_config = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            request_checksum_calculation="when_required",
            response_checksum_validation="when_required",
            connect_timeout=15,
            read_timeout=60,
            retries={"max_attempts": 1},
        )
    except TypeError:
        s3_config = Config(
            signature_version="s3v4",
            s3={"addressing_style": "path"},
            connect_timeout=15,
            read_timeout=60,
            retries={"max_attempts": 1},
        )

    client = boto3.client(
        "s3",
        endpoint_url=endpoint_url,
        region_name=region,
        aws_access_key_id=access_key,
        aws_secret_access_key=secret_key,
        config=s3_config,
    )
    client.meta.events.register("before-send.s3.*", _prepare_b2_request)
    return client


def save_file_bytes(firm_id, client_id, unique_filename, file_bytes, base_dir, uploads_root, content_type=None):
    """Store uploaded file bytes to S3/R2/B2 when configured, else to local uploads/ directory."""
    if hasattr(file_bytes, "read"):
        if hasattr(file_bytes, "seek"):
            try:
                file_bytes.seek(0)
            except Exception:
                pass
        raw_bytes = file_bytes.read()
    else:
        raw_bytes = bytes(file_bytes)

    guessed_type = mimetypes.guess_type(unique_filename)[0]
    resolved_type = (
        content_type
        if content_type and content_type != "application/octet-stream"
        else (guessed_type or content_type)
    )

    if is_cloud_storage_enabled():
        from boto3.s3.transfer import TransferConfig

        bucket, endpoint_url, _, _, region = _get_s3_settings()
        object_key = f"firm_{firm_id}/client_{client_id}/{unique_filename}"
        extra_args = {"ContentType": resolved_type} if resolved_type else None
        transfer_config = TransferConfig(
            multipart_threshold=4 * 1024 * 1024,
            multipart_chunksize=4 * 1024 * 1024,
            max_concurrency=1,
        )
        s3_client = _get_s3_client()
        try:
            if hasattr(s3_client, "upload_fileobj"):
                upload_kwargs = {"Config": transfer_config}
                if extra_args:
                    upload_kwargs["ExtraArgs"] = extra_args
                s3_client.upload_fileobj(
                    io.BytesIO(raw_bytes),
                    bucket,
                    object_key,
                    **upload_kwargs,
                )
            else:
                put_kwargs = {
                    "Bucket": bucket,
                    "Key": object_key,
                    "Body": raw_bytes,
                    "ContentLength": len(raw_bytes),
                }
                if resolved_type:
                    put_kwargs["ContentType"] = resolved_type
                s3_client.put_object(**put_kwargs)
        except Exception:
            _get_logger().exception(
                "S3 upload failed (bucket=%s, endpoint_url=%s, region=%s, key=%s, bytes=%d)",
                bucket,
                endpoint_url,
                region,
                object_key,
                len(raw_bytes),
            )
            raise
        return object_key

    target_dir = os.path.join(uploads_root, f"firm_{firm_id}", f"client_{client_id}")
    os.makedirs(target_dir, exist_ok=True)
    abs_path = os.path.join(target_dir, unique_filename)
    with open(abs_path, "wb") as f:
        f.write(raw_bytes)
    return os.path.relpath(abs_path, base_dir)


def read_file_bytes(stored_path, base_dir):
    """Read file bytes from local disk or S3/R2/B2; return None if missing."""
    if not stored_path:
        return None

    local_path = os.path.join(base_dir, stored_path)
    if os.path.isfile(local_path):
        with open(local_path, "rb") as f:
            return f.read()

    if is_cloud_storage_enabled():
        bucket, _, _, _, _ = _get_s3_settings()
        try:
            resp = _get_s3_client().get_object(Bucket=bucket, Key=stored_path)
            return resp["Body"].read()
        except Exception:
            return None

    return None


def delete_stored_file(stored_path, base_dir):
    """Delete a stored file from local disk and/or S3/R2/B2 without raising on missing files."""
    if not stored_path:
        return

    local_path = os.path.join(base_dir, stored_path)
    if os.path.isfile(local_path):
        os.remove(local_path)

    if is_cloud_storage_enabled():
        bucket, _, _, _, _ = _get_s3_settings()
        try:
            _get_s3_client().delete_object(Bucket=bucket, Key=stored_path)
        except Exception:
            pass


@contextmanager
def materialize_temp_file(stored_path, original_filename, base_dir):
    """Yield a readable local file path for extractors, downloading from S3/R2/B2 if needed."""
    local_path = os.path.join(base_dir, stored_path) if stored_path else ""
    if local_path and os.path.isfile(local_path):
        yield local_path
        return

    raw_bytes = read_file_bytes(stored_path, base_dir)
    if raw_bytes is None:
        yield ""
        return

    ext = os.path.splitext(original_filename or "")[1]
    tmp = tempfile.NamedTemporaryFile(suffix=ext, delete=False)
    try:
        tmp.write(raw_bytes)
        tmp.close()
        yield tmp.name
    finally:
        if os.path.isfile(tmp.name):
            os.remove(tmp.name)


def delete_firm_storage(firm_id, uploads_root):
    """Remove all stored files for a firm from local uploads/ and S3/R2/B2 prefix if enabled."""
    firm_dir = os.path.join(uploads_root, f"firm_{firm_id}")
    if os.path.isdir(firm_dir):
        shutil.rmtree(firm_dir, ignore_errors=True)

    if is_cloud_storage_enabled():
        bucket, _, _, _, _ = _get_s3_settings()
        prefix = f"firm_{firm_id}/"
        try:
            client = _get_s3_client()
            paginator = client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=bucket, Prefix=prefix):
                keys = [{"Key": obj["Key"]} for obj in page.get("Contents", [])]
                if keys:
                    client.delete_objects(Bucket=bucket, Delete={"Objects": keys})
        except Exception:
            pass

