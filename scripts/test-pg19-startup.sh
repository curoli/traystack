#!/usr/bin/env bash
# Disposable PostgreSQL startup-guard integration test; never uses existing data.
set -euo pipefail
repo=traystack
cd "$(dirname "$0")/.."
root=$(mktemp -d)
suffix=$(python3 -c 'import uuid; print(uuid.uuid4().hex)')
(
 export COMPOSE_DISABLE_ENV_FILE=1
 project="pg19-guard-$repo-$suffix"
 export COMPOSE_PROJECT_NAME="$project"
 export API_PORT=55496 WEB_PORT=55497 POSTGRES_USER=traystack POSTGRES_PASSWORD=traystack_local POSTGRES_DB=traystack
 unset PG19_PREFLIGHT_OK PG19_LEGACY_MIGRATION_CONFIRMED COMPOSE_FILE COMPOSE_ENV_FILES COMPOSE_PROFILES
 if [ "$repo" = rimbun ]; then file=docker-compose.yml; legacy="$project"_postgres-data; target="$project"_postgres19-data; legacyblob=; targetblob=; else file=compose.yaml; legacy="$project"_postgres_data; target="$project"_postgres19_data; legacyblob="$project"_blob_storage; targetblob="$project"_blob_storage_pg19; fi
 # Preserve normal base configuration; Rimbun uses a test-only loopback
 # port override so no shared application endpoint is touched.
 if [ "$repo" = rimbun ]; then
  cat > "$root/port.yaml" <<'YAML'
services:
  postgres:
    ports: !override
      - "127.0.0.1:55436:5432"
YAML
  export COMPOSE_FILE="$PWD/$file:$root/port.yaml"
 else
  export COMPOSE_FILE="$PWD/$file"
 fi
 C=(docker compose --env-file /dev/null -p "$project")
 existing_containers=$(docker ps -aq --filter label=com.docker.compose.project="$project")
 existing_volumes=$(docker volume ls -q --filter name="^$project")
 existing_networks=$(docker network ls -q --filter label=com.docker.compose.project="$project")
 test -z "$existing_containers$existing_volumes$existing_networks"
 owned_fixture() {
  [ "$(docker volume inspect --format '{{index .Labels "com.fiverays.pg19-fixture"}}' "$1")" = "$project" ]
 }
 down_current(){
  # Only remove volumes explicitly created by this test, and current Compose
  # project volumes bearing its project label. A failed inventory is fatal.
  local names
  names=$(docker volume ls -q --filter name="^$project") || return 1
  for v in "$target" "$targetblob"; do
   [ -n "$v" ] || continue
   if printf '%s\n' "$names" | grep -Fxq "$v"; then
    [ "$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}' "$v")" = "$project" ] || return 1
   fi
  done
  "${C[@]}" down -v >/dev/null 2>&1 || return 1
 }
 cleanup(){
  down_current || return 1
  local names
  names=$(docker volume ls -q --filter name="^$project") || return 1
  for v in "$legacy" "$legacyblob" "${project}_postgres18_data" "${project}_blob_storage_pg18"; do
   [ -n "$v" ] || continue
   if printf '%s\n' "$names" | grep -Fxq "$v"; then
    owned_fixture "$v" || return 1
    docker volume rm "$v" >/dev/null || return 1
   fi
  done
 }
 trap cleanup EXIT
 # Unknown/project-changing CLI args and unsafe PGDATA overrides must fail
 # before any PostgreSQL target is created.
 if ./scripts/compose-up-pg19.sh -p "$project" -d postgres >"$root/unsafe-args.log" 2>&1; then exit 1; fi
 grep -q 'Unsupported startup argument' "$root/unsafe-args.log"
 cat > "$root/unsafe.yaml" <<'YAML'
services:
  postgres:
    environment:
      PGDATA: /var/lib/postgresql/alternate
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-config.log" 2>&1; then exit 1; fi
 grep -q 'Unexpected PGDATA override' "$root/unsafe-config.log"
 cat > "$root/unsafe.yaml" <<'YAML'
services:
  postgres:
    depends_on:
      pg19-preflight:
        condition: service_completed_successfully
        required: false
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-optional.log" 2>&1; then exit 1; fi
 grep -q 'Missing required startup dependency' "$root/unsafe-optional.log"

 cat > "$root/unsafe.yaml" <<'YAML'
services:
  migrate:
    depends_on:
      storage-preflight:
        condition: service_completed_successfully
        required: false
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-alignment-optional.log" 2>&1; then exit 1; fi
 grep -q 'Missing required startup dependency' "$root/unsafe-alignment-optional.log"

 cat > "$root/unsafe.yaml" <<'YAML'
services:
  postgres:
    command: ["postgres", "-D", "/var/lib/postgresql/alternate"]
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-command.log" 2>&1; then exit 1; fi
 grep -q 'Unexpected PostgreSQL startup command override' "$root/unsafe-command.log"
 cat > "$root/unsafe.yaml" <<'YAML'
services:
  postgres:
    tmpfs:
      - /var/lib/postgresql/19/docker
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-shadow.log" 2>&1; then exit 1; fi
 grep -q 'Unsupported additional storage override' "$root/unsafe-shadow.log"

 cat > "$root/unsafe.yaml" <<'YAML'
services:
  worker:
    tmpfs:
      - /data/blobs/derived
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-blob-shadow.log" 2>&1; then exit 1; fi
 grep -q 'Unsupported additional storage override' "$root/unsafe-blob-shadow.log"

 cat > "$root/unsafe.yaml" <<'YAML'
volumes:
  postgres19_data:
    driver_opts:
      type: none
      o: bind
      device: /synthetic-forbidden
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-volume.log" 2>&1; then exit 1; fi
 grep -q 'Unexpected external, aliased or renamed volume' "$root/unsafe-volume.log"
 cat > "$root/unsafe.yaml" <<YAML
services:
  frontend:
    volumes:
      - old_alias:/fixture
volumes:
  old_alias:
    external: true
    name: ${project}_postgres18_data
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-legacy-alias.log" 2>&1; then exit 1; fi
 grep -q 'Legacy volumes must not be managed' "$root/unsafe-legacy-alias.log"
 cat > "$root/unsafe.yaml" <<'YAML'
services:
  storage-preflight:
    read_only: false
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-readonly.log" 2>&1; then exit 1; fi
 grep -q 'Storage preflight must be read-only' "$root/unsafe-readonly.log"
 cat > "$root/unsafe.yaml" <<'YAML'
services:
  postgres:
    healthcheck:
      disable: true
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-health.log" 2>&1; then exit 1; fi
 grep -q 'PostgreSQL readiness must be checked' "$root/unsafe-health.log"
 cat > "$root/unsafe.yaml" <<'YAML'
services:
  api:
    environment:
      DATABASE_URL: postgresql+psycopg://synthetic:synthetic@wrong:5432/synthetic
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-app.log" 2>&1; then exit 1; fi
 grep -q 'Unexpected application database or storage destination' "$root/unsafe-app.log"
 cat > "$root/unsafe.yaml" <<'YAML'
services:
  api:
    environment:
      PGOPTIONS: "-csearch_path=synthetic_custom"
YAML
 if COMPOSE_FILE="$COMPOSE_FILE:$root/unsafe.yaml" ./scripts/compose-up-pg19.sh -d postgres >"$root/unsafe-libpq.log" 2>&1; then exit 1; fi
 grep -q 'Unsupported libpq connection environment override' "$root/unsafe-libpq.log"


  # Clean default must refuse unguarded direct invocation.
 if "${C[@]}" up -d --wait postgres >"$root/$project.direct.log" 2>&1; then echo 'FAIL direct startup bypassed preflight'; exit 1; fi
 if [ "$("${C[@]}" ps -q --status running postgres)" ]; then echo 'FAIL postgres started despite denied preflight'; exit 1; fi
 # Guarded fresh startup, real TCP readiness and persistence.
 ./scripts/compose-up-pg19.sh -d --wait postgres
 if [ "$repo" = rimbun ]; then user=postgres; pw=postgres; db=rimbun; else user=traystack; pw=traystack_local; db=traystack; fi
 sql(){ "${C[@]}" exec -T -e PGPASSWORD="$pw" postgres psql -h 127.0.0.1 -U "$user" -d "$db" -v ON_ERROR_STOP=1 "$@"; }
 test "$(sql -Atc 'SHOW data_directory')" = /var/lib/postgresql/19/docker
 sql -c 'CREATE TABLE synthetic(v int); INSERT INTO synthetic VALUES (19);'
 ./scripts/compose-up-pg19.sh -d --wait --force-recreate postgres
 test "$(sql -Atc 'TABLE synthetic')" = 19
 down_current
 # A wrongly named target holding a different major is not a blank target.
 docker volume create --label com.docker.compose.project="$project" --label com.docker.compose.volume=postgres19_data "$target" >/dev/null
 docker run --rm --network none --mount "type=volume,source=$target,target=/fixture" --entrypoint sh postgres:19 -ec 'mkdir -p /fixture/18/docker; printf 18 >/fixture/18/docker/PG_VERSION'
 if ./scripts/compose-up-pg19.sh -d --wait postgres >"$root/wrong-target.log" 2>&1; then exit 1; fi
 grep -q 'does not contain a PostgreSQL 19 cluster' "$root/wrong-target.log"
 down_current
 # Blob-only legacy must also refuse. Test full app startup without
 # launching or building the app: wrapper must return before Compose up.
 docker volume create --label com.fiverays.pg19-fixture="$project" "$legacyblob" >/dev/null
 docker run --rm --network none --mount "type=volume,source=$legacyblob,target=/fixture" --entrypoint sh postgres:19 -ec 'printf blob-synthetic >/fixture/original'
 if ./scripts/compose-up-pg19.sh -d --wait >"$root/blob-only.log" 2>&1; then exit 1; fi
 grep -q 'Legacy data detected' "$root/blob-only.log"
 owned_fixture "$legacyblob"
 docker volume rm "$legacyblob" >/dev/null
 # A blob-only target must not be paired with a new empty database.
 docker volume create --label com.docker.compose.project="$project" --label com.docker.compose.volume=blob_storage_pg19 "$targetblob" >/dev/null
 docker run --rm --network none --mount "type=volume,source=$targetblob,target=/fixture" --entrypoint sh postgres:19 -ec 'printf existing-synthetic-blob >/fixture/original'
 if ./scripts/compose-up-pg19.sh -d --wait >"$root/target-blob-only.log" 2>&1; then exit 1; fi
 grep -q 'has no matching target database' "$root/target-blob-only.log"
 if ./scripts/compose-up-pg19.sh -d --wait postgres >"$root/target-blob-db-only.log" 2>&1; then exit 1; fi
 grep -q 'Populated target blob volume requires an initialized PG19 database' "$root/target-blob-db-only.log"
 [ "$(docker volume inspect --format '{{index .Labels "com.docker.compose.project"}}' "$targetblob")" = "$project" ]
 docker volume rm "$targetblob" >/dev/null
 # A DB-only target is allowed to be prepared without app services;
 # full app startup must not create an empty blob store next to it.
 ./scripts/compose-up-pg19.sh -d --wait postgres
 if ./scripts/compose-up-pg19.sh -d --wait >"$root/target-db-only.log" 2>&1; then exit 1; fi
 grep -q 'has no matching target blob volume' "$root/target-db-only.log"
 down_current
 # Independently test PG18 database-only and blob-only legacy detection.
 for oldkey in postgres18_data blob_storage_pg18; do
  old="$project"_$oldkey
  docker volume create --label com.fiverays.pg19-fixture="$project" "$old" >/dev/null
  docker run --rm --network none --mount "type=volume,source=$old,target=/fixture" --entrypoint sh postgres:19 -ec 'printf synthetic >/fixture/marker'
  if ./scripts/compose-up-pg19.sh -d --wait postgres >"$root/$oldkey.log" 2>&1; then exit 1; fi
  grep -q 'Legacy data detected' "$root/$oldkey.log"
  owned_fixture "$old"
  docker volume rm "$old" >/dev/null
 done
 # Legacy exists, must refuse before creating target.
 docker volume create --label com.fiverays.pg19-fixture="$project" "$legacy" >/dev/null
 docker run --rm --network none --mount "type=volume,source=$legacy,target=/fixture" --entrypoint sh postgres:19 -ec 'printf 17 >/fixture/PG_VERSION; printf synthetic >/fixture/marker'
 if [ -n "$legacyblob" ]; then docker volume create --label com.fiverays.pg19-fixture="$project" "$legacyblob" >/dev/null; docker run --rm --network none --mount "type=volume,source=$legacyblob,target=/fixture" --entrypoint sh postgres:19 -ec 'printf blob-synthetic >/fixture/original'; fi
 if ./scripts/compose-up-pg19.sh -d --wait postgres >"$root/$project.legacy.log" 2>&1; then echo 'FAIL legacy startup was not refused'; exit 1; fi
 grep -q 'Legacy data detected' "$root/$project.legacy.log"
 # Normal Compose discovery must honor project name from a .env file, not
 # accidentally validate the checkout directory's fresh default project.
 mkdir -p "$root/discovery/scripts" "$root/discovery/bin"
 # Independent random fallback, so ignored discovery can never resolve a
 # user's original project. Stub Docker startup so a negative test truly
 # cannot launch anything, even if the guard regresses.
 if [ "$repo" = traystack ]; then
  sed "s/^name: traystack$/name: $project-fallback/" "$file" > "$root/discovery/$file"
 else
  { printf 'name: %s\n' "$project-fallback"; cat "$file"; } > "$root/discovery/$file"
 fi
 cp scripts/compose-up-pg19.sh "$root/discovery/scripts/"
 printf 'COMPOSE_PROJECT_NAME=%s\n' "$project" > "$root/discovery/.env"
 cat > "$root/discovery/bin/docker" <<'SH'
#!/bin/sh
set -eu
for arg in "$@"; do
 case "$arg" in up) echo 'Discovery safety stub: startup forbidden' >&2; exit 92;; esac
 case "$arg" in type=volume,source=*)
  case "$arg" in "type=volume,source=${TEST_DISCOVERY_PROJECT}_"*) ;; *) exit 93;; esac
 esac
