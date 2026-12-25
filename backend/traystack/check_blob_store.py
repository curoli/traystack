"""Read-only startup check for the paired PostgreSQL and blob recovery set."""

import sys
from pathlib import Path

from sqlalchemy import create_engine, text

from traystack.config import Settings
from traystack.services.storage import LocalStorage


class BlobAlignmentError(RuntimeError):
    """The database and blob store cannot safely be used as a pair."""


def check_blob_store(database_url: str, root: Path) -> int:
    """Reject a wholly mismatched pair; return the number of unavailable references."""
    if not root.is_dir():
        raise BlobAlignmentError("Expected blob storage directory is missing.")
    storage = LocalStorage(root)
    engine = create_engine(database_url)
    matching = unavailable = 0
    try:
        with engine.connect() as connection:
            connection.exec_driver_sql("SET TRANSACTION READ ONLY")
            # A newly initialized, not-yet-migrated database has no artifacts
            # table in the effective application search path. An existing
            # database may also legitimately be empty.
            if connection.scalar(text("SELECT to_regclass('artifacts')")) is None:
                return 0
            rows = connection.execution_options(stream_results=True).execute(
                text("SELECT DISTINCT storage_key, size_bytes FROM artifacts")
            )
            for storage_key, expected_size in rows:
                try:
                    path = storage.path_for(storage_key)
                    if path.is_file() and path.stat().st_size == expected_size:
                        matching += 1
                    else:
                        unavailable += 1
                except (OSError, ValueError):
                    unavailable += 1
    finally:
        engine.dispose()

    # An empty/replaced store beside a populated DB is a data-loss hazard.
    # Partial pre-existing missing-artifact states remain available for the
    # application's normal error/recovery workflow; this is not a migration
    # hash verification or a repair tool.
    if unavailable and not matching:
        raise BlobAlignmentError(
            "Database artifact references do not match the blob store. "
            "Restore and verify the matching database/blob recovery set."
        )
    return unavailable


def main() -> None:
    try:
        settings = Settings()
        unavailable = check_blob_store(settings.database_url, settings.storage_path)
    except BlobAlignmentError as error:
        print(str(error), file=sys.stderr)
        raise SystemExit(1) from None
    except Exception:
        # Never log a database URL, artifact key or document contents.
        print(
            "Could not verify database/blob alignment; application startup refused.",
            file=sys.stderr,
        )
        raise SystemExit(1) from None
    if unavailable:
        print(
            f"Warning: {unavailable} existing artifact references are unavailable; "
            "preserve the current recovery set and investigate in the application.",
            file=sys.stderr,
        )


if __name__ == "__main__":
    main()
