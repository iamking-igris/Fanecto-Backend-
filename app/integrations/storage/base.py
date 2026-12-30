from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass


@dataclass(frozen=True)
class UploadSlot:
    object_key: str
    upload_url: str
    public_url: str | None
    expires_in_seconds: int
    headers: dict[str, str]
    method: str = "PUT"


@dataclass(frozen=True)
class ObjectStat:
    size: int
    content_type: str | None


class StorageError(Exception):
    """The object store could not complete a request. Message is safe to show."""

    def __init__(self, message: str = "Object storage request failed") -> None:
        super().__init__(message)
        self.message = message


class StorageProvider(ABC):
    name: str = "base"

    @abstractmethod
    async def create_upload_slot(
        self,
        *,
        object_key: str,
        content_type: str,
        max_bytes: int,
        public: bool = False,
    ) -> UploadSlot:
        raise NotImplementedError

    @abstractmethod
    async def create_download_url(
        self,
        *,
        object_key: str,
        expires_in_seconds: int = 300,
        public: bool = False,
    ) -> str:
        raise NotImplementedError

    @abstractmethod
    async def stat_object(self, *, object_key: str, public: bool) -> ObjectStat | None:
        """Return size and content type, or None when the object is missing."""
        raise NotImplementedError

    @abstractmethod
    async def delete_object(self, *, object_key: str, public: bool = False) -> None:
        raise NotImplementedError

    @abstractmethod
    async def get_object_bytes(
        self, *, object_key: str, public: bool, max_bytes: int
    ) -> bytes | None:
        """Return object bytes, or None when the object is missing."""
        raise NotImplementedError

    @abstractmethod
    async def put_object_bytes(
        self,
        *,
        object_key: str,
        body: bytes,
        content_type: str,
        public: bool = False,
    ) -> None:
        raise NotImplementedError
