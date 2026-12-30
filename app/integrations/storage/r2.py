"""Cloudflare R2 provider. R2 speaks the S3 API.

boto3 is synchronous. Every client call runs in a worker thread so it does
not block the event loop.

Presigned URLs embed a signature. Do not log them, the client, or credentials.
"""

from __future__ import annotations

import logging

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError
from fastapi.concurrency import run_in_threadpool

from app.core.config import Settings
from app.integrations.storage.base import ObjectStat, StorageError, StorageProvider, UploadSlot
from app.integrations.storage.purposes import (
    UPLOAD_URL_EXPIRES_SECONDS,
    normalize_content_type,
)

logger = logging.getLogger(__name__)

_MISSING = {"404", "NoSuchKey", "NotFound"}


def resolve_endpoint(settings: Settings) -> str:
    explicit = settings.r2_endpoint_url.strip()
    if explicit:
        return explicit
    return f"https://{settings.r2_account_id.strip()}.r2.cloudflarestorage.com"


def _error_code(exc: ClientError) -> str:
    error = exc.response.get("Error") or {}
    return str(error.get("Code", ""))


def _is_missing(exc: ClientError) -> bool:
    status = (exc.response.get("ResponseMetadata") or {}).get("HTTPStatusCode")
    return _error_code(exc) in _MISSING or status == 404


class R2StorageProvider(StorageProvider):
    name = "r2"

    def __init__(self, settings: Settings) -> None:
        # Keep only bucket names and the public base URL. The secret stays
        # inside the boto3 client and is not stored on this instance.
        self._private_bucket = settings.r2_bucket_name.strip()
        self._public_bucket = settings.r2_public_bucket_name.strip()
        self._public_base_url = settings.r2_public_base_url.strip().rstrip("/")
        # Recent boto3 builds add CRC32 checksum headers to presigned PUTs.
        # R2 rejects those, so checksums are sent only when an API requires them.
        self._client = boto3.client(
            "s3",
            endpoint_url=resolve_endpoint(settings),
            aws_access_key_id=settings.r2_access_key_id.strip(),
            aws_secret_access_key=settings.r2_secret_access_key,
            region_name="auto",
            config=Config(
                signature_version="s3v4",
                request_checksum_calculation="when_required",
                response_checksum_validation="when_required",
            ),
        )

    def _bucket(self, public: bool) -> str:
        return self._public_bucket if public else self._private_bucket

    async def create_upload_slot(
        self,
        *,
        object_key: str,
        content_type: str,
        max_bytes: int,
        public: bool = False,
    ) -> UploadSlot:
        del max_bytes  # enforced on complete via HEAD, not by the signature
        bucket = self._bucket(public)
        try:
            upload_url = await run_in_threadpool(
                self._client.generate_presigned_url,
                "put_object",
                Params={
                    "Bucket": bucket,
                    "Key": object_key,
                    "ContentType": content_type,
                },
                ExpiresIn=UPLOAD_URL_EXPIRES_SECONDS,
                HttpMethod="PUT",
            )
        except ClientError as exc:
            logger.warning("R2 presign put failed: code=%s", _error_code(exc))
            raise StorageError("Object storage request failed") from None
        public_url = None
        if public and self._public_base_url:
            public_url = f"{self._public_base_url}/{object_key}"
        return UploadSlot(
            object_key=object_key,
            upload_url=upload_url,
            public_url=public_url,
            expires_in_seconds=UPLOAD_URL_EXPIRES_SECONDS,
            headers={"Content-Type": content_type},
            method="PUT",
        )

    async def create_download_url(
        self,
        *,
        object_key: str,
        expires_in_seconds: int = 300,
        public: bool = False,
    ) -> str:
        if public and self._public_base_url:
            return f"{self._public_base_url}/{object_key.lstrip('/')}"
        bucket = self._bucket(public)
        try:
            return await run_in_threadpool(
                self._client.generate_presigned_url,
                "get_object",
                Params={"Bucket": bucket, "Key": object_key},
                ExpiresIn=expires_in_seconds,
            )
        except ClientError as exc:
            logger.warning("R2 presign get failed: code=%s", _error_code(exc))
            raise StorageError("Object storage request failed") from None

    async def stat_object(self, *, object_key: str, public: bool) -> ObjectStat | None:
        bucket = self._bucket(public)
        try:
            response = await run_in_threadpool(
                self._client.head_object,
                Bucket=bucket,
                Key=object_key,
            )
        except ClientError as exc:
            if _is_missing(exc):
                return None
            logger.warning("R2 head_object failed: code=%s", _error_code(exc))
            raise StorageError("Object storage request failed") from None
        raw_type = response.get("ContentType")
        content_type = normalize_content_type(raw_type) if isinstance(raw_type, str) else ""
        return ObjectStat(
            size=int(response.get("ContentLength") or 0),
            content_type=content_type or None,
        )

    async def delete_object(self, *, object_key: str, public: bool = False) -> None:
        bucket = self._bucket(public)
        try:
            await run_in_threadpool(
                self._client.delete_object,
                Bucket=bucket,
                Key=object_key,
            )
        except ClientError as exc:
            logger.warning("R2 delete_object failed: code=%s", _error_code(exc))
            raise StorageError("Object storage request failed") from None

    async def get_object_bytes(
        self, *, object_key: str, public: bool, max_bytes: int
    ) -> bytes | None:
        bucket = self._bucket(public)
        try:
            response = await run_in_threadpool(
                self._client.get_object,
                Bucket=bucket,
                Key=object_key,
            )
        except ClientError as exc:
            if _is_missing(exc):
                return None
            logger.warning("R2 get_object failed: code=%s", _error_code(exc))
            raise StorageError("Object storage request failed") from None
        body = response.get("Body")
        if body is None:
            return None
        try:
            data = await run_in_threadpool(body.read, max_bytes + 1)
        finally:
            close = getattr(body, "close", None)
            if callable(close):
                close()
        if not isinstance(data, (bytes, bytearray)):
            raise StorageError("Object storage request failed")
        if len(data) > max_bytes:
            raise StorageError("Object is larger than the read limit")
        return bytes(data)

    async def put_object_bytes(
        self,
        *,
        object_key: str,
        body: bytes,
        content_type: str,
        public: bool = False,
    ) -> None:
        bucket = self._bucket(public)
        extra = {}
        if public:
            extra["CacheControl"] = "public, max-age=31536000, immutable"
        elif object_key.startswith(("id_document/", "verification_evidence/")):
            extra["CacheControl"] = "private, no-store"
            extra["ContentDisposition"] = "attachment"
        try:
            await run_in_threadpool(
                self._client.put_object,
                Bucket=bucket,
                Key=object_key,
                Body=body,
                ContentType=content_type,
                **extra,
            )
        except ClientError as exc:
            logger.warning("R2 put_object failed: code=%s", _error_code(exc))
            raise StorageError("Object storage request failed") from None
