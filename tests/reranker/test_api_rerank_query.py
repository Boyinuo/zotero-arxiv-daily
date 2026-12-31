"""Tests for the cross-encoder interest-query construction."""

from datetime import datetime

from omegaconf import open_dict

from zotero_arxiv_daily.protocol import CorpusPaper
from zotero_arxiv_daily.reranker.api_rerank import ApiRerankReranker


def _rated_corpus():
    return [
        CorpusPaper(
            title="Recent low preference",
            abstract="recent abstract",
            added_date=datetime(2026, 2, 1),
            paths=[],
            preference_rating=1,
        ),
        CorpusPaper(
            title="Older high preference",
            abstract="older abstract",
            added_date=datetime(2026, 1, 1),
            paths=[],
            preference_rating=5,
        ),
    ]


def test_interest_query_prioritizes_and_labels_ratings(config):
    query = ApiRerankReranker._build_interest_query(
        _rated_corpus(), max_tokens=1000, config=config
    )

    assert "higher preference rating" in query
    assert "[Preference: 5/5]" in query
    assert "[Preference: 1/5]" in query
    assert query.index("Older high preference") < query.index("Recent low preference")


def test_zero_rating_strength_preserves_legacy_query(config):
    with open_dict(config):
        config.reranker.corpus_weighting.rating_strength = 0

    query = ApiRerankReranker._build_interest_query(
        _rated_corpus(), max_tokens=1000, config=config
    )

    assert "Preference:" not in query
    assert query.index("Recent low preference") < query.index("Older high preference")


def _dashscope_config(config):
    cfg = config.reranker.api_rerank
    with open_dict(config):
        cfg.key = "sk-fake"
        cfg.base_url = "https://dashscope.aliyuncs.com/compatible-api/v1"
        cfg.model = "qwen3-rerank"
        cfg.instruct = "Rank scientific papers by relevance."
        cfg.query_max_tokens = 30000  # reproduce the existing override
    return cfg


def _large_corpus(n=600):
    from datetime import timedelta

    return [CorpusPaper(
        title=f"Interest {i}: 多模态触觉传感器 and robot contact estimation",
        abstract="Vision and acoustic sensing for manipulation. 机器人触觉研究。" * 20,
        added_date=datetime(2026, 2, 1) - timedelta(days=i),
        paths=[], preference_rating=5 if i == 0 else None,
    ) for i in range(n)]


def _large_candidates(n):
    from tests.canned_responses import make_sample_paper

    return [make_sample_paper(
        title=f"Candidate {i} contact and force",
        abstract=("Dynamic tactile sensing. 多模态接触力估计。" * (200 if i % 2 else 4)),
        url=f"https://example.test/{i}",
    ) for i in range(n)]


def _assert_request(body, n, *, byte_count=False):
    import tiktoken

    enc = tiktoken.encoding_for_model("gpt-4o")
    def measure(text):
        return len(text.encode("utf-8")) if byte_count else len(enc.encode_ordinary(text))

    assert body["top_n"] == n == len(body["documents"])
    assert 0 < measure(body["query"]) <= 3200
    assert all(0 < measure(doc) <= 3200 for doc in body["documents"])
    assert all(len(doc.encode("utf-8")) <= 24000 for doc in body["documents"])
    assert len(body["query"].encode("utf-8")) <= 24000
    total = n * (measure(body["query"]) + measure(body.get("instruct", "")))
    total += sum(measure(doc) for doc in body["documents"])
    assert total <= 96000
    assert "\ufffd" not in body["query"] + "".join(body["documents"])
    # Original document identity/order is preserved even if abstracts shrink.
    assert all(doc.startswith(f"Candidate {i} ") for i, doc in enumerate(body["documents"]))


def _mock_results(n):
    return {"results": [
        {"index": i, "relevance_score": i / n} for i in reversed(range(n))
    ]}


def _mock_client(monkeypatch, post):
    from types import SimpleNamespace

    monkeypatch.setattr("zotero_arxiv_daily.reranker.api_rerank.OpenAI",
                        lambda **kwargs: SimpleNamespace(post=post))


def _bad_request(message):
    import httpx
    from openai import BadRequestError

    return BadRequestError(
        message, response=httpx.Response(400, request=httpx.Request("POST", "https://example.test/reranks")),
        body={"code": "InvalidParameter", "message": message},
    )


def test_large_hybrid_request_fits_and_scores_all_324_candidates(config, monkeypatch):
    import numpy as np
    from zotero_arxiv_daily.reranker.api import ApiEmbeddingReranker
    from zotero_arxiv_daily.reranker.hybrid import HybridReranker

    _dashscope_config(config)
    n = 324  # candidate count in failed run #262
    candidates = _large_candidates(n)
    original_abstracts = {c.url: c.abstract for c in candidates}
    requests = []

    def post(path, *, body, cast_to):
        assert path == "/reranks"
        _assert_request(body, n)
        assert "Interest 0:" in body["query"]
        assert "[Preference: 5/5]" in body["query"]
        assert "Interest 1:" in body["query"]  # not just one long abstract
        requests.append(body)
        return _mock_results(n)

    _mock_client(monkeypatch, post)
    monkeypatch.setattr(ApiEmbeddingReranker, "compute_scores",
                        lambda self, papers, corpus: np.full(len(papers), 6.0))
    ranked = HybridReranker(config).rerank(candidates, _large_corpus())
    assert len(requests) == 1 and len(ranked) == n
    assert [paper.score for paper in ranked] == sorted((paper.score for paper in ranked), reverse=True)
    assert ranked[0].score == round((6.0 + (n - 1) / n * 10) / 2, 1)
    for paper in ranked:
        i = int(paper.url.rsplit("/", 1)[-1])
        assert paper.score == round((6.0 + i / n * 10) / 2, 1)
        assert paper.embedding_score == 6.0
        assert paper.rerank_score == round(i / n * 10, 1)
        assert paper.abstract == original_abstracts[paper.url]


