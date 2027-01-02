"""Private PostgreSQL snapshots. No restore privileges in the web service."""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import re
import shutil
import ssl
import subprocess
import tempfile
import uuid
from contextlib import suppress
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

import asyncpg
import boto3
from botocore.config import Config
from botocore.exceptions import ClientError

from app.core.config import get_settings

log = logging.getLogger(__name__)
BUCKET = "fanecto-db-backups"
STATE_KEY = "control/history-v1.json"
INTERVAL = timedelta(hours=6)
RETENTION = timedelta(days=30)
RETRY = timedelta(minutes=15)
LOCK_ID = 625271840185
REQUIRED = ("BACKUP_NEON_URL", "BACKUP_R2_ACCOUNT_ID", "BACKUP_R2_ACCESS_KEY_ID",
            "BACKUP_R2_SECRET_ACCESS_KEY")
MODES = {"age", "r2-managed"}
RUN_ID = re.compile(r"^[0-9a-f]{32}$")
_local_lock = asyncio.Lock()
_active: asyncio.Task | None = None


class BackupError(Exception):
    """Only fixed, secret-free messages may be exposed."""


class BackupStartError(BackupError):
    """A safe, stage-specific failure while starting a backup."""
    MESSAGES = {
        "neon_connection": "Could not connect to the backup Neon database or acquire its coordination lock.",
        "r2_history_read": "Could not read backup history from private R2 storage.",
        "r2_history_write": "Could not write backup history to private R2 storage. Check the backup bucket write permission.",
    }

    def __init__(self, stage, cause):
        self.stage = stage
        super().__init__(self.MESSAGES[stage])
        log.error("Backup startup failed at %s (%s)", stage, type(cause).__name__)


def now():
    return datetime.now(timezone.utc)


def enabled():
    return os.environ.get("BACKUP_ENABLED", "").lower() == "true"


def operator(user_id):
    return str(user_id) in {value.strip() for value in os.environ.get("BACKUP_ADMIN_IDS", "").split(",") if value.strip()}


def source_identity(url):
    p = urlsplit(url)
    return (p.hostname.replace("-pooler.", ".") if p.hostname else "", p.port or 5432, unquote(p.path))


def pg_environment(env):
    p = urlsplit(env["BACKUP_NEON_URL"])
    options = parse_qs(p.query)
    return {"PGHOST": p.hostname, "PGPORT": str(p.port or 5432),
            "PGUSER": unquote(p.username), "PGPASSWORD": unquote(p.password),
            "PGDATABASE": unquote(p.path[1:]), "PGSSLMODE": "verify-full",
            "PGSSLROOTCERT": ssl.get_default_verify_paths().cafile or "system",
            "PGCHANNELBINDING": options.get("channel_binding", ["prefer"])[0],
            "PGCONNECT_TIMEOUT": "15"}


def encryption_mode(env):
    return env.get("BACKUP_ENCRYPTION_MODE", "age").strip().lower()


def config_issues(env, live_url, *, tools=True):
    mode = encryption_mode(env)
    issues = [name for name in REQUIRED if not env.get(name, "").strip()]
    if mode not in MODES:
        issues.append("BACKUP_ENCRYPTION_MODE (age or r2-managed)")
    if mode == "age" and not re.fullmatch(r"age1[0-9a-z]{58}", env.get("BACKUP_AGE_RECIPIENT", "")):
        issues.append("BACKUP_AGE_RECIPIENT (public key required)")
    if "BACKUP_NEON_URL" not in issues:
        try:
            p = urlsplit(env["BACKUP_NEON_URL"])
            q = parse_qs(p.query)
            if (p.scheme not in {"postgresql", "postgres"} or not p.hostname
                or not p.hostname.endswith(".neon.tech") or "-pooler" in p.hostname
                or not p.username or not p.password or not p.path.strip("/")
                or q.get("sslmode") not in (["require"], ["verify-ca"], ["verify-full"])
                or set(q) - {"sslmode", "channel_binding"}
                or q.get("channel_binding", ["prefer"]) not in (["require"], ["prefer"], ["disable"])
                or source_identity(env["BACKUP_NEON_URL"]) != source_identity(live_url)):
                raise ValueError
        except (ValueError, KeyError, TypeError):
            issues.append("BACKUP_NEON_URL (direct URI for the same live database with TLS)")
    if "BACKUP_R2_ACCOUNT_ID" not in issues and not re.fullmatch(r"[0-9a-fA-F]{32}", env["BACKUP_R2_ACCOUNT_ID"]):
        issues.append("BACKUP_R2_ACCOUNT_ID (invalid)")
    if env.get("BACKUP_R2_ACCESS_KEY_ID") and env.get("BACKUP_R2_ACCESS_KEY_ID") == env.get("R2_ACCESS_KEY_ID"):
        issues.append("Backup R2 credentials must be separate from application media credentials")
    if BUCKET in {env.get("R2_BUCKET_NAME"), env.get("R2_PUBLIC_BUCKET_NAME")}:
        issues.append("Backup bucket must be separate from application media buckets")
    if tools:
        required_tools = ("pg_dump", "pg_restore", "age") if mode == "age" else ("pg_dump", "pg_restore")
        issues.extend(f"Missing executable: {name}" for name in required_tools if not shutil.which(name))
    return issues


