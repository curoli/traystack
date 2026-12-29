#!/bin/sh
# Default PostgreSQL 19 startup gate. Never manages or writes legacy volumes.
set -eu
root=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
cd "$root"
die() { printf '%s\n' "$*" >&2; exit 1; }
# Restrict forwarded arguments to ordinary up flags and known services.
# Project/file selectors belong in COMPOSE_PROJECT_NAME/COMPOSE_FILE, so
# exactly the same resolved configuration is validated and then started.
mode=full
selected=0
for arg in "$@"; do
  case "$arg" in
    -d|--detach|--wait|--build|--no-build|--force-recreate) ;;
    postgres|storage-preflight|migrate|api|worker|frontend)
      if [ "$selected" = 0 ] && [ "$arg" = postgres ]; then mode=db-only
      else mode=full
      fi
      selected=$((selected + 1))
      ;;
    *) die 'Unsupported startup argument; set Compose project/files via environment and use ordinary up flags.' ;;
  esac
done
# Use normal Compose file and .env discovery exactly as subsequent lifecycle
# commands do. Explicit COMPOSE_FILE overrides still undergo layout checks.
# Resolve the exact project and mounts that Compose itself will use, without
# printing the environment (which may contain credentials).
config=$(PG19_PREFLIGHT_OK=0 docker compose --project-directory "$root" config --format json) ||
  die 'Could not resolve Compose configuration.'
