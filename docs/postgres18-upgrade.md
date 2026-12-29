# PostgreSQL 17 → 18 upgrade runbook (historical)

> **Archived instructions, not current startup.** For a new installation or
> migration to PostgreSQL 19, follow [the current runbook](postgres19-upgrade.md).
> The commands below refer to the PG18 revision, not this checkout. For rollback
> only, retrieve the previously verified PG18 application/configuration from
> its recorded revision; never apply these steps to a PG19 recovery set.

This is a planning/rehearsal aid for TrayStack's implemented local Compose
deployment, not authorization to migrate actual data or deploy the proposed
cloud architecture. Do **not** merge tag-only Dependabot PR #30 as a migration.
Keep the application and schema revision constant to isolate the database change.

## Volumes, deployment identity and scope

The previous `compose.yaml` used project `traystack` and kept PostgreSQL under
`postgres_data:/var/lib/postgresql/data`, and document data under
`blob_storage:/data/blobs`. Confirm actual project, overrides, named volumes
(including external volumes), image digest, DB name/role, data directory and
PostgreSQL version by inspection. Never assume a volume's name identifies it.
Check for extensions, extra roles/databases, tablespaces, encoding/collations,
free space, backup policy, and actual storage backend.

PG18's official Docker image uses `/var/lib/postgresql/18/docker`. The default
Compose file now uses `postgres18_data:/var/lib/postgresql` and the separate
`blob_storage_pg18:/data/blobs`. The legacy `<project>_postgres_data` and
`<project>_blob_storage` are never managed by the current Compose file and never
mounted by PG18 or the app. Preserve the old pair. Never attach physical PG17
files to PG18, and never run `compose down -v` against a data-bearing project
(it removes the current managed database/blob volumes).

For normal startup use `./scripts/compose-up-pg18.sh --build`. The helper
resolves the Compose project and exact target mounts, checks legacy DB/blob
volumes using networkless read-only utility mounts, and refuses to start if
either legacy volume contains files. A Compose dependency rejects accidental
direct `docker compose up` without the helper. Python 3 and Docker Compose
are required. Do not set its internal startup marker by hand. The helper uses
ordinary Compose project/file/`.env` discovery; select
`COMPOSE_PROJECT_NAME` and `COMPOSE_FILE` in the environment rather than
passing project/file flags to the helper. For an existing installation, the
project name **must match** its original Compose project (inspect the old
container's `com.docker.compose.project` label and mount names). A renamed
checkout may otherwise resolve a different, fresh project. The helper rejects
unsupported storage, PGDATA, command and app destination overrides. A full app
startup also refuses an asymmetric target pair (only a database or only a
blob volume). For a separately prepared database-only target, restore or
explicitly create the matching new blob target as appropriate to the verified
recovery set before starting the application. Before Alembic or any application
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
`PG18_LEGACY_MIGRATION_CONFIRMED=1 ./scripts/compose-up-pg18.sh -d --build --wait` using
the exact project containing the restored DB/blob pair. The helper requires an
already initialized target PG18 directory and, if the legacy blob volume was
populated, a nonempty new blob volume. The flag is the operator's confirmation
of the completed verification, not proof of data correctness; do not use it to
initialize a blank replacement.

Before preparing a real target, preserve the old volumes/config and stop all
writers. Use an isolated restore project first. To prepare the intended PG18
volume explicitly, after verifying the exact project/volume names, an operator
may start **only** the target `postgres` service with the guard dependency
disabled (`docker compose up -d --wait --no-deps postgres`); this is a migration
preparation step, not regular startup. Do not start `migrate`, `api`, `worker`
or `frontend` until the new database and new blob volume have been fully
restored and verified. Preserve the previous PG17 Compose configuration and
original paired volumes for rollback.

The isolated `compose.test.yaml` now uses PG18 and the parent tmpfs
`/var/lib/postgresql`; it remains disposable and never points at application
volumes. A separate alternate-port fixture exists for parallel synthetic tests.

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
   database passwords or document content in logs. Prefer PostgreSQL 18 client
   tools connected to PG17 with protected credentials. Use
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
   PG17 once the recovery set is complete.
5. Start only the PG18 database in a separate project on the verified independent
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
   credentials. Never strip owners/grants or ignore errors. Confirm PG18 version,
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
   completion. Demonstrate a new PG18 backup/restore and agree retention before
   asking to remove any PG17 data.

## Rollback

Before any PG18 write, stop new services and restore the **matching** unchanged
PG17 database *and* original blob volume/configuration, then verify both and
reopen ingress. Do not pair a stale database with newer blobs (or vice versa).
Once *any* API/worker/database write has occurred, PG17 and old blobs are stale.
Quiesce writes again; take an independently verified PG18 DB/blob backup;
retain both recovery sets. Decide between fixing forward and a separately
tested reconciliation/replay into a copy of PG17; PostgreSQL 18 logical
dumps are not guaranteed to restore on 17. Never discard newer uploads, results
or review decisions without explicit data-loss approval.

## Explicit synthetic rehearsal configurations

The additive, opt-in `compose.pg18-rehearsal.yaml` override requires Compose
2.24.4+; it uses separate named database and blob volumes, fixed synthetic
credentials, a distinct backend image tag, and loopback web/API ports 18081/18080. Use a clean test checkout,
no real `.env` file, and the explicit project name. Inspect
the resolved service mounts and endpoints before starting:

```sh
export COMPOSE_PROJECT_NAME=traystack-pg18-rehearsal
export COMPOSE_FILE=compose.yaml:compose.pg18-rehearsal.yaml
docker compose config
./scripts/compose-up-pg18.sh -d --wait postgres
```

This first command must show PG18's parent mount only, two new rehearsal
volumes, and no live endpoints. The second starts only PostgreSQL, permitting
restore before app startup. After a successful synthetic restore, start the
remaining services with the same explicit project/files and synthetic data.
Never use a production project identifier or production data.

The standalone `compose.test.pg18.yaml` uses an isolated disposable tmpfs on
the PG18 parent and a loopback port 55439 (not the usual test 55432). To run
backend integration tests, run from the repo root after installing the
test dependencies as documented in [README](../README.md):

```sh
docker compose -p traystack-tests-pg18 -f compose.test.pg18.yaml up -d --wait
TEST_DATABASE_URL=postgresql+psycopg://traystack:traystack_test@127.0.0.1:55439/traystack_test .venv/bin/pytest backend/tests -q
```

Do not mix it with the original
test file. Stop these explicit projects when done. Both normal local and
test Compose files now use PG18; the alternate fixture preserves the separate
loopback test port. Unset the rehearsal project/file environment before returning
to your usual checkout.

## Repository gates

The default application and disposable integration-test Compose services
use PG18. The guarded startup helper is separately validated with synthetic
old/new database and blob volumes. Application regression tests and the
synthetic migration rehearsal cover backup of both stores, receiver restore,
API/worker reads, container recreation, new writes and old pair preservation.
No real-data migration or removal of legacy volumes is authorized by accepting
these repository changes.

References: [official PostgreSQL image](https://hub.docker.com/_/postgres),
[pg_dump](https://www.postgresql.org/docs/18/app-pgdump.html),
[pg_restore](https://www.postgresql.org/docs/18/app-pgrestore.html),
[pg_dumpall](https://www.postgresql.org/docs/18/app-pg-dumpall.html).
