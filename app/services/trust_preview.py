"""Admin-only document preview rendering transport."""
from __future__ import annotations

import asyncio
import os
from pathlib import Path
import sys

MAX_PAGES = 200
MAX_OUTPUT = 4 * 1024 * 1024
RENDER_DEADLINE_SECONDS = 15


class PreviewDocumentError(Exception):
    """Unreadable, unsupported, or oversized evidence."""


class PreviewUnavailable(Exception):
    """The bounded rendering worker could not complete."""


async def render_page(data: bytes, mime: str, page: int) -> tuple[int, bytes]:
    # Do not give a document renderer database keys, storage credentials, etc.
    env = {key: os.environ[key] for key in ("PATH", "PYTHONPATH", "LANG", "LC_ALL") if key in os.environ}
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    try:
        proc = await asyncio.create_subprocess_exec(
            sys.executable, "-m", "app.services.trust_preview_worker", mime, str(page),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=env,
            cwd=Path(__file__).resolve().parents[2],
        )
    except OSError:
        raise PreviewUnavailable from None
    try:
        output, _ = await asyncio.wait_for(proc.communicate(data), timeout=RENDER_DEADLINE_SECONDS)
    except (asyncio.TimeoutError, asyncio.CancelledError) as exc:
        if proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
        await proc.wait()
        if isinstance(exc, asyncio.CancelledError):
            raise
        raise PreviewUnavailable from None
    if proc.returncode == 2:
        raise PreviewDocumentError
    if proc.returncode != 0:
        raise PreviewUnavailable
    count, separator, jpeg = output.partition(b"\n")
    if not separator or len(count) > 3 or not count.isdigit():
        raise PreviewUnavailable
    pages = int(count)
    if not 1 <= page <= pages <= MAX_PAGES or not jpeg.startswith(b"\xff\xd8\xff") or len(jpeg) > MAX_OUTPUT:
        raise PreviewUnavailable
    return pages, jpeg
