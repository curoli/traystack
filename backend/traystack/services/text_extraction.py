"""Per-page extraction with conservative, explicitly heuristic quality checks."""

import json
import math
import os
import re
import subprocess
import sys
import tempfile
from collections import Counter
from dataclasses import asdict, dataclass, field
from importlib.metadata import version
from pathlib import Path
from statistics import mean
from typing import Any

import pymupdf
import pytesseract
from PIL import Image, ImageOps

from traystack.config import Settings
from traystack.ocr_model import MODEL_ID
from traystack.services.normalization import normalize_for_search
from traystack.services.text_documents import TEXT_DOCUMENT_VERSION, decode_text, html_text


class ProcessingError(Exception):
    """Only fixed reason codes may cross the worker/API boundary."""


@dataclass
class ExtractedPage:
    page_number: int
    text: str
    extraction_method: str
    status: str = "complete"
    quality_status: str = "no_known_issue"
    quality_warnings: list[str] = field(default_factory=list)
    confidence: float | None = None
    layout_metadata: dict[str, Any] = field(default_factory=dict)
    normalized_text: str = ""
    start_offset: int = 0
    end_offset: int = 0


@dataclass
class Extraction:
    pages: list[ExtractedPage]
    processor_versions: dict[str, str]
    plain_text: str = ""
    normalized_text: str = ""
    status: str = "unavailable"
    quality_status: str = "unassessed"
    quality_warnings: list[str] = field(default_factory=list)
    pages_processed: int = 0

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def assess_page(page: ExtractedPage, manual_review: bool) -> ExtractedPage:
    if "\x00" in page.text:
        page.text = page.text.replace("\x00", "\ufffd")
        page.quality_warnings.append("null_character_replaced")
    if not page.text.strip():
        page.status = "unavailable"
        page.quality_warnings.append("no_text_detected")
    elif (
        "\ufffd" in page.text
        or len(re.findall(r"[^\w\s.,;:!?()\[\]{}'\"/%+€$£&@#=<>*\\–—-]", page.text))
        > max(5, len(page.text) * 0.08)
        or sum(character.isalnum() for character in page.text) < 10
    ):
        page.quality_warnings.append("suspicious_text")
    if manual_review:
        page.quality_warnings.append("manual_review_requested")
    page.quality_warnings = sorted(set(page.quality_warnings))
    if page.quality_warnings or page.status != "complete":
        page.quality_status = "needs_review"
    return page


def ocr_page(image: Image.Image, page_number: int, parameters: dict[str, Any]) -> ExtractedPage:
    # Work with one bounded image. Respect camera orientation but never rewrite the source.
    image = ImageOps.exif_transpose(image).convert("RGB")
    max_pixels = parameters["max_pixels"]
    if image.width * image.height > max_pixels:
        scale = math.sqrt(max_pixels / (image.width * image.height))
        image = image.resize((max(1, int(image.width * scale)), max(1, int(image.height * scale))))
    if parameters.get("ocr_backend", "tesseract") == "paddleocr":
        return paddle_page(image, page_number, parameters)
    try:
        data = pytesseract.image_to_data(
            image,
            lang=parameters["ocr_languages"],
            config="--psm 3",
            output_type=pytesseract.Output.DICT,
            timeout=parameters["ocr_timeout_seconds"],
        )
    except (pytesseract.TesseractError, OSError):
        return ExtractedPage(
            page_number, "", "ocr", status="unavailable", quality_warnings=["ocr_failed"]
        )
    except RuntimeError:
        return ExtractedPage(
            page_number, "", "ocr", status="unavailable", quality_warnings=["ocr_timeout"]
        )
    lines: dict[tuple[int, int, int], list[str]] = {}
    words, confidences = [], []
    for index, text in enumerate(data["text"]):
        if not text.strip():
            continue
        key = (data["block_num"][index], data["par_num"][index], data["line_num"][index])
        lines.setdefault(key, []).append(text)
        confidence = float(data["conf"][index])
        if confidence >= 0:
            confidences.append(confidence)
        words.append(
            {
                "text": text,
                "bbox": [
                    data["left"][index],
                    data["top"][index],
                    data["width"][index],
                    data["height"][index],
                ],
                "confidence": confidence if confidence >= 0 else None,
            }
        )
    confidence = mean(confidences) if confidences else None
    warnings = []
    if confidence is None:
        warnings.append("ocr_confidence_unavailable")
    elif confidence < parameters["ocr_min_mean_confidence"] or (
        sum(score < 50 for score in confidences) / len(confidences) > 0.2
    ):
        warnings.append("low_ocr_confidence")
    return ExtractedPage(
        page_number,
        "\n".join(" ".join(words) for words in lines.values()),
        "ocr",
        quality_warnings=warnings,
        confidence=confidence,
        layout_metadata={
            "coordinate_space": "image_pixels",
            "width": image.width,
            "height": image.height,
            "words": words,
        },
    )