def test_dashscope_small_request_keeps_full_text_and_user_cap(config, monkeypatch):
    cfg = _dashscope_config(config)
    cfg.query_max_tokens = 100
    candidates = _large_candidates(1)
    corpus = _rated_corpus()
    expected_doc = candidates[0].title + " " + candidates[0].abstract

    def post(path, *, body, cast_to):
        import tiktoken
        enc = tiktoken.encoding_for_model("gpt-4o")
        assert len(enc.encode_ordinary(body["query"])) <= 100
        assert "Older high preference: older abstract" in body["query"]
        assert body["documents"] == [expected_doc]
        return _mock_results(1)

    _mock_client(monkeypatch, post)
    ApiRerankReranker(config).compute_scores(candidates, corpus)


def test_retry_length_error_once_with_conservative_byte_budget(config, monkeypatch):
    _dashscope_config(config)
    n = 324
    requests = []

    def post(path, *, body, cast_to):
        requests.append(body)
        if len(requests) == 1:
            _assert_request(body, n)
            raise _bad_request("Value error, query is invalid, it should not be larger than 30000: input.query")
        _assert_request(body, n, byte_count=True)
        assert body["query"] != requests[0]["query"]
        assert body["instruct"] == requests[0]["instruct"]
        return _mock_results(n)

    _mock_client(monkeypatch, post)
    scores = ApiRerankReranker(config).compute_scores(_large_candidates(n), _large_corpus())
    assert len(requests) == 2 and len(scores) == n
    assert scores[-1] == (n - 1) / n * 10


def test_unrelated_bad_request_not_retried(config, monkeypatch):
    import pytest
    from openai import BadRequestError

    _dashscope_config(config)
    calls = []

    def post(*args, **kwargs):
        calls.append(True)
        raise _bad_request("Invalid model name")

    _mock_client(monkeypatch, post)
    with pytest.raises(BadRequestError, match="Invalid model name"):
        ApiRerankReranker(config).compute_scores(_large_candidates(2), _rated_corpus())
    assert len(calls) == 1


def test_length_error_retry_has_hard_stop(config, monkeypatch):
    import pytest
    from openai import BadRequestError

    _dashscope_config(config)
    calls = []

    def post(*args, **kwargs):
        calls.append(True)
        raise _bad_request("input.query exceeds maximum length")

    _mock_client(monkeypatch, post)
    with pytest.raises(BadRequestError):
        ApiRerankReranker(config).compute_scores(_large_candidates(2), _large_corpus())
    assert len(calls) == 2


def test_dashscope_document_limit_without_silent_candidate_loss(config, monkeypatch):
    import pytest

    _dashscope_config(config)
    calls = []

    def post(path, *, body, cast_to):
        calls.append(body)
        _assert_request(body, 500)
        return _mock_results(500)

    _mock_client(monkeypatch, post)
    model = ApiRerankReranker(config)
    assert len(model.compute_scores(_large_candidates(500), _large_corpus())) == 500
    with pytest.raises(ValueError, match="got 501"):
        model.compute_scores(_large_candidates(501), _large_corpus())
    assert len(calls) == 1


def test_non_dashscope_endpoint_keeps_legacy_query_and_documents(config, monkeypatch):
    cfg = _dashscope_config(config)
    cfg.base_url = "https://example.test/v1"
    corpus = _rated_corpus()
    candidates = _large_candidates(2)

    def post(path, *, body, cast_to):
        assert body["query"] == ApiRerankReranker._build_interest_query(corpus, 30000, config)
        assert body["documents"] == [c.title + " " + c.abstract for c in candidates]
        return _mock_results(2)

    _mock_client(monkeypatch, post)
    assert len(ApiRerankReranker(config).compute_scores(candidates, corpus)) == 2


def test_dashscope_missing_candidate_score_is_not_silently_zeroed(config, monkeypatch):
    import pytest

    _dashscope_config(config)
    _mock_client(monkeypatch, lambda *args, **kwargs: _mock_results(1))
    with pytest.raises(ValueError, match="every candidate"):
        ApiRerankReranker(config).compute_scores(_large_candidates(2), _rated_corpus())


def test_empty_candidate_list_does_not_open_client(config, monkeypatch):
    _dashscope_config(config)
    def fail(**kwargs):
        raise AssertionError("Should not open a client for an empty candidate list")
    monkeypatch.setattr("zotero_arxiv_daily.reranker.api_rerank.OpenAI", fail)
    assert ApiRerankReranker(config).compute_scores([], _rated_corpus()).size == 0