def configuration():
    return config_issues(os.environ, get_settings().database_url)


def client():
    return boto3.client("s3", endpoint_url=f"https://{os.environ['BACKUP_R2_ACCOUNT_ID'].lower()}.r2.cloudflarestorage.com",
                        region_name="auto", aws_access_key_id=os.environ["BACKUP_R2_ACCESS_KEY_ID"],
                        aws_secret_access_key=os.environ["BACKUP_R2_SECRET_ACCESS_KEY"],
                        config=Config(signature_version="s3v4", connect_timeout=5, read_timeout=30,
                                      retries={"mode": "standard", "total_max_attempts": 3},
                                      request_checksum_calculation="when_required", response_checksum_validation="when_required"))


def read_history(s3):
    try:
        response = s3.get_object(Bucket=BUCKET, Key=STATE_KEY)
    except ClientError as exc:
        if exc.response["Error"]["Code"] in {"NoSuchKey", "404"}:
            return []
        raise
    with response["Body"] as body:
        raw = body.read(512 * 1024 + 1)
    if len(raw) > 512 * 1024:
        raise BackupError("Backup history is invalid.")
    history = json.loads(raw)
    if not isinstance(history, list) or any(not isinstance(row, dict) or not RUN_ID.fullmatch(str(row.get("id", ""))) for row in history):
        raise BackupError("Backup history is invalid.")
    return history


def retained(history, timestamp=None):
    cutoff = (timestamp or now()) - RETENTION
    return [row for row in history if datetime.fromisoformat(row["started_at"]) >= cutoff][:500]


def save_history(s3, history):
    s3.put_object(Bucket=BUCKET, Key=STATE_KEY, Body=json.dumps(retained(history)).encode(),
                  ContentType="application/json", CacheControl="no-store")


def run_command(label, args, env, timeout):
    try:
        subprocess.run(args, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=timeout)
    except (OSError, subprocess.SubprocessError):
        raise BackupError(f"{label} failed.") from None


def digest(path):
    with path.open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


def archive_key(row):
    stamp = datetime.fromisoformat(row["started_at"])
    if not RUN_ID.fullmatch(row["id"]):
        raise BackupError("Invalid backup identifier.")
    mode = row.get("encryption_mode", "age")
    if mode not in MODES:
        raise BackupError("Invalid backup encryption mode.")
    extension = ".dump.age" if mode == "age" else ".dump"
    return f"neon/{stamp:%Y/%m/%d}/{stamp:%Y%m%dT%H%M%SZ}-{row['id']}{extension}"


