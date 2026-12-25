from pathlib import Path
from uuid import uuid4

import pytest
from sqlalchemy.engine import make_url

from traystack.check_blob_store import BlobAlignmentError, check_blob_store, main

FIXTURES = Path(__file__).resolve().parents[2] / "examples" / "synthetic-contracts"
pytestmark = pytest.mark.integration


def upload(client, name):
    fixture = FIXTURES / name
    response = client.post(
        "/api/documents/upload",
        data={"title": "Synthetic alignment fixture"},
        files={"file": (fixture.name, fixture.read_bytes(), "application/pdf")},
    )
    assert response.status_code == 201


def test_empty_database_allows_empty_blob_store(client, database_url, tmp_path):
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    assert check_blob_store(database_url, replacement) == 0


def test_existing_artifacts_require_matching_blob_store(client, database_url, tmp_path):
    upload(client, "A-confidentiality.pdf")
    root = client.app.state.storage.root
    assert check_blob_store(database_url, root) == 0

    replacement = tmp_path / "replacement"
    replacement.mkdir()
    with pytest.raises(BlobAlignmentError, match="do not match"):
        check_blob_store(database_url, replacement)

    # Even a nonempty replacement volume is insufficient when no referenced
    # artifact resolves to a file of its recorded size.
    source = next(root.glob("*/*/*"))
    target = replacement / source.relative_to(root)
    target.parent.mkdir(parents=True)
    target.write_bytes(b"truncated")
    with pytest.raises(BlobAlignmentError, match="do not match"):
        check_blob_store(database_url, replacement)
    target.write_bytes(source.read_bytes())
    assert check_blob_store(database_url, replacement) == 0


def test_partial_missing_artifacts_remain_recoverable(
    client, database_url, tmp_path, monkeypatch, capsys
):
    upload(client, "A-confidentiality.pdf")
    upload(client, "D-delivery.pdf")
    root = client.app.state.storage.root
    assert check_blob_store(database_url, root) == 0

    replacement = tmp_path / "replacement"
    replacement.mkdir()
    source = next(root.glob("*/*/*"))
    target = replacement / source.relative_to(root)
    target.parent.mkdir(parents=True)
    target.write_bytes(source.read_bytes())
    assert check_blob_store(database_url, replacement) == 1
    monkeypatch.setenv("DATABASE_URL", database_url)
    monkeypatch.setenv("STORAGE_PATH", str(replacement))
    main()
    warning = capsys.readouterr().err
    assert "Warning: 1 existing artifact references" in warning
    assert str(replacement) not in warning
    assert source.name not in warning


def test_alignment_resolves_application_search_path(engine, database_url, tmp_path):
    schema = "alignment_" + uuid4().hex
    replacement = tmp_path / "replacement"
    replacement.mkdir()
    scoped = make_url(database_url).update_query_dict({"options": f"-csearch_path={schema}"})
    scoped_url = scoped.render_as_string(hide_password=False)
    with engine.begin() as connection:
        connection.exec_driver_sql(f"CREATE SCHEMA {schema}")
    try:
        # No artifacts relation is the legitimate pre-migration case.
        assert check_blob_store(scoped_url, replacement) == 0
        with engine.begin() as connection:
            connection.exec_driver_sql(
                f"CREATE TABLE {schema}.artifacts (storage_key text, size_bytes bigint)"
            )
            connection.exec_driver_sql(
                f"INSERT INTO {schema}.artifacts VALUES ('aa/aa/" + "a" * 64 + "', 17)"
            )
        with pytest.raises(BlobAlignmentError, match="do not match"):
            check_blob_store(scoped_url, replacement)
    finally:
        with engine.begin() as connection:
            connection.exec_driver_sql(f"DROP SCHEMA {schema} CASCADE")
