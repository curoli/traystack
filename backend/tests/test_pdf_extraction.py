"""Exercise extraction of real PDF text, including non-horizontal typography."""

import hashlib
from collections import Counter
from io import BytesIO

import pymupdf
import pytest
from PIL import Image

from traystack.services.text_extraction import embedded_pdf_content, extract_source

HORIZONTAL = "Ordinary horizontal contract clause with enough text."
DIAGONAL = "DIAGONAL UNIQUE CLAUSE"
TINY = "Tiny clause"
ROTATED = "Text on a rotated page expected to remain intact."


@pytest.fixture
def diagonal_pdf(tmp_path):
    """Use actual PDF transforms, not mocked extraction results."""
    path = tmp_path / "mixed-diagonal.pdf"
    with pymupdf.open() as document:
        page = document.new_page(width=595, height=842)
        origin = pymupdf.Point(160, 220)
        # Insert the diagonal line *first*: block sorting should still put the
        # higher horizontal paragraph first, without reversing the diagonal phrase.
        page.insert_text(origin, DIAGONAL, morph=(origin, pymupdf.Matrix(32)), fontsize=12)
        page.insert_text((50, 50), HORIZONTAL, fontsize=12)
        page.insert_text((50, 370), TINY, fontsize=2)
        page = document.new_page(width=595, height=842)
        page.insert_text((50, 50), ROTATED, fontsize=12)
        page.set_rotation(90)
        document.save(path)
    return path


def test_diagonal_and_small_text_are_preserved_with_genuine_word_boxes(diagonal_pdf):
    expected = f"{HORIZONTAL}\n{DIAGONAL}\n{TINY}"
    with pymupdf.open(diagonal_pdf) as document:
        page = document[0]
        assert not page.get_image_info()
        lines = [line for block in page.get_text("dict")["blocks"] for line in block["lines"]]
        assert any(line["dir"][0] and line["dir"][1] for line in lines)
        assert Counter(page.get_text("text").split()) == Counter(expected.split())
        embedded, words = embedded_pdf_content(page)
        assert embedded == expected
        assert [word["text"] for word in words] == expected.split()
        native_words = Counter((word[4], tuple(word[:4])) for word in page.get_text("words"))
        assert Counter((word["text"], tuple(word["bbox"])) for word in words) == native_words
        for word in words:
            rectangle = pymupdf.Rect(word["bbox"])
            assert not rectangle.is_empty and page.rect.contains(rectangle)


def test_rotated_page_geometry_matches_rendering_and_does_not_modify_source(diagonal_pdf):
    original_hash = hashlib.sha256(diagonal_pdf.read_bytes()).hexdigest()
    with pymupdf.open(diagonal_pdf) as document:
        page = document[1]
        assert page.rotation == 90
        before = page.get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
        native_words = page.get_text("words")
        embedded, words = embedded_pdf_content(page)
        after = page.get_pixmap(matrix=pymupdf.Matrix(1, 1), alpha=False)
        assert embedded == ROTATED
        assert page.rotation == 90 and page.rect.width == 842 and page.rect.height == 595
        assert (after.width, after.height, after.samples) == (
            before.width,
            before.height,
            before.samples,
        )
        for word, native in zip(words, native_words, strict=True):
            assert word["text"] == native[4]
            rectangle = pymupdf.Rect(native[:4]) * page.rotation_matrix
            assert word["bbox"] == pytest.approx(list(rectangle), abs=0.01)
            assert page.rect.contains(rectangle)
            crop = Image.frombytes("RGB", (after.width, after.height), after.samples).crop(
                tuple(int(v) for v in rectangle)
            )
            assert crop.getextrema()[0][0] < 128  # genuine visible ink at the reported position
    assert hashlib.sha256(diagonal_pdf.read_bytes()).hexdigest() == original_hash


