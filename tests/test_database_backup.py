"""All tests use synthetic data and an in-memory R2 double: no live secrets."""
from datetime import timedelta
from io import BytesIO
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

from app.services import database_backup as backup

ENV = {
    "BACKUP_NEON_URL": "postgresql://exporter:synthetic@ep-demo.neon.tech/neondb?sslmode=require&channel_binding=require",
    "BACKUP_R2_ACCOUNT_ID": "a" * 32,
    "BACKUP_R2_ACCESS_KEY_ID": "fake-access",
    "BACKUP_R2_SECRET_ACCESS_KEY": "fake-secret",
    "BACKUP_AGE_RECIPIENT": "age1" + "q" * 58,
}
LIVE = "postgresql://app:synthetic@ep-demo-pooler.neon.tech/neondb?sslmode=require"


class Storage:
    def __init__(self):
        self.objects = {}
        self.metadata = {}

    def put_object(self, Bucket, Key, Body, **kwargs):
        assert Bucket == backup.BUCKET
        self.objects[Key] = Body

    def get_object(self, Bucket, Key):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        return {"Body": BytesIO(self.objects[Key])}

    def upload_file(self, path, bucket, key, ExtraArgs):
        assert bucket == backup.BUCKET
        value = Path(path).read_bytes()
        if key.endswith(".age"):
            assert value.startswith(b"age-encryption.org/v1\n")
            assert b"synthetic plaintext" not in value
        else:
            assert key.endswith(".dump")
            assert ExtraArgs["Metadata"]["encryption-mode"] == "r2-managed"
        self.objects[key] = value
        self.metadata[key] = ExtraArgs["Metadata"]

    def download_file(self, bucket, key, path):
        Path(path).write_bytes(self.objects[key])

    def head_object(self, Bucket, Key):
        return {"ContentLength": len(self.objects[Key]), "Metadata": self.metadata[Key]}

    def generate_presigned_url(self, op, Params, ExpiresIn):
        assert op == "get_object" and ExpiresIn == 60
        return "https://test.r2.cloudflarestorage.com/example"


def record(status="running", age=timedelta()):
    stamp = (backup.now() - age).isoformat()
    return {"id": "a" * 32, "started_at": stamp, "status": status, "trigger": "manual"}


def fake_command(label, args, env, timeout):
    assert "synthetic" not in " ".join(args)
    assert "fake-secret" not in env.values()
    if label == "Database export":
        assert env["PGPASSWORD"] == "synthetic"
        assert env["PGSSLMODE"] == "verify-full"
        Path(args[-1]).write_bytes(b"synthetic plaintext")
    elif label == "Encryption":
        assert "PGPASSWORD" not in env
        Path(args[-2]).write_bytes(b"age-encryption.org/v1\nsynthetic ciphertext")


def test_requires_matching_direct_source():
    assert backup.config_issues(ENV, LIVE, tools=False) == []
    for url in [LIVE, ENV["BACKUP_NEON_URL"].replace("ep-demo", "ep-other"),
                ENV["BACKUP_NEON_URL"].replace("neondb", "other"),
                ENV["BACKUP_NEON_URL"].replace("sslmode=require", "sslmode=disable")]:
        assert backup.config_issues({**ENV, "BACKUP_NEON_URL": url}, LIVE, tools=False)
    assert backup.config_issues({**ENV, "BACKUP_AGE_RECIPIENT": "AGE-SECRET-KEY-1TEST"}, LIVE, tools=False)
    assert backup.config_issues({**ENV, "R2_BUCKET_NAME": backup.BUCKET}, LIVE, tools=False)


def test_disabled_and_operator_fail_closed(monkeypatch):
    monkeypatch.delenv("BACKUP_ENABLED", raising=False)
    monkeypatch.delenv("BACKUP_ADMIN_IDS", raising=False)
    assert not backup.enabled()
    assert not backup.operator("a")
    monkeypatch.setenv("BACKUP_ADMIN_IDS", "a, b ")
    assert backup.operator("a")
    assert not backup.operator("abc")


def test_encrypted_verified_round_trip(monkeypatch):
    monkeypatch.setattr(backup, "run_command", fake_command)
    s3 = Storage()
    row = record()
    row.update(backup.export_snapshot(s3, row, ENV), status="verified")
    backup.save_history(s3, [row])
    assert backup.read_history(s3)[0]["sha256"] == row["sha256"]
    assert backup.download_link(s3, row["id"]).startswith("https:")
    s3.objects[backup.archive_key(row)] += b"changed"
    with pytest.raises(backup.BackupError):
        backup.download_link(s3, row["id"])