done
exec "$TEST_REAL_DOCKER" "$@"
SH
 chmod +x "$root/discovery/bin/docker"
 TEST_REAL_DOCKER=$(command -v docker)
 TEST_DISCOVERY_PROJECT=$project
 export TEST_REAL_DOCKER TEST_DISCOVERY_PROJECT
 discovery_start(){
  cd "$root/discovery"
  unset COMPOSE_PROJECT_NAME COMPOSE_FILE COMPOSE_DISABLE_ENV_FILE COMPOSE_ENV_FILES COMPOSE_PROFILES
  PATH="$root/discovery/bin:$PATH" ./scripts/compose-up-pg19.sh -d postgres
 }
 if (discovery_start) >"$root/discovery.log" 2>&1; then exit 1; fi
 grep -q 'Legacy data detected' "$root/discovery.log"
 # automatic override selection with explicit project name must be validated
 cat > "$root/discovery/compose.override.yaml" <<'YAML'
services:
  postgres:
    environment:
      PGDATA: /var/lib/postgresql/alternate
YAML
 if [ "$repo" = rimbun ]; then mv "$root/discovery/compose.override.yaml" "$root/discovery/docker-compose.override.yml"; fi
 if (discovery_start) >"$root/discovery.override.log" 2>&1; then exit 1; fi
 grep -q 'Unexpected PGDATA override' "$root/discovery.override.log"

 actual_target=$(docker volume ls -q --filter name="^$target$")
 test -z "$actual_target"
 if PG19_LEGACY_MIGRATION_CONFIRMED=1 ./scripts/compose-up-pg19.sh -d --wait postgres >"$root/$project.confirm.log" 2>&1; then echo 'FAIL confirmation without target accepted'; exit 1; fi
 grep -q 'already initialized PG19 target' "$root/$project.confirm.log"
 # Explicit synthetic restored target preparation only, no ordinary guarded startup.
 "${C[@]}" up -d --wait --no-deps postgres
 sql -c 'CREATE TABLE migrated(v int); INSERT INTO migrated VALUES (42);'
 if [ -n "$legacyblob" ]; then
  if PG19_LEGACY_MIGRATION_CONFIRMED=1 ./scripts/compose-up-pg19.sh -d --wait postgres >"$root/$project.blob.log" 2>&1; then echo 'FAIL missing migrated blob accepted'; exit 1; fi
  grep -q 'requires a restored blob volume' "$root/$project.blob.log"
  docker volume create --label com.docker.compose.project="$project" --label com.docker.compose.volume=blob_storage_pg19 "$targetblob" >/dev/null
  docker run --rm --network none --mount "type=volume,source=$targetblob,target=/fixture" --entrypoint sh postgres:19 -ec 'printf blob-synthetic >/fixture/original'
 fi
 PG19_LEGACY_MIGRATION_CONFIRMED=1 ./scripts/compose-up-pg19.sh -d --wait postgres
 test "$(sql -Atc 'TABLE migrated')" = 42
 down_current
 # Old volumes MUST survive normal current project down -v and content remains identical.
 test "$(docker run --rm --network none --mount "type=volume,source=$legacy,target=/fixture,readonly" --entrypoint sh postgres:19 -ec 'cat /fixture/PG_VERSION; cat /fixture/marker')" = 17synthetic
 if [ -n "$legacyblob" ]; then test "$(docker run --rm --network none --mount "type=volume,source=$legacyblob,target=/fixture,readonly" --entrypoint sh postgres:19 -ec 'cat /fixture/original')" = blob-synthetic; fi
 cleanup; trap - EXIT
 remaining_volumes=$(docker volume ls -q --filter name="^$project")
 remaining_containers=$(docker ps -aq --filter label=com.docker.compose.project="$project")
 remaining_networks=$(docker network ls -q --filter label=com.docker.compose.project="$project")
 test -z "$remaining_volumes$remaining_containers$remaining_networks"
 echo "PASS $repo: direct gate, fresh, persistence, legacy refusal, confirmation target validation, protected legacy after down -v"
)
rm -rf -- "$root"
