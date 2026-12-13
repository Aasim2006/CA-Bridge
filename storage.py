from contextlib import contextmanager
import os
import shutil
import tempfile


def is_cloud_storage_enabled():
    """Return True when an S3/R2 bucket is configured via S3_BUCKET_NAME."""
    return bool(os.environ.get("S3_BUCKET_NAME", "").strip())


def _get_s3_client():
    """Build a boto3 S3 client configured for AWS S3 or Cloudflare R2."""
    import boto3

    endpoint_url = os.environ.get("S3_ENDPOINT_URL", "").strip() or None
    access_key = (
        os.environ.get("AWS_ACCESS_KEY_ID")
        or os.environ.get("S3_ACCESS_KEY_ID")
        or None
    )
    secret_key = (
        os.environ.get("AWS_SECRET_ACCESS_KEY")
        or os.environ.get("S3_SECRET_ACCESS_KEY")
        or None
    )
    region = (
        os.environ.get("AWS_REGION")
        or os.environ.get("S3_REGION")
        or ("auto" if endpoint_url else "us-east-1")
    )

    kwargs = {"region_name": region}
    if endpoint_url:
        kwargs["endpoint_url"] = endpoint_url
    if access_key and secret_key:
        kwargs["aws_access_key_id"] = access_key
        kwargs["aws_secret_access_key"] = secret_key

    return boto3.client("s3", **kwargs)


def save_file_bytes(firm_id, client_id, unique_filename, file_bytes, base_dir, uploads_root, content_type=None):
    """Store uploaded file bytes to S3/R2 when configured, else to local uploads/ directory."""
    if is_cloud_storage_enabled():
        bucket = os.environ["S3_BUCKET_NAME"].strip()
        object_key = f"firm_{firm_id}/client_{client_id}/{unique_filename}"
        put_kwargs = {"Bucket": bucket, "Key": object_key, "Body": file_bytes}
        if content_type:
            put_kwargs["ContentType"] = content_type
        _get_s3_client().put_object(**put_kwargs)
        return object_key

    target_dir = os.path.join(uploads_root, f"firm_{firm_id}", f"client_{client_id}")
    os.makedirs(target_dir, exist_ok=True)
    abs_path = os.path.join(target_dir, unique_filename)
    with open(abs_path, "wb") as f:
        f.write(file_bytes)
    return os.path.relpath(abs_path, base_dir)


def read_file_bytes(stored_path, base_dir):
    """Read file bytes from local disk or S3/R2; return None if missing."""
    if not stored_path:
        return None

    local_path = os.path.join(base_dir, stored_path)
    if os.path.isfile(local_path):
        with open(local_path, "rb") as f:
            return f.read()

    if is_cloud_storage_enabled():
        bucket = os.environ["S3_BUCKET_NAME"].strip()
        try:
            resp = _get_s3_client().get_object(Bucket=bucket, Key=stored_path)
            return resp["Body"].read()
        except Exception:
            return None

    return None


def delete_stored_file(stored_path, base_dir):
    """Delete a stored file from local disk and/or S3/R2 without raising on missing files."""
    if not stored_path:
        return

    local_path = os.path.join(base_dir, stored_path)
    if os.path.isfile(local_path):
        os.remove(local_path)

    if is_cloud_storage_enabled():
        bucket = os.environ["S3_BUCKET_NAME"].strip()
        try:
            _get_s3_client().delete_object(Bucket=bucket, Key=stored_path)
        except Exception:
            pass


@contextmanager
def materialize_temp_file(stored_path, original_filename, base_dir):
    """Yield a readable local file path for extractors, downloading from S3/R2 if needed."""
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
    """Remove all stored files for a firm from local uploads/ and S3/R2 prefix if enabled."""
    firm_dir = os.path.join(uploads_root, f"firm_{firm_id}")
    if os.path.isdir(firm_dir):
        shutil.rmtree(firm_dir, ignore_errors=True)

    if is_cloud_storage_enabled():
        bucket = os.environ["S3_BUCKET_NAME"].strip()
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

