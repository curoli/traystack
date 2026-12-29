# PostgreSQL 17/18 → 19 upgrade runbook

This is a planning/rehearsal aid for TrayStack's implemented local Compose
deployment, not authorization to migrate actual data or deploy the proposed
cloud architecture. Do **not** merge a tag-only PostgreSQL upgrade as a migration.
Keep the application and schema revision constant to isolate the database change.

## Volumes, deployment identity and scope

Confirm actual project, overrides, named volumes, image digest, DB name/role,
data directory and PostgreSQL version by inspection. Never assume a volume's
name identifies it. Check extra roles/databases, tablespaces, extensions,
encoding/collations, free space, backup policy and actual storage backend.

| Source/default | Database volume | Blob volume | PostgreSQL data directory |
|---|---|---|---|
| PG17 (historical) | `<old-project>_postgres_data` | `<old-project>_blob_storage` | `/var/lib/postgresql/data` |
| PG18 (historical) | `<old-project>_postgres18_data` | `<old-project>_blob_storage_pg18` | `/var/lib/postgresql/18/docker` |
| PG19 (new default) | `<old-project>-pg19_postgres19_data` | `<old-project>-pg19_blob_storage_pg19` | `/var/lib/postgresql/19/docker` |

The default old project is `traystack`; its new project is `traystack-pg19`.
For custom projects use the exact prior project plus `-pg19`. This is a separate
Compose **project identity**, not just different volume names: Compose versions
may delete volumes by project label on `down -v`, including omitted volumes.
The PG19 helper refuses names without `-pg19`, unexpected volumes bearing the
new project label, or existing target volumes not owned by that new project.
Never set the old project name in a PG19 `.env` or use the old project name
with the new Compose file, especially for `down -v`. Inspect the effective
project before lifecycle commands; data-bearing projects must use `down`
without `-v`.

PG18/19 mount the parent directory `/var/lib/postgresql`; PG17 mounted the
old data directory. Both historical pairs remain entirely outside current
Compose volume management and are never mounted by PG19 or the application.
If both historical pairs exist, identify and explicitly select the latest
**verified matching pair**, not merely the newest major. Preserve all pairs.
Never attach physical PG17/18 files to PG19, and never run `compose down -v`
against a data-bearing project (it removes current managed DB/blob volumes).