project=$(printf '%s' "$config" | python3 -c '
import json, sys, re
c = json.load(sys.stdin)
p = c["name"]
if not re.fullmatch(r"[a-z0-9][a-z0-9_-]*-pg19", p):
    raise SystemExit("PostgreSQL 19 requires a distinct Compose project name ending in -pg19")
legacy_project = p[:-5]
v = c["volumes"]
s = c["services"]
def check_no_shadow(service):
    if any(s[service].get(key) for key in ("tmpfs", "volumes_from", "configs", "secrets", "devices")):
        raise SystemExit("Unsupported additional storage override: " + service)
def check_mount(service, key, dest, readonly=False):
    check_no_shadow(service)
    mounts = s[service].get("volumes", [])
    matches = [m for m in mounts if m.get("target") == dest]
    if len(matches) != 1 or matches[0].get("type") != "volume" or matches[0].get("source") != key:
        raise SystemExit("Unexpected Compose mount: " + service)
    vol = v[key]
    if (vol.get("name") != p + "_" + key or vol.get("external") or
            vol.get("driver") not in (None, "local") or vol.get("driver_opts")):
        raise SystemExit("Unexpected external, aliased or renamed volume: " + key)
    if bool(matches[0].get("read_only")) != readonly or matches[0].get("volume", {}).get("subpath"):
        raise SystemExit("Unexpected read-only or subpath mount: " + service)
pg = s["postgres"]
if pg.get("image") != "postgres:19":
    raise SystemExit("Unexpected PostgreSQL image")
if pg.get("environment", {}).get("PGDATA") not in (None, "/var/lib/postgresql/19/docker"):
    raise SystemExit("Unexpected PGDATA override")
if any(pg.get("environment", {}).get(key) for key in ("POSTGRES_INITDB_ARGS", "POSTGRES_INITDB_WALDIR")):
    raise SystemExit("Unexpected PostgreSQL initialization/storage override")
if pg.get("entrypoint") is not None or pg.get("command") is not None:
    raise SystemExit("Unexpected PostgreSQL startup command override")
check_mount("postgres", "postgres19_data", "/var/lib/postgresql")
if len(s["postgres"].get("volumes", [])) != 1:
    raise SystemExit("Unexpected additional PostgreSQL mount")
legacy_keys = {"postgres_data", "blob_storage", "postgres18_data", "blob_storage_pg18"}
legacy_names = {project + "_" + key for project in (legacy_project, p) for key in legacy_keys}
if legacy_keys.intersection(v) or any(x.get("name") in legacy_names for x in v.values()):
    raise SystemExit("Legacy volumes must not be managed by the PG19 project")
if set(v) != {"postgres19_data", "blob_storage_pg19"}:
    raise SystemExit("Unexpected additional volume in the PG19 project")
if pg.get("healthcheck", {}).get("disable") or not pg.get("healthcheck", {}).get("test"):
    raise SystemExit("PostgreSQL readiness must be checked")
def require_dependency(service, name, condition):
    dependency = s[service].get("depends_on", {}).get(name, {})
    if dependency.get("condition") != condition or not dependency.get("required", True):
        raise SystemExit("Missing required startup dependency: " + service + " -> " + name)
require_dependency("postgres", "pg19-preflight", "service_completed_successfully")
pre = s["pg19-preflight"]
if (pre.get("image") != "postgres:19" or not pre.get("read_only") or
        pre.get("network_mode") != "none" or pre.get("volumes") or
        pre.get("entrypoint") != ["/bin/sh", "-ec"]):
    raise SystemExit("Unexpected PG19 startup gate override")
check_no_shadow("pg19-preflight")
check_mount("api", "blob_storage_pg19", "/data/blobs")
check_mount("worker", "blob_storage_pg19", "/data/blobs")
check_mount("storage-preflight", "blob_storage_pg19", "/data/blobs", readonly=True)
db = pg.get("environment", {})
user, password, database = (db.get(k) for k in ("POSTGRES_USER", "POSTGRES_PASSWORD", "POSTGRES_DB"))
expected = "postgresql+psycopg://" + user + ":" + password + "@postgres:5432/" + database
for role in ("api", "worker", "migrate", "storage-preflight"):
    svc = s[role]
    check_no_shadow(role)
    env = svc.get("environment", {})
    # libpq can apply environment connection options even when the URL is
    # identical (e.g. PGOPTIONS search_path or PGHOSTADDR). Reject such
    # service-specific overrides rather than checking a different DB/schema.
    if any(key in env for key in ("PGOPTIONS", "PGHOSTADDR", "PGSERVICE", "PGSERVICEFILE",
                                  "PGHOST", "PGPORT", "PGDATABASE", "PGUSER", "PGPASSWORD")):
        raise SystemExit("Unsupported libpq connection environment override: " + role)
    if env.get("DATABASE_URL") != expected or env.get("STORAGE_PATH") != "/data/blobs":
        raise SystemExit("Unexpected application database or storage destination: " + role)
    if len(svc.get("volumes", [])) != (0 if role == "migrate" else 1):
        raise SystemExit("Unexpected additional application mount: " + role)
require_dependency("storage-preflight", "postgres", "service_healthy")
if not s["storage-preflight"].get("read_only"):
    raise SystemExit("Storage preflight must be read-only")
if s["storage-preflight"].get("command") != ["python", "-m", "traystack.check_blob_store"] or s["storage-preflight"].get("entrypoint") is not None:
    raise SystemExit("Unexpected storage-preflight command")
require_dependency("migrate", "storage-preflight", "service_completed_successfully")
for role in ("api", "worker"):
    require_dependency(role, "migrate", "service_completed_successfully")
print(p)
') || die 'Unsupported Compose layout; review custom deployment before startup.'
unset config
legacy_project=${project%-pg19}
# A distinct Compose project label, not just distinct names, is necessary:
# newer Compose versions may remove omitted volumes by project label on down -v.
# Refuse any unexpected volume already carrying the new project label.
project_volumes=$(docker volume ls --filter "label=com.docker.compose.project=$project" --format "{{.Name}}") ||
  die "Cannot inspect target project volume ownership safely."
for volume in $project_volumes; do
  case "$volume" in
    "${project}_postgres19_data"|"${project}_blob_storage_pg19") ;;
    *) die "Unexpected volume already owned by the PG19 project; select an unused distinct project name." ;;
  esac
done
# A failed Docker query is not the same as an absent volume.
volumes=$(docker volume ls --format '{{.Name}}') || die 'Cannot inspect Docker volumes safely.'
exists() { printf '%s\n' "$volumes" | grep -Fxq -- "$1"; }
# Even an unlabeled old-name volume in the new namespace is ambiguous.
for legacy_key in postgres_data blob_storage postgres18_data blob_storage_pg18; do
  if exists "${project}_${legacy_key}"; then
    die "Legacy volume exists in the PG19 project namespace; select an unused distinct project name."
  fi
