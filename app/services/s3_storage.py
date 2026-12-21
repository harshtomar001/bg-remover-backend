import logging
from collections.abc import Iterator
from datetime import datetime, timezone
from typing import Any, BinaryIO

import boto3
from botocore.config import Config
from botocore.exceptions import BotoCoreError, ClientError

from app.services.storage_interface import (
    StorageError,
    StorageInterface,
    StorageObjectStream,
    infer_content_type,
    validate_storage_key,
)

logger = logging.getLogger(__name__)


def _is_not_found_error(exc: ClientError) -> bool:
    error_info = exc.response.get("Error", {})
    code = str(error_info.get("Code", ""))
    status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
    return code in {"NoSuchKey", "404", "NotFound"} or status_code == 404


class S3ObjectStorage(StorageInterface):
    """
    S3-compatible object storage adapter supporting AWS S3, Cloudflare R2, and MinIO.

    Constructs and reuses a single boto3 S3 client per instance and never logs
    credentials or exposes bucket/endpoint details in raised StorageError messages.
    """

    def __init__(
        self,
        *,
        bucket: str,
        region: str = "us-east-1",
        endpoint_url: str | None = None,
        access_key_id: str | None = None,
        secret_access_key: str | None = None,
        session_token: str | None = None,
        prefix: str = "",
        addressing_style: str = "auto",
        connect_timeout: float = 5.0,
        read_timeout: float = 30.0,
        readiness_timeout: float = 2.0,
        max_attempts: int = 3,
        client: Any | None = None,
    ) -> None:
        if not bucket or not bucket.strip():
            raise ValueError("S3_BUCKET must be a non-empty string.")
        if not region or not region.strip():
            raise ValueError("S3_REGION must be a non-empty string.")

        normalized_endpoint = endpoint_url.strip() if endpoint_url and endpoint_url.strip() else None
        if normalized_endpoint is not None and not (
            normalized_endpoint.startswith("https://") or normalized_endpoint.startswith("http://")
        ):
            raise ValueError("S3_ENDPOINT_URL must start with 'http://' or 'https://'.")

        normalized_prefix = prefix.strip("/") if prefix else ""
        if normalized_prefix:
            normalized_prefix = validate_storage_key(normalized_prefix)

        has_access_key = bool(access_key_id and access_key_id.strip())
        has_secret_key = bool(secret_access_key and secret_access_key.strip())
        if has_access_key != has_secret_key:
            raise ValueError(
                "S3_ACCESS_KEY_ID and S3_SECRET_ACCESS_KEY must both be provided."
            )

        self.bucket = bucket.strip()
        self.region = region.strip()
        self.endpoint_url = normalized_endpoint
        self.prefix = normalized_prefix
        self._readiness_timeout = readiness_timeout

        if client is not None:
            self._client = client
            self._readiness_client = client
            self._client_kwargs: dict[str, Any] | None = None
            self._addressing_style = addressing_style
        else:
            client_config = Config(
                region_name=self.region,
                s3={"addressing_style": addressing_style},
                connect_timeout=connect_timeout,
                read_timeout=read_timeout,
                retries={"max_attempts": max_attempts, "mode": "standard"},
            )
            client_kwargs: dict[str, Any] = {
                "service_name": "s3",
                "region_name": self.region,
                "config": client_config,
            }
            if self.endpoint_url is not None:
                client_kwargs["endpoint_url"] = self.endpoint_url
            if has_access_key and has_secret_key:
                client_kwargs["aws_access_key_id"] = access_key_id.strip()
                client_kwargs["aws_secret_access_key"] = secret_access_key.strip()
                if session_token and session_token.strip():
                    client_kwargs["aws_session_token"] = session_token.strip()

            self._client = boto3.client(**client_kwargs)
            self._readiness_client = None
            self._client_kwargs = client_kwargs
            self._addressing_style = addressing_style

    def resolve_object_key(self, storage_key: str) -> str:
        normalized_key = validate_storage_key(storage_key)
        if not self.prefix:
            return normalized_key
        object_key = f"{self.prefix}/{normalized_key}"
        if not object_key.startswith(f"{self.prefix}/"):
            raise ValueError("Resolved object key escapes configured prefix.")
        return object_key

    def save_bytes(
        self,
        storage_key: str,
        data: bytes,
        *,
        content_type: str | None = None,
    ) -> str:
        if not isinstance(data, bytes) or not data:
            raise ValueError("Image data must be non-empty bytes.")

        object_key = self.resolve_object_key(storage_key)
        resolved_content_type = infer_content_type(storage_key, content_type)
        try:
            self._client.put_object(
                Bucket=self.bucket,
                Key=object_key,
                Body=data,
                ContentType=resolved_content_type,
            )
            return validate_storage_key(storage_key)
        except (ClientError, BotoCoreError) as exc:
            logger.error("Object storage put_object failed: %s", type(exc).__name__)
            raise StorageError("Failed to write object to storage.") from exc

    def save_fileobj(
        self,
        storage_key: str,
        fileobj: BinaryIO,
        *,
        content_type: str | None = None,
    ) -> str:
        object_key = self.resolve_object_key(storage_key)
        resolved_content_type = infer_content_type(storage_key, content_type)
        try:
            self._client.upload_fileobj(
                Fileobj=fileobj,
                Bucket=self.bucket,
                Key=object_key,
                ExtraArgs={"ContentType": resolved_content_type},
            )
            return validate_storage_key(storage_key)
        except (ClientError, BotoCoreError) as exc:
            logger.error("Object storage upload_fileobj failed: %s", type(exc).__name__)
            raise StorageError("Failed to upload object stream to storage.") from exc

    def read_bytes(self, storage_key: str) -> bytes:
        object_key = self.resolve_object_key(storage_key)
        body = None
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=object_key)
            body = response["Body"]
            return body.read()
        except ClientError as exc:
            if _is_not_found_error(exc):
                raise FileNotFoundError("Image not found in storage.") from exc
            logger.error("Object storage get_object failed: %s", type(exc).__name__)
            raise StorageError("Failed to read object from storage.") from exc
        except BotoCoreError as exc:
            logger.error("Object storage get_object failed: %s", type(exc).__name__)
            raise StorageError("Failed to read object from storage.") from exc
        finally:
            if body is not None:
                close_fn = getattr(body, "close", None)
                if callable(close_fn):
                    close_fn()

    def open_stream(
        self,
        storage_key: str,
        *,
        chunk_size: int = 65536,
    ) -> StorageObjectStream:
        object_key = self.resolve_object_key(storage_key)
        try:
            response = self._client.get_object(Bucket=self.bucket, Key=object_key)
        except ClientError as exc:
            if _is_not_found_error(exc):
                raise FileNotFoundError("Image not found in storage.") from exc
            logger.error("Object storage open_stream failed: %s", type(exc).__name__)
            raise StorageError("Failed to open object stream from storage.") from exc
        except BotoCoreError as exc:
            logger.error("Object storage open_stream failed: %s", type(exc).__name__)
            raise StorageError("Failed to open object stream from storage.") from exc

        return StorageObjectStream(
            response["Body"],
            content_type=response.get("ContentType"),
            content_length=response.get("ContentLength"),
        )

    def delete_object(self, storage_key: str) -> bool:
        object_key = self.resolve_object_key(storage_key)
        try:
            self._client.delete_object(Bucket=self.bucket, Key=object_key)
            return True
        except ClientError as exc:
            if _is_not_found_error(exc):
                return False
            logger.error("Object storage delete_object failed: %s", type(exc).__name__)
            raise StorageError("Failed to delete object from storage.") from exc
        except BotoCoreError as exc:
            logger.error("Object storage delete_object failed: %s", type(exc).__name__)
            raise StorageError("Failed to delete object from storage.") from exc

    def exists(self, storage_key: str) -> bool:
        object_key = self.resolve_object_key(storage_key)
        try:
            self._client.head_object(Bucket=self.bucket, Key=object_key)
            return True
        except ClientError as exc:
            if _is_not_found_error(exc):
                return False
            logger.error("Object storage head_object failed: %s", type(exc).__name__)
            raise StorageError("Failed to check object existence in storage.") from exc
        except BotoCoreError as exc:
            logger.error("Object storage head_object failed: %s", type(exc).__name__)
            raise StorageError("Failed to check object existence in storage.") from exc

    def delete_prefix(self, prefix_key: str) -> bool:
        object_prefix = self.resolve_object_key(prefix_key).rstrip("/") + "/"
        deleted_any = False
        try:
            paginator = self._client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=object_prefix):
                contents = page.get("Contents") or []
                if not contents:
                    continue
                objects = [{"Key": item["Key"]} for item in contents if item.get("Key")]
                if not objects:
                    continue
                response = self._client.delete_objects(
                    Bucket=self.bucket,
                    Delete={"Objects": objects, "Quiet": True},
                )
                if response.get("Errors"):
                    logger.error("Object storage delete_prefix returned per-object failures")
                    raise StorageError("Failed to delete objects under prefix.")
                deleted_any = True
            return deleted_any
        except (ClientError, BotoCoreError) as exc:
            logger.error("Object storage delete_prefix failed: %s", type(exc).__name__)
            raise StorageError("Failed to delete objects under prefix.") from exc

    def check_readiness(self) -> None:
        if self._readiness_client is None:
            readiness_config = Config(
                region_name=self.region,
                s3={"addressing_style": self._addressing_style},
                connect_timeout=self._readiness_timeout,
                read_timeout=self._readiness_timeout,
                retries={"max_attempts": 1, "mode": "standard"},
            )
            kwargs = dict(self._client_kwargs or {})
            kwargs["config"] = readiness_config
            self._readiness_client = boto3.client(**kwargs)

        try:
            self._readiness_client.head_bucket(Bucket=self.bucket)
        except ClientError as exc:
            error_info = exc.response.get("Error", {})
            code = str(error_info.get("Code", ""))
            status_code = exc.response.get("ResponseMetadata", {}).get("HTTPStatusCode")
            if code in {"403", "AccessDenied"} or status_code == 403:
                logger.error("Object storage readiness check failed: permission denied")
                raise StorageError("Object storage access denied.") from exc
            if code in {"404", "NoSuchBucket", "NotFound"} or status_code == 404:
                logger.error("Object storage readiness check failed: bucket not found")
                raise StorageError("Object storage bucket unavailable.") from exc
            logger.error("Object storage readiness check failed: %s", type(exc).__name__)
            raise StorageError("Object storage unavailable.") from exc
        except BotoCoreError as exc:
            logger.error("Object storage readiness check failed: %s", type(exc).__name__)
            raise StorageError("Object storage unreachable.") from exc

    def list_objects(self, prefix_key: str = "") -> Iterator[tuple[str, datetime]]:
        if prefix_key:
            object_prefix = self.resolve_object_key(prefix_key).rstrip("/") + "/"
        elif self.prefix:
            object_prefix = f"{self.prefix}/"
        else:
            object_prefix = ""

        seen_keys: set[str] = set()
        try:
            paginator = self._client.get_paginator("list_objects_v2")
            for page in paginator.paginate(Bucket=self.bucket, Prefix=object_prefix):
                for item in page.get("Contents") or []:
                    raw_key = item.get("Key")
                    if not raw_key:
                        continue
                    logical_key = raw_key
                    if self.prefix and logical_key.startswith(f"{self.prefix}/"):
                        logical_key = logical_key[len(self.prefix) + 1 :]
                    normalized_key = validate_storage_key(logical_key)
                    if normalized_key in seen_keys:
                        continue
                    seen_keys.add(normalized_key)
                    last_mod = item.get("LastModified")
                    if isinstance(last_mod, datetime):
                        if last_mod.tzinfo is None:
                            last_mod = last_mod.replace(tzinfo=timezone.utc)
                    else:
                        last_mod = datetime.now(timezone.utc)
                    yield normalized_key, last_mod
        except (ClientError, BotoCoreError) as exc:
            logger.error("Object storage list_objects failed: %s", type(exc).__name__)
            raise StorageError("Failed to list objects in storage.") from exc