For normal startup use `./scripts/compose-up-pg19.sh --build`. The helper
resolves the Compose project and exact target mounts, checks legacy DB/blob
volumes using networkless read-only utility mounts, and refuses to start if
any of the four legacy volumes contains files. A Compose dependency rejects accidental
direct `docker compose up` without the helper. Python 3 and Docker Compose
are required. Do not set its internal startup marker by hand. The helper uses
ordinary Compose project/file/`.env` discovery; select
`COMPOSE_PROJECT_NAME` and `COMPOSE_FILE` in the environment rather than
passing project/file flags to the helper. For an existing installation, the new project name **must be** the original
Compose project name with the `-pg19` suffix appended (inspect the old
container's `com.docker.compose.project` label and mount names). The helper
derives the historical project by removing the suffix. A different prefix
would resolve a different, fresh project and must not be used for migration. The helper rejects
unsupported storage, PGDATA, command and app destination overrides. A full app
startup also refuses an asymmetric target pair (only a database or only a
blob volume). For a separately prepared database-only target, restore or
explicitly create the matching new blob target as appropriate to the verified
recovery set before starting the application. If manually creating the target
blob volume, its exact name is `<new-project>_blob_storage_pg19` and it must
bear `com.docker.compose.project=<new-project>` and
`com.docker.compose.volume=blob_storage_pg19` labels; never relabel an old
volume. The database target is created by the new Compose project itself. Before Alembic or any application
writer starts, the read-only storage-preflight service verifies each existing
artifact key and its recorded file size using the target blob volume; it
refuses a wholly mismatched replacement (artifact references exist but not
one matches), even if both named volumes exist. Existing partial missing or
truncated references produce a generic warning and allow ordinary startup so
the application's per-artifact recovery workflow remains available. A freshly
initialized database without an artifacts table, or an empty existing database,
is permitted. This checks presence/size, not a cryptographic migration proof;
the paired backup hashes below remain required.
After an explicitly authorized backup/restore and verification, start with
`PG19_LEGACY_MIGRATION_CONFIRMED=1 ./scripts/compose-up-pg19.sh -d --build --wait` using
the exact project containing the restored DB/blob pair. The helper requires an
already initialized target PG19 directory and, if the legacy blob volume was
populated, a nonempty new blob volume. The flag is the operator's confirmation
of the completed verification, not proof of data correctness; do not use it to
initialize a blank replacement.

Before preparing a real target, preserve the old volumes/config and stop all
writers. Use an isolated restore project first. To prepare the intended PG19
volume explicitly, after verifying the exact project/volume names, an operator
may start **only** the target `postgres` service with the guard dependency
disabled (`docker compose up -d --wait --no-deps postgres`); this is a migration
preparation step, not regular startup. Do not start `migrate`, `api`, `worker`
or `frontend` until the new database and new blob volume have been fully
restored and verified. Preserve the selected source's previous Compose configuration and
matching paired volumes for rollback.

The isolated `compose.test.yaml` now uses PG19 and the parent tmpfs
`/var/lib/postgresql`; it remains disposable and never points at application
volumes. A separate alternate-port fixture exists for parallel synthetic tests.

## Release-specific compatibility

Review [PostgreSQL 19 release notes](https://www.postgresql.org/docs/19/release-19.html)
for the selected source configuration, and also the PG18 release notes if
starting at PG17. A major upgrade requires logical dump/restore, pg_upgrade or
logical replication; the recommended isolated procedure here uses logical
backup/restore. Use the PG19 client tooling: older dump tools can produce
incompatible dumps for nonstandard string settings. Locale-dependent full-text
search and pg_trgm behavior may change for some non-libc configurations; review
collations and any custom full-text indexes/tsvector values. TrayStack's default
schema does not install pg_trgm or define PostgreSQL full-text indexes; check
actual extensions/schema before migrating custom deployments. Verify database,
text and semantic search on the disposable clone regardless of configuration.

## Backup and restore

1. Rehearse first using synthetic documents, including a digital PDF and scanned
   document with OCR. To test real backups later, use an approved protected
   backup on a separately isolated system. Record the exact source/application
   version, image digests, CPU/OCR model and environment, observed duration,
   available space, and expected data/queue state.
2. At an approved maintenance window, block HTTP ingress/imports, stop
   `frontend` and `api`, drain pending work or gracefully stop `worker`
   (allow its configured 45s termination grace). Verify `migrate`, import
   scripts, and external writers are inactive and the worker has stopped;
   inspect application and database connection/transaction state and
   incomplete jobs. Prefer draining all queued/running jobs; if a worker was
   interrupted, record the affected jobs for recovery after cutover, as described
   in [README](../README.md#recover-a-job-after-a-worker-crash). A normal restart
   claims queued jobs only and does not resolve stranded running jobs.
   All writing processes, including direct HTTP clients,
   must be blocked before copying *either* data store. Keep PostgreSQL running
   solely for the backup operator.
3. Save the database and blobs as **one recovery set** in protected independent
   storage. Create restricted directory/files (0700/0600), and do not print
   database passwords or document content in logs. Prefer PostgreSQL 19 client
   tools connected to the selected PG17 or PG18 source with protected credentials. Use
   `pg_dump --format=custom --create` on each database, and
   `pg_dumpall --globals-only` for cluster roles/tablespaces; save reviewed
   configuration separately. Inventory all source databases/roles. Record
   schema migration state, exact row counts, deterministic table digests,
   sequence values and grants. Check every dump succeeds and
   `pg_restore --list` is readable.
4. With writers still stopped, mount the source blob volume **read-only** into
   a trusted utility container. Archive all entries under `/data/blobs` with
   paths, ownership and permissions preserved (e.g. GNU tar with the volume
   root as working directory). Generate a file-relative SHA256 manifest for all
   regular files using a filename-safe tool, retaining a path/type inventory
   for all entries, including empty directories. Compare blob keys referenced
   by the DB with the actual blob files; classify but do not delete any
   pre-existing orphan. Hash the archive, dump, globals and configuration
   backup; verify hashes after copying to independent backup storage. Stop
   the selected source once the recovery set is complete.
5. Start only the PG19 database in a separate project on the verified independent
   volume. Do not start `migrate`, `api`, or `worker` yet. If necessary use a
   distinct temporary maintenance role to initialize target; configure and
   restore reviewed roles/privileges/tablespaces before database restoration;
   explicitly resolve conflicts with default initialized databases/roles.
   Restore with `psql -X --set=ON_ERROR_STOP=1` for reviewed globals and
   `pg_restore --exit-on-error --create` through a maintenance database.
   The archive's original database name is used by `--create`; the
   connection database is not a rename target. Verify the restore's actual
   database name, not merely its exit status. For an actual cutover retain the
   original database name and matching app credentials. For this synthetic
   rehearsal, a typical archive creates `traystack` but the override connects to
   `traystack_rehearsal`. With no application services connected, explicitly
   reconcile this difference: after verifying the newly initialized
   `traystack_rehearsal` is empty, rename it to a distinct unused name, and rename
   the restored database to `traystack_rehearsal`; verify the resulting database
   identity and ownership. If a synthetic source uses different role/password
   settings, reconcile only the disposable target role to the synthetic
   credentials. Never strip owners/grants or ignore errors. Confirm PG19 version,
   `SHOW data_directory`, target mount, authentication, extension/collation
   metadata and role/DB ownership. Analyze restored DB for planner statistics.
6. Extract the blob archive into the new, empty blob volume with ownership and
   mode preserved; do not overlay files onto the source. Compare the extracted
   inventory, every file's relative hash, and DB references against the recovery
   set. Compare source/target schema, migration version, table digests, counts,
   sequence values and grants. Check that the backend can read the blob paths
   under its actual container user. Using the exact configured application
   database URL, verify `current_database()`, Alembic revision, known document
   IDs and row counts before allowing the migration service to start. An empty
   database accidentally initialized by Alembic is not a successful migration.
   Run Alembic at the same application revision only on the disposable clone;
   it should already be at the same head. Any new schema migration is separate.
7. With ingress still blocked, keep the actual target restricted to read-only
   DB/volume verification. Run **all application acceptance on a disposable
   restored DB/blob clone**: API health, same document IDs,
   text/snippets/provenance, original and derived downloads with byte hashes,
   processing status, saved search runs, reviews, and search results. Health
   checks create temporary files and semantic search can write embedding caches,
   so even apparent read-only API checks are not suitable for preserving a
   pristine target. On the clone exercise a new upload, worker/OCR, search and
   review update; confirm a container recreation retains data and verify the
   interrupted-job recovery procedure.
8. After checks and explicit cutover approval, point the authorized app
   deployment at the verified new database/blob pair. Treat the first target
   migration, API or worker invocation (including recovery) as a write boundary;
   do not assume blocking HTTP ingress prevents writes. If interrupted running
   jobs were recorded, keep all workers stopped, verify the exact target project,
   resolved database URL and blob mount, and use that target's explicit Compose
   selectors to run `run --rm --no-deps worker python -m traystack.worker
   --recover-running`; verify interrupted jobs become failed, then start the
   worker and retry each intended job as a new run. Only do this on the accepted
   target after approval; use the corresponding source recovery procedure if
   rolling back a pre-cutover interruption. Reopen ingress after health checks.
   Monitor worker progress, API errors, storage, processing/search and backup
   completion. Demonstrate a new PG19 backup/restore and agree retention before
   asking to remove any historical data.

## Rollback

Before any PG19 write, stop new services and restore the **matching** unchanged
selected PG17 or PG18 database *and* its matching blob volume/configuration, then verify both and
reopen ingress. Do not pair a stale database with newer blobs (or vice versa).
Once *any* API/worker/database write has occurred, the selected source database and blobs are stale.
Quiesce writes again; take an independently verified PG19 DB/blob backup;
retain both recovery sets. Decide between fixing forward and a separately
tested reconciliation/replay into a copy of the source; PostgreSQL 19 logical
dumps are not guaranteed to restore on an earlier major. Never discard newer uploads, results
or review decisions without explicit data-loss approval.

## Explicit synthetic rehearsal configurations

The additive, opt-in `compose.pg19-rehearsal.yaml` override requires Compose
2.24.4+; it uses separate named database and blob volumes, fixed synthetic
credentials, a distinct backend image tag, and loopback web/API ports 18081/18080. Use a clean test checkout,
no real `.env` file, and the explicit project name. Inspect
the resolved service mounts and endpoints before starting:

```sh
export COMPOSE_PROJECT_NAME=traystack-rehearsal-pg19
export COMPOSE_FILE=compose.yaml:compose.pg19-rehearsal.yaml
docker compose config
./scripts/compose-up-pg19.sh -d --wait postgres
```

This first command must show PG19's parent mount only, two new rehearsal
volumes, and no live endpoints. The second starts only PostgreSQL, permitting
restore before app startup. After a successful synthetic restore, start the
remaining services with the same explicit project/files and synthetic data.
Never use a production project identifier or production data.

The standalone `compose.test.pg19.yaml` uses an isolated disposable tmpfs on
the PG19 parent and a loopback port 55439 (not the usual test 55432). To run
backend integration tests, run from the repo root after installing the
test dependencies as documented in [README](../README.md):

```sh
docker compose -p traystack-tests-pg19 -f compose.test.pg19.yaml up -d --wait
TEST_DATABASE_URL=postgresql+psycopg://traystack:traystack_test@127.0.0.1:55439/traystack_test .venv/bin/pytest backend/tests -q
```

Do not mix it with the original
test file. Stop these explicit projects when done. Both normal local and
test Compose files now use PG19; the alternate fixture preserves the separate
loopback test port. Unset the rehearsal project/file environment before returning
to your usual checkout.

## Repository gates

Run `./scripts/test-pg19-startup.sh` and `./scripts/test-pg19-restore.sh`
with Docker Compose available. Both use random disposable projects and
synthetic fixtures; CI runs these tests too. The test fixtures are labeled with their actual distinct historical Compose
project identity. The restore test exports a real
PG18 database with PG19 `pg_dump`, restores to PG19, compares rows/sequence
and every synthetic blob hash, checks the PG18 source pair survives and confirms its
usability after target removal. It is not a test of real user data.

The default application and disposable integration-test Compose services
use PG19. The guarded startup helper is separately validated with synthetic
old/new database and blob volumes. Application regression tests and the
synthetic migration rehearsal cover backup of both stores, receiver restore,
API/worker reads, container recreation, new writes and old pair preservation.
No real-data migration or removal of legacy volumes is authorized by accepting
these repository changes.

References: [official PostgreSQL image](https://hub.docker.com/_/postgres),
[pg_dump](https://www.postgresql.org/docs/19/app-pgdump.html),
[pg_restore](https://www.postgresql.org/docs/19/app-pgrestore.html),
[pg_dumpall](https://www.postgresql.org/docs/19/app-pg-dumpall.html).