def paddle_page(image: Image.Image, page_number: int, parameters: dict[str, Any]) -> ExtractedPage:
    if parameters.get("ocr_model") != MODEL_ID:
        raise ProcessingError("unsupported_ocr_model")
    try:
        with tempfile.TemporaryDirectory(prefix="traystack-ocr-") as directory:
            image_path = Path(directory) / "input.png"
            output_path = Path(directory) / "output.json"
            image.save(image_path)
            subprocess.run(
                [
                    sys.executable,
                    "-m",
                    "traystack.ocr_runner",
                    str(image_path),
                    str(Settings().ocr_model_path),
                    str(output_path),
                ],
                check=True,
                env={**os.environ, "OMP_NUM_THREADS": "2", "OPENBLAS_NUM_THREADS": "1"},
                timeout=parameters["ocr_timeout_seconds"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            output = json.loads(output_path.read_text())
            lines = output["lines"]
        scores = [line["confidence"] for line in lines]
        confidence = mean(scores) if scores else None
        warnings = []
        # Engine-specific heuristic, not a calibrated probability of correctness.
        if confidence is None:
            warnings.append("ocr_confidence_unavailable")
        elif confidence < 80 or sum(score < 50 for score in scores) / len(scores) > 0.2:
            warnings.append("low_ocr_confidence")
        if output["detection_limit_hit"]:
            warnings.append("ocr_detection_limit")
        return ExtractedPage(
            page_number,
            "\n".join(line["text"] for line in lines),
            "ocr",
            confidence=confidence,
            quality_warnings=warnings,
            layout_metadata={
                "coordinate_space": "image_pixels",
                "width": image.width,
                "height": image.height,
                "ocr_engine": "paddleocr",
                "model": MODEL_ID,
                "confidence_unit": "recognition_line_score_percent",
                "lines": lines,
                "raw_contours": output["raw_contours"],
                "detection_limit_hit": output["detection_limit_hit"],
            },
        )
    except subprocess.TimeoutExpired:
        reason = "ocr_timeout"
    except (OSError, ValueError, subprocess.CalledProcessError):
        reason = "ocr_failed"
    return ExtractedPage(page_number, "", "ocr", status="unavailable", quality_warnings=[reason])


def embedded_pdf_content(page: pymupdf.Page) -> tuple[str, list[dict[str, Any]]]:
    # PyMuPDF 2.x's sorted *text* extractor deliberately excludes diagonal lines,
    # skips small spans, and removes page rotation. Sorting complete text blocks
    # instead retains their line order and leaves the original rendering intact.
    textpage = page.get_textpage(flags=pymupdf.TEXTFLAGS_TEXT)
    blocks = page.get_text("blocks", textpage=textpage, sort=True)
    text_blocks = [block for block in blocks if block[6] == 0]
    embedded = "\n".join(block[4].rstrip("\n") for block in text_blocks)
    raw_text = page.get_text("text", textpage=textpage)
    # The unsorted extraction is the conservative completeness reference. Do
    # not let a layout heuristic silently drop or duplicate searchable tokens.
    use_raw_order = Counter(embedded.split()) != Counter(raw_text.split())
    if use_raw_order:
        embedded = raw_text
    # Short embedded text is not retained: the extraction caller will OCR it.
    if len(embedded.strip()) < 20:
        return embedded, []
    if use_raw_order:
        words = page.get_text("words", textpage=textpage)
    else:
        block_order = {block[5]: index for index, block in enumerate(text_blocks)}
        words = sorted(
            page.get_text("words", textpage=textpage),
            key=lambda word: (block_order.get(word[5], len(block_order)), word[6], word[7]),
        )
    # PyMuPDF returns unrotated coordinates; our dimensions describe the rendered
    # page. Rotate each genuine word rectangle into that same coordinate space.
    return embedded, [
        {"bbox": list(pymupdf.Rect(word[:4]) * page.rotation_matrix), "text": word[4]}
        for word in words
    ]


def extract_source(path: Path, mime_type: str, parameters: dict[str, Any]) -> Extraction:
    versions = {
        "pymupdf": pymupdf.VersionBind,
        "pillow": version("pillow"),
        "pytesseract": version("pytesseract"),
    }
    try:
        versions["tesseract"] = str(pytesseract.get_tesseract_version())
    except (OSError, pytesseract.TesseractNotFoundError):
        versions["tesseract"] = "unavailable"
    if parameters.get("ocr_backend") == "paddleocr":
        versions.update(
            rapidocr=version("rapidocr"), onnxruntime=version("onnxruntime"), ocr_model=MODEL_ID
        )
    pages = []
    if mime_type in {"text/plain", "text/html"}:
        try:
            content = decode_text(path.read_bytes())
        except (UnicodeDecodeError, ValueError):
            raise ProcessingError("invalid_text_document") from None
        is_html = mime_type == "text/html"
        versions["text_documents"] = TEXT_DOCUMENT_VERSION
        page = ExtractedPage(
            1,
            html_text(content) if is_html else content,
            "html_text" if is_html else "plain_text",
            quality_warnings=["html_requires_review"] if is_html else [],
            layout_metadata={"coordinate_space": "logical_text", "physical_page": False},
        )
        pages.append(assess_page(page, parameters["requires_manual_review"]))
    elif mime_type == "application/pdf":
        with pymupdf.open(path) as document:
            if document.needs_pass:
                raise ProcessingError("encrypted_pdf")
            if not 0 < document.page_count <= parameters["max_pages"]:
                raise ProcessingError("source_page_limit_exceeded")
            for index in range(document.page_count):
                try:
                    source_page = document[index]
                    # Displayed raster content may contain contract text beside a header.
                    # Include inline images, which get_images() does not enumerate.
                    # Skip embedded-text extraction entirely when OCR is required.
                    embedded, words = "", []
                    if not source_page.get_image_info():
                        embedded, words = embedded_pdf_content(source_page)
                    if len(embedded.strip()) >= 20:
                        page = ExtractedPage(
                            index + 1,
                            embedded,
                            "embedded_pdf_text",
                            layout_metadata={
                                "coordinate_space": "pdf_points",
                                "width": source_page.rect.width,
                                "height": source_page.rect.height,
                                "words": words,
                            },
                        )
                    else:
                        scale = parameters["ocr_dpi"] / 72
                        area = source_page.rect.width * source_page.rect.height
                        scale = min(scale, math.sqrt(parameters["max_pixels"] / max(1, area)))
                        pixmap = source_page.get_pixmap(
                            matrix=pymupdf.Matrix(scale, scale),
                            alpha=False,
                            colorspace=pymupdf.csRGB,
                        )
                        image = Image.frombytes(
                            "RGB", (pixmap.width, pixmap.height), pixmap.samples
                        )
                        page = ocr_page(image, index + 1, parameters)
                except (RuntimeError, ValueError, OSError):
                    page = ExtractedPage(
                        index + 1,
                        "",
                        "unavailable",
                        status="unavailable",
                        quality_warnings=["page_extraction_failed"],
                    )
                pages.append(assess_page(page, parameters["requires_manual_review"]))
    elif mime_type in {"image/jpeg", "image/png"}:
        with Image.open(path) as image:
            if getattr(image, "n_frames", 1) != 1:
                raise ProcessingError("multi_frame_image_unsupported")
            page = ocr_page(image, 1, parameters)
        pages.append(assess_page(page, parameters["requires_manual_review"]))
    else:
        raise ProcessingError("unsupported_source_type")
    return build_canonical_text(Extraction(pages, versions))


def build_canonical_text(result: Extraction) -> Extraction:
    result.plain_text = "\n\f\n".join(page.text for page in result.pages)
    # Normalizing separately by page permits exact normalized page offsets. Empty pages
    # occupy a zero-length span. The full string equals normalization of plain_text.
    normalized = ""
    for page in result.pages:
        page.normalized_text = normalize_for_search(page.text)
        if normalized and page.normalized_text:
            normalized += " "
        page.start_offset = len(normalized)
        normalized += page.normalized_text
        page.end_offset = len(normalized)
    result.normalized_text = normalized
    assert normalized == normalize_for_search(result.plain_text)
    result.pages_processed = sum(page.status == "complete" for page in result.pages)
    result.status = (
        "complete"
        if result.pages_processed == len(result.pages)
        else ("partial" if result.pages_processed else "unavailable")
    )
    result.quality_warnings = sorted(
        {warning for page in result.pages for warning in page.quality_warnings}
    )
    qualities = {page.quality_status for page in result.pages}
    result.quality_status = (
        "needs_review"
        if "needs_review" in qualities
        else ("unassessed" if "unassessed" in qualities else "no_known_issue")
    )
    return result
