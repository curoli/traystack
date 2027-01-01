import hashlib
import json
import os
import socket
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
from test_search import indexed
from tokenizers import CompiledTokenizer

from traystack.api import search as search_api
from traystack.services.semantic import (
    SemanticEngine,
    SemanticInputTooLong,
    SemanticUnavailable,
    semantic_score,
)


def test_semantic_scale_reserves_100_for_comparison_identity():
    assert semantic_score("a", "a", 0.999999) == 100
    assert semantic_score("a", "b", 1) == 99.99
    assert semantic_score("a", "b", -0.2) == 0
    assert semantic_score("a", "b", 0.75) == 75


@pytest.fixture
def fake_engine(monkeypatch):
    calls = []

    def compare(query, passages):
        calls.append((query, passages))
        return [(100, 1) if text == query else (60, 0.6) for text in passages]

    engine = SimpleNamespace(
        compare=compare,
        provenance=lambda: dict(
            model="test-model", pipeline="test-v1", score_version="test", max_tokens=128
        ),
    )
    monkeypatch.setattr(search_api, "get_engine", lambda *args: engine)
    return calls


@pytest.mark.integration
def test_semantic_filters_all_candidates_before_counts_and_pagination(client, fake_engine):
    indexed(client, "Mixed", ["Keep this clause. Keep that clause."])
    indexed(client, "Different", ["Keep that clause."])
    payload = {
        "query": "Keep this clause",
        "minimum_score": 60,
        "minimum_semantic_score": 80,
        "limit": 1,
        "occurrence_limit": 1,
    }
    result = client.post("/api/search/textual", json=payload)
    assert result.status_code == 200
    body = result.json()
    assert body["textual_candidates_total"] == 3
    assert body["summary"]["occurrences_total"] == 1
    assert body["summary"]["documents_with_matches"] == 1
    assert body["summary"]["documents_without_matches"] == 1
    assert body["results"][0]["occurrence_total"] == 1
    assert body["results"][0]["occurrences"][0]["semantic_score"] == 100
    assert len(fake_engine[-1][1]) == 3  # Not just the requested page.
    all_scores = client.post(
        "/api/search/textual", json={**payload, "minimum_semantic_score": 0}
    ).json()
    assert all_scores["summary"]["occurrences_total"] == 3
    assert all_scores["minimum_semantic_score"] == 0
    assert "permissive_semantic_threshold" in all_scores["warnings"]
    strict = client.post(
        "/api/search/textual", json={**payload, "minimum_semantic_score": 100}
    ).json()
    assert strict["summary"]["occurrences_total"] == 1
    assert "semantic_exact_only" in strict["warnings"]
    for score in [-1, 101, "NaN", "Infinity"]:
        assert (
            client.post(
                "/api/search/textual", json={**payload, "minimum_semantic_score": score}
            ).status_code
            == 422
        )


@pytest.mark.integration
def test_semantic_is_optional_and_failure_never_falls_back_to_success(client, monkeypatch):
    indexed(client, "One", ["A valid contract clause"])

    def unavailable(*args):
        raise SemanticUnavailable("Semantic model is unavailable.")

    monkeypatch.setattr(search_api, "get_engine", unavailable)
    payload = {"query": "valid contract", "minimum_score": 100}
    assert client.post("/api/search/textual", json=payload).status_code == 200
    failed = client.post("/api/search/textual", json={**payload, "minimum_semantic_score": 0})
    assert failed.status_code == 503
    assert set(failed.json()) == {"detail"}
    assert (
        client.post("/api/search", json={"query": "missing", "relation": "lacks"}).json()["total"]
        == 1
    )


@pytest.mark.integration
def test_semantic_candidate_budget_aborts_before_loading_model(client, monkeypatch):
    for index in range(3):
        indexed(client, f"Repeated {index}", ["target " * 200])
    monkeypatch.setattr(search_api, "get_engine", lambda *args: pytest.fail("Model must not load"))
    response = client.post(
        "/api/search/textual",
        json={"query": "target", "minimum_score": 100, "minimum_semantic_score": 0},
    )
    assert response.status_code == 422
    assert set(response.json()) == {"detail"}
    detail = response.json()["detail"]
    assert detail["reason"] == "semantic_passage_limit"
    assert detail["observed_at_least"] == 600
    assert detail["documents_inspected"] == 3
    assert detail["results_complete"] is False