def test_encryption_failure_never_uploads(monkeypatch):
    def fail(label, args, env, timeout):
        if label == "Encryption":
            raise backup.BackupError("Encryption failed.")
        fake_command(label, args, env, timeout)
    monkeypatch.setattr(backup, "run_command", fail)
    s3 = Storage()
    with pytest.raises(backup.BackupError):
        backup.export_snapshot(s3, record(), ENV)
    assert not s3.objects


def test_readback_mismatch_never_verified(monkeypatch):
    monkeypatch.setattr(backup, "run_command", fake_command)
    s3 = Storage()
    def corrupt(bucket, key, path):
        Path(path).write_bytes(b"wrong")
    s3.download_file = corrupt
    with pytest.raises(backup.BackupError, match="checksum"):
        backup.export_snapshot(s3, record(), ENV)


def test_retention_and_schedule():
    stamp = backup.now()
    assert backup.schedule_due([], stamp)
    assert not backup.schedule_due([record("verified", timedelta(hours=1))], stamp)
    assert backup.schedule_due([record("verified", timedelta(hours=7))], stamp)
    assert not backup.schedule_due([record("failed", timedelta(minutes=5))], stamp)
    assert backup.schedule_due([record("failed", timedelta(minutes=20))], stamp)
    assert len(backup.retained([record(), record(age=timedelta(days=31))])) == 1


def test_unverified_and_invalid_id_not_downloadable():
    s3 = Storage()
    backup.save_history(s3, [record()])
    with pytest.raises(backup.BackupError):
        backup.download_link(s3, "a" * 32)
    with pytest.raises(backup.BackupError):
        backup.download_link(s3, "../other/file")


@pytest.mark.asyncio
async def test_disabled_job_does_not_connect(monkeypatch):
    monkeypatch.delenv("BACKUP_ENABLED", raising=False)
    with pytest.raises(backup.BackupError):
        await backup.start_backup()


def test_api_role_and_operator_permissions(client, monkeypatch):
    from test_frontend_contract import _auth, _db_exec, _register
    monkeypatch.delenv("BACKUP_ENABLED", raising=False)
    monkeypatch.delenv("BACKUP_ADMIN_IDS", raising=False)
    token, student = _register(client, "seeker")
    admin_token, admin = _register(client, "seeker")
    _db_exec("UPDATE users SET role='admin' WHERE id=?", (admin["id"],))
    route = "/api/v1/admin/backups"
    assert client.get(route).status_code == 401
    assert client.get(route, headers=_auth(token)).status_code == 403
    assert client.post(route, headers=_auth(token)).status_code == 403
    monkeypatch.setenv("BACKUP_ADMIN_IDS", student["id"])
    assert client.post(route, headers=_auth(token)).status_code == 403
    response = client.get(route, headers=_auth(admin_token))
    assert response.status_code == 200, response.text
    assert response.headers["Cache-Control"] == "private, no-store"
    assert response.json()["enabled"] is False
    assert response.json()["can_manage"] is False
    assert client.post(route, headers=_auth(admin_token)).status_code == 403
    assert client.post(route + "/" + "a"*32 + "/download", headers=_auth(admin_token)).status_code == 403
    monkeypatch.setenv("BACKUP_ADMIN_IDS", admin["id"])
    assert client.get(route, headers=_auth(admin_token)).json()["can_manage"] is True
    assert client.post(route, headers=_auth(admin_token)).status_code == 409


@pytest.mark.asyncio
async def test_scheduler_persists_verified_state_and_skips_recent(monkeypatch):
    import asyncio
    class Lock:
        closed = False
        async def fetchval(self, *args):
            assert not self.closed
            return 1
        async def close(self):
            self.closed = True

    s3 = Storage()
    connections = []
    async def lock():
        conn = Lock()
        connections.append(conn)
        return conn
    monkeypatch.setattr(backup, "enabled", lambda: True)
    monkeypatch.setattr(backup, "configuration", lambda: [])
    monkeypatch.setattr(backup, "open_lock", lock)
    monkeypatch.setattr(backup, "client", lambda: s3)
    monkeypatch.setattr(backup, "export_snapshot", lambda *args: {"sha256": "a"*64, "size_bytes": 12})
    monkeypatch.setattr(backup, "_local_lock", asyncio.Lock())
    run_id = await backup.start_backup()
    assert run_id
    await backup.finish_active()
    history = backup.read_history(s3)
    assert history[0]["id"] == run_id
    assert history[0]["status"] == "verified"
    assert connections[0].closed
    assert await backup.start_backup() is None
    assert connections[1].closed
    with pytest.raises(backup.BackupError, match="15 minutes"):
        await backup.start_backup("admin")