done
local_volume() {
  info=$(docker volume inspect --format '{{.Driver}} {{json .Options}}' "$1") || return 1
  case "$info" in
    'local null'|'local {}') ;;
    *) return 1 ;;
  esac
}
target_owned() {
  owner=$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}} {{index .Labels "com.docker.compose.volume"}}' "$1") || return 1
  [ "$owner" = "$project $2" ]
}
probe() {
  volume=$1; mode=$2
  if ! exists "$volume"; then printf '%s\n' absent; return; fi
  local_volume "$volume" || return 1
  # The legacy is mounted read-only into a networkless utility, never into
  # PostgreSQL itself or the application. No source file contents are logged.
  docker run --rm --network none --read-only --security-opt no-new-privileges \
    --cap-drop ALL --cap-add DAC_OVERRIDE \
    --mount "type=volume,source=$volume,target=/probe,readonly,volume-nocopy" \
    --entrypoint /bin/sh postgres:19 -ec '
      if [ "$1" = version19 ]; then
        entry=$(find /probe -mindepth 1 -maxdepth 1 -print -quit)
        if [ -r /probe/19/docker/PG_VERSION ] &&
           [ "$(cat /probe/19/docker/PG_VERSION)" = 19 ]; then
          printf "%s\n" ready
        elif [ -z "$entry" ]; then
          printf "%s\n" empty
        else
          printf "%s\n" not-ready
        fi
      elif [ "$1" = nonempty ]; then
        entry=$(find /probe -mindepth 1 -maxdepth 1 -print -quit)
        if [ -n "$entry" ]; then printf "%s\n" populated; else printf "%s\n" empty; fi
      else
        exit 2
      fi
    ' sh "$mode"
}
target_db_volume="${project}_postgres19_data"
db_state=absent
if exists "$target_db_volume"; then
  target_owned "$target_db_volume" postgres19_data || die "Existing target DB volume does not belong to the PG19 project."
  db_state=$(probe "$target_db_volume" version19) || die 'Could not inspect target database volume.'
  case "$db_state" in
    ready|empty) ;;
    *) die 'Existing target database volume does not contain a PostgreSQL 19 cluster.' ;;
  esac
fi
target_blob_volume="${project}_blob_storage_pg19"
if exists "$target_blob_volume"; then
  target_owned "$target_blob_volume" blob_storage_pg19 || die "Existing target blob volume does not belong to the PG19 project."
  local_volume "$target_blob_volume" || die 'Unsupported existing target blob volume storage.'
fi
# Do not create an empty store beside an existing counterpart on full app
# startup. DB-only preparation is intentionally controlled and never starts
# migrations, API or worker; paired storage is required before full startup.
if [ "$mode" = full ]; then
  if exists "$target_db_volume"; then
    exists "$target_blob_volume" || die 'Existing target database has no matching target blob volume.'
  elif exists "$target_blob_volume"; then
    die 'Existing target blob volume has no matching target database volume.'
  fi
fi
# Never initialize a database beside already-populated target blobs, even when
# starting only postgres. This would create an apparently valid but mismatched
# pair on the next full startup.
if exists "$target_blob_volume"; then
  blob_state=$(probe "$target_blob_volume" nonempty) || die 'Could not inspect target blob volume.'
  if [ "$blob_state" = populated ]; then
    [ "$db_state" = ready ] || die 'Populated target blob volume requires an initialized PG19 database.'
  fi
fi
# Independently inspect both historical stores. A populated database or blob
# volume from either major must not silently disappear on a new installation.
legacy_populated=0
legacy_blob_populated=0
for legacy_key in postgres_data postgres18_data; do
  state=$(probe "${legacy_project}_${legacy_key}" nonempty) || die 'Could not safely inspect legacy database volume.'
  [ "$state" != populated ] || legacy_populated=1
done
for legacy_key in blob_storage blob_storage_pg18; do
  state=$(probe "${legacy_project}_${legacy_key}" nonempty) || die 'Could not safely inspect legacy blob volume.'
  if [ "$state" = populated ]; then
    legacy_populated=1
    legacy_blob_populated=1
  fi
done
if [ "$legacy_populated" = 1 ]; then
  [ "${PG19_LEGACY_MIGRATION_CONFIRMED:-0}" = 1 ] ||
    die 'Legacy data detected (PG17 or PG18). PostgreSQL 19 start refused. See docs/postgres19-upgrade.md; preserve the old volumes and restore/verify the new target first.'
  [ "$db_state" = ready ] || die 'Migration confirmation requires an already initialized PG19 target. See the migration runbook.'
  if [ "$legacy_blob_populated" = 1 ]; then
    target_blob=$(probe "$target_blob_volume" nonempty) || die 'Could not verify target blob volume.'
    [ "$target_blob" = populated ] || die 'Migration confirmation requires a restored blob volume when the legacy blob volume is populated.'
  fi
fi
# Internal startup marker, intentionally not a persistent setting or security
# boundary. The explicit migration confirmation must be supplied by the operator.
exec env PG19_PREFLIGHT_OK=1 docker compose --project-directory "$root" up "$@"
