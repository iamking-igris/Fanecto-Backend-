#!/usr/bin/env python3
"""Generate WebP thumb and medium variants for existing display images.

Safe to re-run. Images that already have both variant objects are skipped.
This script does not change CORS, buckets, or original files.

From the backend repo root:

    python scripts/backfill_image_variants.py --dry-run
    python scripts/backfill_image_variants.py --limit 50
    python scripts/backfill_image_variants.py
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path
from urllib.parse import unquote, urlparse

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from sqlalchemy import select

from app.database.session import get_session_factory
from app.integrations.storage.factory import get_storage_provider
from app.integrations.storage.purposes import InvalidObjectKey, parse_object_key
from app.models.property import PropertyImage
from app.models.roommate import RoommateListing
from app.models.user import User
from app.services.image_variants import (
    DISPLAY_IMAGE_PURPOSES,
    ensure_variants_for_key,
    is_display_image_key,
    variant_object_key,
)
import app.models  # noqa: F401


def _object_key_from_image_ref(value: str) -> str | None:
    raw = (value or "").strip()
    if not raw:
        return None
    if "://" in raw:
        path = unquote(urlparse(raw).path).lstrip("/")
        if path.startswith("api/v1/files/"):
            path = path[len("api/v1/files/") :]
        raw = path
    try:
        parsed = parse_object_key(raw)
    except InvalidObjectKey:
        return None
    if parsed.purpose not in DISPLAY_IMAGE_PURPOSES:
        return None
    return parsed.key


async def _variants_present(object_key: str) -> bool:
    storage = get_storage_provider()
    thumb = await storage.stat_object(
        object_key=variant_object_key(object_key, "thumb"), public=True
    )
    medium = await storage.stat_object(
        object_key=variant_object_key(object_key, "medium"), public=True
    )
    return bool(thumb and thumb.size > 0 and medium and medium.size > 0)


async def _collect_keys(db) -> list[tuple[str, str]]:
    """Return (kind, object_key) pairs, unique by object key."""
    seen: set[str] = set()
    items: list[tuple[str, str]] = []

    images = (await db.scalars(select(PropertyImage).order_by(PropertyImage.created_at, PropertyImage.id))).all()
    for image in images:
        if image.object_key in seen or not is_display_image_key(image.object_key):
            continue
        seen.add(image.object_key)
        items.append(("property_image", image.object_key))

    users = (
        await db.scalars(
            select(User).where(User.avatar_object_key.is_not(None)).order_by(User.created_at, User.id)
        )
    ).all()
    for user in users:
        key = user.avatar_object_key
        if not key or key in seen or not is_display_image_key(key):
            continue
        seen.add(key)
        items.append(("avatar", key))

    listings = (await db.scalars(select(RoommateListing).order_by(RoommateListing.created_at, RoommateListing.id))).all()
    for listing in listings:
        for value in listing.images or []:
            if not isinstance(value, str):
                continue
            key = _object_key_from_image_ref(value)
            if not key or key in seen:
                continue
            seen.add(key)
            items.append(("roommate_photo", key))
    return items


async def run(*, dry_run: bool, limit: int | None) -> int:
    factory = get_session_factory()
    processed = 0
    skipped = 0
    generated = 0
    failed = 0
    async with factory() as db:
        items = await _collect_keys(db)
        for kind, object_key in items:
            if limit is not None and processed >= limit:
                break
            already = False
            try:
                already = await _variants_present(object_key)
            except Exception as exc:
                print(f"stat-failed kind={kind} key={object_key} error={type(exc).__name__}")
            if already:
                skipped += 1
                if kind == "property_image":
                    rows = (
                        await db.scalars(select(PropertyImage).where(PropertyImage.object_key == object_key))
                    ).all()
                    for row in rows:
                        row.thumb_object_key = variant_object_key(object_key, "thumb")
                        row.medium_object_key = variant_object_key(object_key, "medium")
                elif kind == "avatar":
                    users = (
                        await db.scalars(select(User).where(User.avatar_object_key == object_key))
                    ).all()
                    for user in users:
                        user.avatar_thumb_object_key = variant_object_key(object_key, "thumb")
                        user.avatar_medium_object_key = variant_object_key(object_key, "medium")
                continue

            processed += 1
            print(f"{'dry-run ' if dry_run else ''}generate kind={kind} key={object_key}")
            if dry_run:
                continue
            keys = await ensure_variants_for_key(object_key)
            if keys.thumb_object_key and keys.medium_object_key:
                generated += 1
            else:
                failed += 1
                print(
                    f"incomplete kind={kind} key={object_key} "
                    f"thumb={bool(keys.thumb_object_key)} medium={bool(keys.medium_object_key)}"
                )
            if kind == "property_image":
                rows = (
                    await db.scalars(select(PropertyImage).where(PropertyImage.object_key == object_key))
                ).all()
                for row in rows:
                    row.thumb_object_key = keys.thumb_object_key
                    row.medium_object_key = keys.medium_object_key
            elif kind == "avatar":
                users = (
                    await db.scalars(select(User).where(User.avatar_object_key == object_key))
                ).all()
                for user in users:
                    user.avatar_thumb_object_key = keys.thumb_object_key
                    user.avatar_medium_object_key = keys.medium_object_key
        if not dry_run:
            await db.commit()
        else:
            await db.rollback()

    print(
        f"done dry_run={dry_run} generated={generated} skipped={skipped} "
        f"failed={failed} considered_limit={limit}"
    )
    # Corrupt originals stay without variants. The job itself still finished.
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(description="Backfill listing image WebP variants")
    parser.add_argument("--dry-run", action="store_true", help="Print work without writing variants")
    parser.add_argument("--limit", type=int, default=None, help="Generate at most this many missing images")
    args = parser.parse_args()
    if args.limit is not None and args.limit < 1:
        parser.error("--limit must be >= 1")
    raise SystemExit(asyncio.run(run(dry_run=args.dry_run, limit=args.limit)))


if __name__ == "__main__":
    main()