def test_embedded_extraction_preserves_text_normalization_and_rotation(diagonal_pdf):
    result = extract_source(
        diagonal_pdf,
        "application/pdf",
        dict(ocr_backend="tesseract", max_pages=5, requires_manual_review=False),
    )
    assert result.status == "complete" and result.quality_status == "no_known_issue"
    assert [page.extraction_method for page in result.pages] == ["embedded_pdf_text"] * 2
    assert DIAGONAL.lower() in result.normalized_text
    assert TINY.lower() in result.normalized_text
    assert ROTATED.lower() in result.normalized_text
    for page in result.pages:
        assert result.normalized_text[page.start_offset : page.end_offset] == page.normalized_text
    assert result.pages[1].layout_metadata["width"] == 842
    assert result.pages[1].layout_metadata["height"] == 595


@pytest.mark.integration
def test_diagonal_clause_is_searchable_and_original_preview_remains_intact(client, diagonal_pdf):
    from test_pipeline import enqueue, run_worker, selected_text, upload_bytes

    original = diagonal_pdf.read_bytes()
    document = upload_bytes(client, original)
    job = enqueue(client, document)
    assert run_worker(client)
    finished = client.get(f"/api/jobs/{job['id']}").json()
    assert finished["status"] == "completed"
    assert finished["processor_versions"]["pymupdf"] == pymupdf.VersionBind
    index = selected_text(client, document)
    assert index["status"] == "complete" and index["quality_status"] == "no_known_issue"
    assert DIAGONAL.lower() in index["normalized_text"]
    response = client.post("/api/search", json={"query": DIAGONAL, "mode": "normalized"})
    assert response.status_code == 200, response.text
    (result,) = response.json()["results"]
    assert result["page_number"] == 1 and result["matched_text"] == DIAGONAL.lower()
    content = client.get(f"/api/artifacts/{result['artifact_id']}/content")
    assert content.status_code == 200 and content.content == original
    with pymupdf.open(stream=content.content, filetype="pdf") as pdf:
        assert pdf[1].rotation == 90
        pixmap = pdf[0].get_pixmap(alpha=False)
        assert (pixmap.width, pixmap.height) == (595, 842)
        assert min(pixmap.samples) < 128


def test_ocr_pages_skip_unused_embedded_word_boxes(tmp_path, monkeypatch):
    path = tmp_path / "ocr-pages.pdf"
    image = BytesIO()
    Image.new("RGB", (40, 40), "lightblue").save(image, format="PNG")
    with pymupdf.open() as document:
        page = document.new_page(width=400, height=300)
        page.insert_text((30, 30), HORIZONTAL, fontsize=12)
        page.insert_image(pymupdf.Rect(30, 70, 70, 110), stream=image.getvalue())
        page = document.new_page(width=400, height=300)
        page.insert_text((30, 30), "Short", fontsize=12)
        document.save(path)

    from traystack.services import text_extraction

    original_content = text_extraction.embedded_pdf_content
    original_get_text = pymupdf.Page.get_text
    visited = []

    def inspect_content(page):
        visited.append(page.number)
        return original_content(page)

    def require_no_word_boxes(page, option="text", *args, **kwargs):
        assert option != "words"
        return original_get_text(page, option, *args, **kwargs)

    monkeypatch.setattr(text_extraction, "embedded_pdf_content", inspect_content)
    monkeypatch.setattr(pymupdf.Page, "get_text", require_no_word_boxes)
    result = extract_source(
        path,
        "application/pdf",
        dict(
            ocr_backend="tesseract", max_pages=5, requires_manual_review=False,
            ocr_dpi=144, max_pixels=1_000_000, ocr_languages="eng",
            ocr_timeout_seconds=20, ocr_min_mean_confidence=0,
        ),
    )
    assert visited == [1]  # Image page never enters the embedded-text path.
    assert [page.extraction_method for page in result.pages] == ["ocr", "ocr"]
    assert "ordinary horizontal contract clause" in result.pages[0].normalized_text
    assert "short" in result.pages[1].normalized_text