@pytest.fixture
def real_engine(tmp_path):
    root = os.environ.get("SEMANTIC_MODEL_PATH")
    if not root:
        pytest.skip("Set SEMANTIC_MODEL_PATH to the prepared pinned model for offline model tests")
    return SemanticEngine(Path(root), tmp_path / "cache")


def test_real_model_offline_cache_and_no_silent_truncation(real_engine, monkeypatch):
    # No test double for inference: exercise the real quantized model without sockets.
    monkeypatch.setattr(socket, "socket", lambda *args, **kwargs: pytest.fail("Network accessed"))
    query = "The receiving party shall not disclose confidential information."
    passages = [
        query,
        "The receiving party shall disclose confidential information.",
        "The receiving party shall not share confidential information.",
        "The price is EUR 500.",
        "The price is EUR 5000.",
    ]
    scores = real_engine.compare(query, passages)
    assert scores[0][0] == 100
    assert all(0 <= score < 100 and -1 <= cosine <= 1 for score, cosine in scores[1:])
    assert scores[1][0] > 50  # A negation change can retain high model similarity.
    assert len(list(real_engine.cache_path.glob("*.json"))) == 5
    original_session = real_engine.session
    real_engine.session = SimpleNamespace(run=lambda *args: pytest.fail("Cache not used"))
    assert np.allclose(real_engine.compare(query, passages), scores)
    real_engine.session = original_session
    # Corrupt derived cache data is regenerated, never used as a semantic score.
    real_engine._cache_file(query).write_text("[null]")
    assert np.allclose(real_engine.compare(query, passages), scores)
    with pytest.raises(SemanticInputTooLong, match="No text was truncated"):
        real_engine.compare("word " * 200, [query])
    assert isinstance(real_engine.tokenizer, CompiledTokenizer)
    short = real_engine.tokenizer.encode("word")
    long = real_engine.tokenizer.encode("word " * 200)
    assert len(short.ids) < 128 < len(long.ids)
    assert short.attention_mask == [1] * len(short.ids)
    assert long.attention_mask == [1] * len(long.ids)

    def inference_failure(*args):
        raise RuntimeError("Simulated local runtime failure")

    real_engine.session = SimpleNamespace(run=inference_failure)
    with pytest.raises(SemanticUnavailable, match="No results were returned"):
        real_engine.compare("Uncached expression", [query])
    real_engine.session = original_session
    assert real_engine.gate.acquire(blocking=False)
    try:
        with pytest.raises(SemanticUnavailable, match="busy"):
            real_engine.compare(query, passages)
    finally:
        real_engine.gate.release()


@pytest.mark.integration
def test_real_api_scores_and_identity_modes(client, real_engine, monkeypatch):
    monkeypatch.setattr(search_api, "get_engine", lambda *args: real_engine)
    indexed(client, "Case", ["THE receiving party shall not disclose information."])
    payload = {
        "query": "The receiving party shall not disclose information.",
        "minimum_score": 85,
        "minimum_semantic_score": 100,
    }
    normalized = client.post("/api/search/textual", json=payload).json()
    assert normalized["summary"]["occurrences_total"] == 1
    assert normalized["semantic"]["model"].startswith("Xenova/")
    exact = client.post("/api/search/textual", json={**payload, "mode": "exact"}).json()
    assert exact["summary"]["occurrences_total"] == 0


def test_real_model_budgets_stop_without_partial_scores(real_engine, monkeypatch):
    from traystack.services import semantic
    from traystack.services.textual_matching import SearchTooBroad

    with pytest.raises(SearchTooBroad) as caught:
        real_engine.compare("query", ["word " * 99 + str(index) for index in range(401)])
    assert caught.value.reason == "semantic_token_limit"
    assert not list(real_engine.cache_path.glob("*.json"))
    # Check the deadline after the final inference/cache batch as well as before it.
    real_engine.compare("cached query", ["cached passage"])
    clock = iter([0, 21])
    monkeypatch.setattr(semantic.time, "monotonic", lambda: next(clock))
    with pytest.raises(SearchTooBroad) as caught:
        real_engine.compare("cached query", ["cached passage"])
    assert caught.value.reason == "semantic_time_limit"
    assert caught.value.detail()["results_complete"] is False


