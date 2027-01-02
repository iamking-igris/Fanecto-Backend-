"""Offline recovery helper: decrypt and restore a verified archive to an empty Neon project.

Run on an authorised recovery machine, never inside the production API.
"""
from __future__ import annotations

import getpass
import hashlib
import os
import re
import ssl
import subprocess
import sys
import tempfile
from pathlib import Path
from urllib.parse import unquote, urlsplit, parse_qs


def destination_env(live_url: str, recovery_url: str) -> dict:
    live, recovery = urlsplit(live_url), urlsplit(recovery_url)
    query = parse_qs(recovery.query)
    if (
        not live.hostname or not live.hostname.endswith(".neon.tech")
        or not recovery.hostname or not recovery.hostname.endswith(".neon.tech")
        or recovery.scheme not in ("postgresql", "postgres")
        or "-pooler" in recovery.hostname
        or live.hostname.replace("-pooler.", ".") == recovery.hostname
        or not recovery.username or not recovery.password or not recovery.path.strip("/")
        or query.get("sslmode") not in (["require"], ["verify-ca"], ["verify-full"])
        or set(query) - {"sslmode", "channel_binding"}
        or query.get("channel_binding", ["prefer"]) not in (["require"], ["prefer"], ["disable"])
    ):
        raise ValueError("Recovery requires a different direct Neon endpoint with TLS.")
    return {
        **{k: v for k, v in os.environ.items() if k in {"PATH", "HOME", "LANG", "LC_ALL"}},
        "PGHOST": recovery.hostname, "PGPORT": str(recovery.port or 5432),
        "PGUSER": unquote(recovery.username), "PGPASSWORD": unquote(recovery.password),
        "PGDATABASE": unquote(recovery.path[1:]), "PGSSLMODE": "verify-full",
        "PGSSLROOTCERT": ssl.get_default_verify_paths().cafile or "system",
        "PGCHANNELBINDING": query.get("channel_binding", ["prefer"])[0],
        "PGCONNECT_TIMEOUT": "15",
    }


EMPTY_QUERY = """
SELECT NOT EXISTS (
  SELECT 1 FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
  WHERE n.nspname NOT IN ('information_schema') AND n.nspname NOT LIKE 'pg_%'
  UNION ALL
  SELECT 1 FROM pg_proc p JOIN pg_namespace n ON n.oid = p.pronamespace
  WHERE n.nspname NOT IN ('information_schema') AND n.nspname NOT LIKE 'pg_%'
  UNION ALL
  SELECT 1 FROM pg_namespace WHERE nspname NOT IN ('public', 'information_schema')
  AND nspname NOT LIKE 'pg_%'
)
"""


def run():
    os.umask(0o077)
    archive = Path(input("Verified .dump or .dump.age file: ").strip()).expanduser()
    wrapped = archive.name.endswith(".dump.age")
    if not wrapped and not archive.name.endswith(".dump"):
        raise ValueError("Unsupported archive filename.")
    checksum = input("Verified SHA-256 from backup history: ").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", checksum):
        raise ValueError("A verified SHA-256 value is required.")
    with archive.open("rb") as file:
        if hashlib.file_digest(file, "sha256").hexdigest() != checksum:
            raise ValueError("Checksum mismatch; recovery stopped.")
    identity = Path(input("Offline age private key file: ").strip()).expanduser() if wrapped else None
    if not wrapped:
        with archive.open("rb") as file:
            if file.read(5) != b"PGDMP":
                raise ValueError("Invalid PostgreSQL archive.")
    live = getpass.getpass("Current live Neon connection URI (used only for comparison): ")
    recovery = getpass.getpass("New isolated Neon recovery connection URI: ")
    env = destination_env(live, recovery)
    print(f"Recovery destination: {env['PGHOST']}/{env['PGDATABASE']}")
    print("Verify this is an empty isolated recovery project. Do not connect production services to it yet.")
    if input("Type RESTORE ISOLATED to continue: ").strip() != "RESTORE ISOLATED":
        raise ValueError("Recovery cancelled.")
    check = subprocess.run(["psql", "-X", "--no-password", "--tuples-only", "--no-align",
                            "--set=ON_ERROR_STOP=1", "--command", EMPTY_QUERY],
                           env=env, stdin=subprocess.DEVNULL, capture_output=True, check=True, timeout=30)
    if check.stdout.strip() != b"t":
        raise ValueError("Destination is not empty; recovery stopped.")
    common = {k: v for k, v in env.items() if k in {"PATH", "HOME", "LANG", "LC_ALL"}}
    with tempfile.TemporaryDirectory(prefix="fanecto-recovery-") as tmp:
        dump = archive
        if wrapped:
            dump = Path(tmp) / "recovery.dump"
            subprocess.run(["age", "-d", "-i", str(identity), "-o", str(dump), str(archive)],
                           env=common, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL, check=True, timeout=1800)
        subprocess.run(["pg_restore", "--no-password", "--exit-on-error", "--single-transaction",
                        "--no-owner", "--no-privileges", "--dbname", env["PGDATABASE"], str(dump)],
                       env=env, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, check=True, timeout=7200)
    print("Restore completed in the isolated database. Validate and reconcile before any production switch.")


if __name__ == "__main__":
    try:
        run()
    except (ValueError, OSError, subprocess.SubprocessError):
        # No exception details, secrets, document names or raw SQL enter logs.
        print("Recovery stopped or failed. Check the archive, checksum, destination and permissions privately.", file=sys.stderr)
        sys.exit(1)