def export_snapshot(s3, row, env):
    mode = encryption_mode(env)
    if mode not in MODES or row.get("encryption_mode", mode) != mode:
        raise BackupError("Backup encryption mode is invalid or changed.")
    # No application keys, database URI or R2 credentials in subprocess args.
    common = {k: v for k, v in env.items() if k in {"PATH", "HOME", "LANG", "LC_ALL", "TMPDIR"}}
    with tempfile.TemporaryDirectory(prefix="fanecto-db-") as folder:
        work = Path(folder)
        plain, encrypted, downloaded = (work / filename for filename in ("database.dump", "database.dump.age", "verified.age"))
        run_command("Database export", ["pg_dump", "--no-password", "--format=custom", "--lock-wait-timeout=30s",
                                         "--file", str(plain)], {**common, **pg_environment(env)}, 900)
        if not plain.is_file() or plain.stat().st_size == 0:
            raise BackupError("Database export was empty.")
        run_command("Archive validation", ["pg_restore", "--file=/dev/null", str(plain)], common, 300)
        if mode == "age":
            run_command("Encryption", ["age", "--recipient", env["BACKUP_AGE_RECIPIENT"], "--output", str(encrypted), str(plain)], common, 300)
            if not encrypted.is_file():
                raise BackupError("Encryption did not create a file.")
            with encrypted.open("rb") as file:
                if file.readline(64) != b"age-encryption.org/v1\n":
                    raise BackupError("Invalid encrypted archive.")
            plain.unlink()
            upload = encrypted
        else:
            # R2 encrypts at rest automatically. HTTPS protects transfer. The
            # downloaded archive is readable, so never issue browser links.
            upload = plain
        checksum = digest(upload)
        size = upload.stat().st_size
        key = archive_key({**row, "encryption_mode": mode})
        extension = ".dump.age" if mode == "age" else ".dump"
        s3.upload_file(str(upload), BUCKET, key, ExtraArgs={"ContentType": "application/octet-stream",
                       "Metadata": {"sha256": checksum, "encryption-mode": mode},
                       "ContentDisposition": 'attachment; filename="fanecto-' + row["id"] + extension + '"'})
        s3.download_file(BUCKET, key, str(downloaded))
        if downloaded.stat().st_size != size or digest(downloaded) != checksum:
            raise BackupError("Uploaded copy failed checksum validation.")
        return {"size_bytes": size, "sha256": checksum, "encryption_mode": mode}



def schedule_due(history, timestamp):
    if not history:
        return True
    latest = history[0]
    elapsed = timestamp - datetime.fromisoformat(latest["started_at"])
    return elapsed >= (INTERVAL if latest["status"] == "verified" else RETRY)


async def open_lock():
    # Use a dedicated unpooled connection: session locks are unsafe through transaction pooling.
    params = pg_environment(os.environ)
    conn = await asyncpg.connect(host=params["PGHOST"], port=int(params["PGPORT"]), user=params["PGUSER"],
                                 password=params["PGPASSWORD"], database=params["PGDATABASE"],
                                 ssl=ssl.create_default_context(), timeout=10, command_timeout=10)
    try:
        if await conn.fetchval("SELECT pg_try_advisory_lock($1::bigint)", LOCK_ID):
            return conn
        await conn.close()
        return None
    except BaseException:
        await conn.close()
        raise


async def notify_failed(row):
    # Uses existing transactional outbox; never sends the snapshot or credentials.
    from app.database.session import get_session_factory
    from app.services.email_delivery import enqueue
    from app.models.user import User
    from sqlalchemy import select
    try:
        async with get_session_factory()() as db:
            ids = [value.strip() for value in os.environ.get("BACKUP_ADMIN_IDS", "").split(",") if value.strip()]
            if ids:
                for user in await db.scalars(select(User).where(User.id.in_(ids), User.role == "admin")):
                    enqueue(db, user.id, "security", "Fanecto database backup failed",
                            "The latest scheduled or manual database backup could not be verified. Review Backup & Recovery in the Control Centre.",
                            "/admin/backups")
                await db.commit()
    except Exception:
        log.warning("Backup failure notification unavailable")


async def complete_backup(conn, s3, history, row):
    global _active
    try:
        worker = asyncio.create_task(asyncio.to_thread(export_snapshot, s3, row, dict(os.environ)))
        # Keep this dedicated session open during the export; guard against an
        # idle connection timeout by periodically checking it.
        lock_lost = False
        while not worker.done():
            await asyncio.wait({worker}, timeout=20)
            if not worker.done():
                try:
                    await conn.fetchval("SELECT 1")
                except Exception:
                    lock_lost = True
        result = await worker
        if lock_lost:
            raise BackupError("Backup coordination connection was lost.")
        await conn.fetchval("SELECT 1")
        row.update(result, status="verified", finished_at=now().isoformat())
        await asyncio.to_thread(save_history, s3, history)
        log.info("Database backup verified: %s", row["id"])
    except Exception as exc:
        row.update(status="failed", finished_at=now().isoformat(),
                   error=str(exc) if isinstance(exc, BackupError) else "Backup service or storage failed.")
        # Never overwrite another worker's manifest after losing the lock.
        try:
            await conn.fetchval("SELECT 1")
            await asyncio.to_thread(save_history, s3, history)
        except Exception:
            log.warning("Backup status persistence unavailable")
        log.error("Database backup failed: %s", row["id"])
        await notify_failed(row)
    finally:
        with suppress(Exception):
            await conn.close()
        _active = None


