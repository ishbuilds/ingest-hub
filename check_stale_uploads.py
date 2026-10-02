"""check_stale_uploads.py — list (and optionally abort) incomplete multipart
uploads in the MinIO bucket.

Incomplete multipart uploads are invisible to normal reads but consume
storage. They accumulate when an uploader is killed mid-upload. The reel
worker uploads with a single atomic PUT, so a killed upload never leaves a
visible partial object — but this script lets you verify that and clean up
any strays from other tools.

Usage:
    uv run check_stale_uploads.py
    uv run check_stale_uploads.py --bucket my-bucket
    uv run check_stale_uploads.py --abort   # abort the stale uploads

Credentials come from the standard MinIO env vars (same as the workers):
    MINIO_ENDPOINT   e.g. localhost:9000 (no scheme)
    MINIO_ACCESS_KEY
    MINIO_SECRET_KEY
    MINIO_SECURE     true/false (default false)
    MINIO_BUCKET     default bucket (default ig-saves)
"""
import argparse
import os
import sys


def _client():
    import boto3

    endpoint = os.environ.get("MINIO_ENDPOINT", "localhost:9000")
    scheme = (
        "https"
        if os.environ.get("MINIO_SECURE", "false").lower()
        in ("1", "true", "yes")
        else "http"
    )
    return boto3.client(
        "s3",
        endpoint_url=f"{scheme}://{endpoint}",
        aws_access_key_id=os.environ["MINIO_ACCESS_KEY"],
        aws_secret_access_key=os.environ["MINIO_SECRET_KEY"],
    )


def list_stale_uploads(client, bucket) -> list[dict]:
    """All incomplete multipart uploads in the bucket."""
    paginator = client.get_paginator("list_multipart_uploads")
    uploads: list[dict] = []
    for page in paginator.paginate(Bucket=bucket):
        uploads.extend(page.get("Uploads", []))
    return uploads


def main() -> None:
    parser = argparse.ArgumentParser(
        description="List incomplete multipart uploads in the MinIO bucket."
    )
    parser.add_argument(
        "--bucket",
        default=os.environ.get("MINIO_BUCKET", "ig-saves"),
        help="Bucket to inspect.",
    )
    parser.add_argument(
        "--abort",
        action="store_true",
        help="Abort the stale uploads instead of just listing them.",
    )
    args = parser.parse_args()

    try:
        client = _client()
    except KeyError as exc:
        print(f"Missing env var: MINIO_{exc.args[0]}", file=sys.stderr)
        sys.exit(1)

    uploads = list_stale_uploads(client, args.bucket)
    if not uploads:
        print(f"0 stale multipart upload(s) in '{args.bucket}'.")
        return

    print(f"{len(uploads)} stale multipart upload(s) in '{args.bucket}':")
    for upload in uploads:
        print(f"  {upload['Key']}  initiated={upload['Initiated']}")

    if not args.abort:
        print("Dry run: nothing aborted. Re-run with --abort to clean up.")
        return

    for upload in uploads:
        client.abort_multipart_upload(
            Bucket=args.bucket,
            Key=upload["Key"],
            UploadId=upload["UploadId"],
        )
        print(f"  aborted {upload['Key']}")
    print(f"Aborted {len(uploads)} stale upload(s).")


if __name__ == "__main__":
    main()
