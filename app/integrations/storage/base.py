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
    ) -> str:
        raise NotImplementedError

    @abstractmethod
    async def delete_object(self, *, object_key: str) -> None:
        raise NotImplementedError