async def start_backup(actor_id=None):
    global _active
    if not enabled() or configuration():
        raise BackupError("Backup service is disabled or not configured.")
    async with _local_lock:
        if _active and not _active.done():
            return None
        try:
            conn = await open_lock()
        except Exception as exc:
            raise BackupStartError("neon_connection", exc) from None
        if conn is None:
            return None
        handed_off = False
        stage = "r2_history_read"
        try:
            s3 = client()
            history = retained(await asyncio.to_thread(read_history, s3))
            stage = "r2_history_write"
            stamp = now()
            # Holding the distributed lock means a previous running record was
            # interrupted (process restart, host shutdown, etc.).
            for row in history:
                if row["status"] == "running":
                    row.update(status="interrupted", finished_at=stamp.isoformat(),
                               error="Previous backup stopped before verification.")
            if actor_id is None and not schedule_due(history, stamp):
                if history and history[0]["status"] == "interrupted":
                    await asyncio.to_thread(save_history, s3, history)
                return None
            # Limit manual retry storms across processes.
            if actor_id is not None and history and stamp - datetime.fromisoformat(history[0]["started_at"]) < RETRY:
                raise BackupError("Wait 15 minutes before starting another backup.")
            row = {"id": uuid.uuid4().hex, "started_at": stamp.isoformat(), "status": "running",
                   "trigger": "manual" if actor_id else "scheduled", "actor_id": actor_id,
                   "encryption_mode": encryption_mode(os.environ)}
            history.insert(0, row)
            await asyncio.to_thread(save_history, s3, history)
            _active = asyncio.create_task(complete_backup(conn, s3, history, row))
            handed_off = True
            return row["id"]
        except BackupError:
            raise
        except Exception as exc:
            raise BackupStartError(stage, exc) from None
        finally:
            if not handed_off:
                with suppress(Exception):
                    await conn.close()


async def backup_loop():
    # Disabled by default; do not touch R2/Neon on ordinary deployments.
    while True:
        if enabled() and not configuration():
            try:
                await start_backup()
            except Exception:
                log.error("Backup scheduler could not start a snapshot")
        await asyncio.sleep(60)


async def finish_active():
    if _active:
        await asyncio.shield(_active)


async def status(user_id):
    issues = configuration()
    ready = not issues
    history = []
    if enabled() and ready:
        history = retained(await asyncio.to_thread(read_history, client()))
    latest_success = next((row for row in history if row["status"] == "verified"), None)
    next_due = (datetime.fromisoformat(latest_success["started_at"]) + INTERVAL) if latest_success else None
    return {"enabled": enabled(), "ready": ready, "issues": issues, "can_manage": operator(user_id),
            "interval_hours": 6, "retention_days": 30, "encryption_mode": encryption_mode(os.environ),
            "last_verified_at": latest_success["finished_at"] if latest_success else None,
            "next_due_at": next_due.isoformat() if next_due else None,
            "overdue": bool(enabled() and (next_due is None or now() > next_due + RETRY)),
            "total_verified_bytes": sum(row.get("size_bytes", 0) for row in history if row["status"] == "verified"),
            "history": [{k: v for k, v in row.items() if k != "actor_id"} for row in history]}


def download_link(s3, backup_id):
    if not RUN_ID.fullmatch(backup_id):
        raise BackupError("Backup not found.")
    row = next((row for row in retained(read_history(s3)) if row["id"] == backup_id and row["status"] == "verified"), None)
    if row is None:
        raise BackupError("Verified backup not found.")
    if row.get("encryption_mode", "age") != "age":
        raise BackupError("Cloudflare-managed archives must be recovered through the private R2 console.")
    key = archive_key(row)
    info = s3.head_object(Bucket=BUCKET, Key=key)
    if info["ContentLength"] != row["size_bytes"] or info["Metadata"].get("sha256") != row["sha256"]:
        raise BackupError("Stored backup no longer matches the verified metadata.")
    return s3.generate_presigned_url("get_object", Params={"Bucket": BUCKET, "Key": key}, ExpiresIn=60)
