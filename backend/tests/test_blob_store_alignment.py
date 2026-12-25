from pathlib import Path

import pytest

from traystack.check_blob_store import BlobAlignmentError, check_blob_store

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


def test_partial_missing_artifacts_remain_recoverable(client, database_url, tmp_path):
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