def test_recovery_helper_rejects_live_database():
    from scripts.restore_database_backup import destination_env
    live = LIVE
    with pytest.raises(ValueError):
        destination_env(live, ENV["BACKUP_NEON_URL"])
    with pytest.raises(ValueError):
        destination_env(live, ENV["BACKUP_NEON_URL"].replace("ep-demo", "ep-test").replace("sslmode=require", "sslmode=disable"))
    result = destination_env(live, ENV["BACKUP_NEON_URL"].replace("ep-demo", "ep-test"))
    assert result["PGHOST"] == "ep-test.neon.tech"
    assert result["PGSSLMODE"] == "verify-full"


def test_r2_managed_mode_explicit_and_no_age_dependency(monkeypatch):
    env = {k: v for k, v in ENV.items() if k != "BACKUP_AGE_RECIPIENT"}
    assert backup.config_issues(env, LIVE, tools=False)
    assert backup.config_issues({**env, "BACKUP_ENCRYPTION_MODE": "typo"}, LIVE, tools=False)
    env["BACKUP_ENCRYPTION_MODE"] = "r2-managed"
    monkeypatch.setattr(backup.shutil, "which", lambda tool: None if tool == "age" else "/test/" + tool)
    assert backup.config_issues(env, LIVE) == []
    def only_pg(label, args, env, timeout):
        assert label != "Encryption"
        fake_command(label, args, env, timeout)
    monkeypatch.setattr(backup, "run_command", only_pg)
    s3 = Storage()
    row = record()
    row.update(backup.export_snapshot(s3, row, env), status="verified")
    assert row["encryption_mode"] == "r2-managed"
    assert backup.archive_key(row).endswith(".dump")
    backup.save_history(s3, [row])
    with pytest.raises(backup.BackupError, match="private R2 console"):
        backup.download_link(s3, row["id"])


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["neon_connection", "r2_history_read", "r2_history_write"])
async def test_manual_start_reports_safe_stage_and_releases_lock(monkeypatch, stage):
    import asyncio

    class Lock:
        closed = False
        async def close(self):
            self.closed = True

    conn = Lock()
    s3 = Storage()
    async def lock():
        if stage == "neon_connection":
            raise RuntimeError("synthetic private connection detail")
        return conn

    def fail(*args):
        raise RuntimeError("synthetic private storage detail")

    monkeypatch.setattr(backup, "enabled", lambda: True)
    monkeypatch.setattr(backup, "configuration", lambda: [])
    monkeypatch.setattr(backup, "open_lock", lock)
    monkeypatch.setattr(backup, "client", lambda: s3)
    monkeypatch.setattr(backup, "_local_lock", asyncio.Lock())
    monkeypatch.setattr(backup, "_active", None)
    if stage == "r2_history_read":
        monkeypatch.setattr(backup, "read_history", fail)
    if stage == "r2_history_write":
        monkeypatch.setattr(backup, "save_history", fail)
    with pytest.raises(backup.BackupStartError) as err:
        await backup.start_backup("admin")
    assert err.value.stage == stage
    assert "synthetic private" not in str(err.value)
    assert backup._active is None
    assert conn.closed == (stage != "neon_connection")


@pytest.mark.asyncio
async def test_manual_backup_creates_verified_snapshot(monkeypatch):
    import asyncio

    class Lock:
        async def fetchval(self, *args):
            return 1
        async def close(self):
            pass

    async def lock():
        return Lock()

    s3 = Storage()
    monkeypatch.setattr(backup, "enabled", lambda: True)
    monkeypatch.setattr(backup, "configuration", lambda: [])
    monkeypatch.setattr(backup, "open_lock", lock)
    monkeypatch.setattr(backup, "client", lambda: s3)
    monkeypatch.setattr(backup, "export_snapshot", lambda *args: {"sha256": "a"*64, "size_bytes": 12})
    monkeypatch.setattr(backup, "_local_lock", asyncio.Lock())
    monkeypatch.setattr(backup, "_active", None)
    run_id = await backup.start_backup("admin")
    assert run_id
    await backup.finish_active()
    history = backup.read_history(s3)
    assert history[0]["id"] == run_id
    assert history[0]["trigger"] == "manual"
    assert history[0]["status"] == "verified"
