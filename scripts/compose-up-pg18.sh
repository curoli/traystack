#!/bin/sh
printf '%s\n' 'The PG18 startup helper is retired in this revision. Use ./scripts/compose-up-pg19.sh only after consulting docs/postgres19-upgrade.md. Restore the recorded PG18 revision for rollback.' >&2
exit 1
