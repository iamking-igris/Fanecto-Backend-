# Fanecto database backup & recovery

The optional backend scheduler performs a compressed custom-format PostgreSQL
dump every six hours, encrypts it with age, uploads it to a **separate private**
R2 bucket, downloads the encrypted object, and compares SHA-256. It records
metadata in R2 independently of Neon. It retries after 15 minutes if a run
fails. The first eligible run starts automatically; a missed backup is picked
up when the service returns. No GitHub Actions required.

## Configure and deploy

1. Create an R2 bucket named exactly `fanecto-db-backups`. Keep public access,
   r2.dev, and custom domains disabled. Create an **Object Read & Write**
   token restricted to this bucket only. Do not reuse the media token.
   Set an R2 lifecycle rule to expire objects under prefix `neon/` after
   30 days. Do not expire `control/` (the scheduler trims history itself).
   Also configure incomplete multipart uploads to expire. Consider an
   appropriate bucket lock or separate backup account for protection against
   accidental deletion; align retention with the privacy policy.
2. In Neon, select the same database and branch used by the backend.
   Obtain a direct (pooling OFF) TLS connection string. Prefer a dedicated
   read-only export role with full read access to all necessary schemas,
   tables, sequences, and large objects, including future objects; row-level
   security must not cause tables to be omitted. Validate the permissions
   with a test restore. No raw customer data is needed for development.
3. On a trusted offline-capable machine with age installed, generate the
   recovery key once:
   ```sh
   umask 077
   age-keygen -o fanecto-backup-key.txt
   ```
   Copy the public age1... recipient into the hosting secret environment.
   Keep the private file encrypted/offline in two secure locations managed
   by the authorised recovery operators. Never upload it to the app, R2,
   GitHub, a browser, or a chat. If it is lost, backups cannot be decrypted.
4. Supply these variables to the **backend host**, not Vercel:
   - `BACKUP_ENABLED=false` (enable only after testing)
   - `BACKUP_NEON_URL`: direct URL with `sslmode=require` or stronger;
     same host/branch/database as DATABASE_URL (pooled host allowed for
     DATABASE_URL only)
   - `BACKUP_R2_ACCOUNT_ID`
   - `BACKUP_R2_ACCESS_KEY_ID`
   - `BACKUP_R2_SECRET_ACCESS_KEY`
   - `BACKUP_AGE_RECIPIENT`: public key only
   - `BACKUP_ADMIN_IDS`: comma-separated exact Fanecto user IDs for the
     authorised admin accounts. Only these admins may create or download
     encrypted backups. Other admins can view operational status.
5. Deployment must have pg_dump, pg_restore, and age on PATH. A separate
   optional `Dockerfile.backup` provides PostgreSQL 18 client, age, Python
   and the existing API. Select this Dockerfile for the backend deployment
   if your hosting runtime lacks the executables. Use the existing
   pre-deployment migration command (`alembic upgrade head`) and existing
   environment settings. Do not start a PostgreSQL server inside this image.
   Alternatively install the three executables through your host's build
   configuration. The PostgreSQL client must be at least the server's major
   version. No additional DB migration is required for this feature.
6. Test on a disposable Neon database and dedicated test R2 account/bucket
   first. Set BACKUP_ENABLED=true there, inspect Admin → Backup & Recovery,
   wait for verified status, download the encrypted sample, and complete the
   restore drill below before enabling production. The first production
   backup should also be tested by authorised recovery operators before launch.

## Operations

The Admin page displays real status, last verified backup, schedule, storage
size of verified archives, errors and the latest 500 attempts within retention. It polls every 30 seconds.
Manual creation is asynchronous, coordinated using a dedicated PostgreSQL
session advisory lock so workers don't intentionally overlap. Manual requests are rate limited to 15 minutes between attempts. The worker
uses up to three temporary files; provision sufficient ephemeral disk,
memory, CPU and time for export, encryption, and read-back. Host restarts
can interrupt work; only verified records are downloadable through the app.
Unknown/unverified uploads can remain in R2 until lifecycle expiry. A successful
checksum is not a successful database restore. The app never deletes archives;
the lifecycle configuration is required for actual retention. If the host
does not run, no backup runs; configure independent uptime and last-success
alerts, and keep Neon's own recovery history enabled. Failure email alerts
use the existing outbox to authorised admins if configured; host logs also
record generic failures. No secret, URI, SQL statement or document content
should be logged.

## Recovery (isolated destination only)

The API deliberately has no restore-to-live endpoint and no decrypt key.
In a disaster the admin app may be unavailable; download the archive directly
from the private R2 console using an authorised infrastructure account (not
a public link). Choose an archive marked verified in `control/history-v1.json`;
compare its SHA-256 with the recorded checksum. Create a **new empty Neon
recovery database or project** that is not the live database; do not run
Fanecto, background workers or payment webhooks on it. On the trusted recovery
machine, with the same or newer PostgreSQL tools and the offline private key, run
`python3 scripts/restore_database_backup.py`. It prompts for the verified checksum,
private key file and URLs, rejects the live endpoint, checks that the destination
is empty and requires a typed confirmation. Alternatively, operators can perform
the equivalent manual steps:

```sh
umask 077
age -d -i fanecto-backup-key.txt -o fanecto.dump fanecto-selected.dump.age
pg_restore --exit-on-error --single-transaction --no-owner --no-privileges \
  --dbname="$RECOVERY_DATABASE_URL" fanecto.dump
```

Check schema, row counts, migrations, constraints, account access and data
integrity. Reapply role grants separately. The dump contains a single
database, not cluster roles, runtime secrets or media bytes. Existing R2 media
objects must still exist; separately plan object recovery. Reconcile any
external payment/settlement events and writes after the snapshot; do not
replay them blindly. Only with explicit recovery approval, after verifying
the destination and pausing writes, change the backend database connection
and the backup source URL to the new production target. Remove temporary
plaintext securely from the recovery workspace. Do periodic isolated restore
drills. Keep the old database intact pending verification.

## Limitations

There is a six-hour nominal recovery point objective during normal operation,
not guaranteed. Schedules can slip due to outage, failure, resource limits or
database locks. Committed Neon data normally survives an API outage, but
other workers, operators and external payment providers can still change
state. The feature is a logical snapshot, not continuous replication or a
replacement for Neon point-in-time recovery. Runtime credentials and recovery
keys must be maintained independently.