def test_complete_warm_cache_avoids_directory_scan_but_misses_still_enforce_quota(
    real_engine, monkeypatch
):
    query, passage = "The buyer pays EUR 500.", "The buyer pays EUR 5000."
    expected = real_engine.compare(query, [passage])
    original_glob = Path.glob
    scans = []

    def track_scan(path, pattern, **kwargs):
        if path == real_engine.cache_path:
            scans.append(pattern)
        return original_glob(path, pattern, **kwargs)

    monkeypatch.setattr(Path, "glob", track_scan)
    assert real_engine.compare(query, [passage]) == expected
    assert scans == []
    real_engine.compare(query, ["A new uncached delivery clause."])
    assert scans == ["*.json"]


def test_pinned_model_multilingual_tokenization_parity(real_engine):
    # Reference inputs captured with Tokenizers 0.23.3 against the same pinned
    # tokenizer artifact. Preserve the actual ONNX model inputs after migration.
    fixtures = [
        (
            "The receiving party shall not disclose confidential information.",
            [0, 581, 217063, 19085, 35299, 959, 2837, 155648, 174916, 4677, 5, 2],
        ),
        (
            "Kündigung erfolgt spätestens am 31. Dezember. Straße, Größe, Maß.",
            [0, 194871, 62857, 206505, 444, 15554, 51681, 5, 90515, 4, 66461, 4, 94259, 5, 2],
        ),
        (
            "本契約の価格は500ユーロです。",
            [0, 19071, 38878, 154, 33570, 342, 4283, 185655, 11119, 1453, 30, 2],
        ),
        ("سعر العقد ٥٠٠ يورو.", [0, 87975, 198428, 6, 67347, 172301, 208536, 5, 2]),
    ]
    for text, expected_ids in fixtures:
        encoding = real_engine.tokenizer.encode(text)
        assert encoding.ids == expected_ids
        assert encoding.type_ids == [0] * len(expected_ids)
        assert encoding.attention_mask == [1] * len(expected_ids)


def test_previous_tokenizers_cache_remains_isolated(real_engine):
    # Model and score stay pinned; the tokenizer version alone separates cache namespaces.
    previous_identity = real_engine.identity.rsplit("|tok=", 1)[0] + "|tok=0.23.3"
    previous = (
        real_engine.cache_path.parent / hashlib.sha256(previous_identity.encode()).hexdigest()
    )
    previous.mkdir()
    query = "The seller must deliver the goods."
    document = "The seller must not deliver the goods."
    old_vector_file = previous / (hashlib.sha256(query.encode()).hexdigest() + ".json")
    old_vector = [1.0] + [0.0] * 383
    old_vector_file.write_text(json.dumps(old_vector))
    assert real_engine.cache_path != previous
    assert real_engine._read(query) is None
    scores = real_engine.compare(query, [document])
    assert np.allclose(real_engine.compare(query, [document]), scores)
    assert real_engine._read(query) is not None
    assert json.loads(old_vector_file.read_text()) == old_vector
    assert not np.allclose(real_engine._read(query), old_vector)


@pytest.mark.integration
def test_real_semantic_saved_run_paging_preserves_provenance(client, real_engine, monkeypatch):
    from traystack.api import search_runs as runs_api

    indexed(client, "First", ["target phrase. target phrase applies."])
    indexed(client, "Second", ["target phrase."])
    monkeypatch.setattr(runs_api, "get_engine", lambda *args: real_engine)
    # The first response shows only one document and occurrence. Its saved
    # snapshot must retain every score without touching either model or cache.
    response = client.post(
        "/api/search-runs",
        json={
            "search": {
                "query": "target phrase",
                "minimum_score": 100,
                "minimum_semantic_score": 0,
                "limit": 1,
                "occurrence_limit": 1,
            }
        },
    )
    assert response.status_code == 201, response.text
    first = response.json()
    assert first["summary"]["occurrences_total"] == 3
    assert first["semantic"]["pipeline"] == real_engine.identity
    identity = first["run_id"]
    monkeypatch.setattr(runs_api, "get_engine", lambda *args: pytest.fail("Model was reloaded"))
    monkeypatch.setattr(real_engine, "compare", lambda *args: pytest.fail("Scores were recomputed"))
    second_response = client.get(f"/api/search-runs/{identity}", params={"offset": 1, "limit": 1})
    assert second_response.status_code == 200, second_response.text
    second = second_response.json()
    assert second["summary"] == first["summary"]
    assert second["semantic"] == first["semantic"]
    assert (
        second["results"][0]["document"]["document_id"]
        != first["results"][0]["document"]["document_id"]
    )
    workspace = client.get(f"/api/search-runs/{identity}/workspace").json()
    assert workspace["semantic"] == first["semantic"]
    assert sum(len(group["occurrences"]) for group in workspace["results"]) == 3
