"""Qwen3-Rerank cross-encoder — scores candidate papers against a user
interest query built from the Zotero corpus.

This is a *cross-encoder* (not a bi-encoder like the local or api_embedding
rerankers). The model reads ``(query, document)`` pairs jointly and produces
relevance scores directly. Keep all candidates in the same request where
possible, because DashScope relevance scores are request-relative.
"""

from __future__ import annotations

from collections.abc import Callable
from urllib.parse import urlsplit

import numpy as np
import tiktoken
from loguru import logger
from openai import BadRequestError, OpenAI

from .base import BaseReranker, register_reranker
from .interest_profile import corpus_by_priority, has_active_ratings
from ..protocol import Paper, CorpusPaper

# DashScope's qwen3-rerank API (as distinct from the model's context window):
# 4,000 tokens per query/document, 500 documents, 120,000 tokens per request,
# where total = query tokens * document count + sum(document tokens).
# https://help.aliyun.com/en/model-studio/qwen3-rerank
# GPT-4o tokenization is only an estimate for Qwen. Leave 20% headroom and
# also guard raw UTF-8 length against the input.query size validation.
_QWEN_MAX_DOCUMENTS = 500
_QWEN_ITEM_BUDGET = 3200
_QWEN_REQUEST_BUDGET = 96000
_QWEN_MAX_ITEM_BYTES = 24000


def _is_dashscope_qwen(cfg) -> bool:
    host = urlsplit(str(cfg.base_url)).hostname or ""
    return cfg.model == "qwen3-rerank" and host.endswith(".aliyuncs.com")


def _is_length_error(exc: BadRequestError) -> bool:
    """Retry only a length-related HTTP 400, not other API errors."""
    message = str(exc).lower()
    return any(s in message for s in (
        "larger than", "too long", "too large", "too many", "exceed", "maximum length", "max length",
        "token limit", "maximum number of tokens",
    )) and any(s in message for s in ("query", "document", "token", "input length"))


def _profile_lines(corpus: list[CorpusPaper], config) -> tuple[str, list[str], list[str]]:
    """Return the priority-ordered full and compact interest representations."""
    rated = has_active_ratings(corpus, config)
    if rated:
        ordered = corpus_by_priority(corpus, config)
        header = (
            "The following references describe the user's interests. "
            "A higher preference rating indicates stronger interest."
        )
    else:
        ordered = sorted(corpus, key=lambda x: x.added_date, reverse=True)
        header = ""

    full, compact = [], []
    for c in ordered:
        label = ""
        if rated:
            preference = f"{c.preference_rating}/5" if c.preference_rating is not None else "not rated"
            label = f"[Preference: {preference}] "
        title = f"{label}{c.title}"
        full.append(f"{title}: {c.abstract[:300]}")
        compact.append(title)
    return header, full, compact


def _bounded_interest_query(
    corpus: list[CorpusPaper], limit: int, config,
    measure: Callable[[str], int], clip: Callable[[str, int], str],
) -> str:
    """Keep the full profile if it fits, otherwise favor multiple titles.

    The embedding half of hybrid still sees the entire Zotero corpus. In the
    constrained cross-encoder query, prioritize reference diversity rather
    than spending the whole budget on the first reference's abstract.
    """
    header, full, compact = _profile_lines(corpus, config)
    if not full:
        raise ValueError("Cannot build a rerank query from an empty Zotero corpus")
    joined = "\n\n".join(([header] if header else []) + full)
    if clip(joined, limit) == joined:
        return joined

    # Use a shorter header when the request budget is tight, retaining the
    # per-reference ratings, and always leave room for actual interests.
    prefix = "Rated interests (5=highest):" if header else ""
    parts = [prefix] if prefix and measure(prefix + "\n\n" + compact[0]) <= limit else []
    added = 0
    for title in compact:
        trial = "\n\n".join(parts + [title])
        if clip(trial, limit) != trial:
            break
        parts.append(title)
        added += 1
    if not added:
        # An individually very long title must not make the query empty.
        return clip(compact[0], limit)

    # If all titles fit, spend any remaining space on abstract snippets in
    # priority order. Otherwise use as many complete titles as will fit.
    if added == len(compact):
        start = int(bool(parts and parts[0] == prefix))
        for i, line in enumerate(full):
            trial_parts = parts.copy()
            trial_parts[start + i] = line
            trial = "\n\n".join(trial_parts)
            if clip(trial, limit) == trial:
                parts = trial_parts
    return "\n\n".join(parts)


def _prepare_dashscope_request(
    candidates: list[Paper], corpus: list[CorpusPaper], cfg, config,
    *, conservative: bool = False,
) -> tuple[str, list[str]]:
    """Fit every document and a shared query into one bounded API request.

    The first attempt uses a token estimate with headroom. If the provider
    explicitly rejects length, the second uses UTF-8 byte counts (an even
    more conservative proxy for a byte-level tokenizer). Do not combine
    scores from separate successful rerank requests.
    """
    n = len(candidates)
    if not 0 < n <= _QWEN_MAX_DOCUMENTS:
        raise ValueError(f"DashScope qwen3-rerank requires 1–{_QWEN_MAX_DOCUMENTS} documents per request; got {n}")

    enc = tiktoken.encoding_for_model("gpt-4o")

    def measure(text: str) -> int:
        return len(text.encode("utf-8")) if conservative else len(enc.encode_ordinary(text))

    def clip(text: str, limit: int) -> str:
        # Safe UTF-8 prefix, without introducing replacement characters.
        byte_limit = min(limit, _QWEN_MAX_ITEM_BYTES) if conservative else _QWEN_MAX_ITEM_BYTES
        text = text.encode("utf-8")[:byte_limit].decode("utf-8", errors="ignore")
        if not conservative:
            tokens = enc.encode_ordinary(text)
            if len(tokens) > limit:
                text = enc.decode(tokens[:limit], errors="ignore")
                # Recount decoded text to account for token boundaries.
                while measure(text) > limit:
                    text = text[:-1]
        return text

    # Reserve room for the optional instruction as well, even though the
    # documented request formula only explicitly counts queries/documents.
    budget = _QWEN_REQUEST_BUDGET - n * measure(cfg.instruct or "")
    pair_budget = budget // n
    if pair_budget < 8:
        raise ValueError("Rerank instruction leaves insufficient input budget for the candidate set")
    docs = [clip(f"{c.title} {c.abstract}".strip(), _QWEN_ITEM_BUDGET) for c in candidates]
    lengths = [measure(doc) for doc in docs]
    query_limit = int(cfg.get("query_max_tokens") or 30000)
    # Small candidate sets can use a richer profile. Allocate at least about
    # one third of the per-pair budget to the query if tension is unavoidable,
    # while allowing full documents to leave more room for the query.
    query_limit = min(query_limit, _QWEN_ITEM_BUDGET, max(
        pair_budget // 3, (budget - sum(lengths)) // n,
    ))
    if query_limit < 1:
        raise ValueError("reranker.api_rerank.query_max_tokens must be positive")
    query = _bounded_interest_query(corpus, query_limit, config, measure, clip)
    query_units = measure(query)
    if not query.strip():
        raise ValueError("Rerank query is empty after applying the input budget")

    document_budget = budget - n * query_units
    if sum(lengths) > document_budget:
        # Water-fill document allowance: keep short documents intact, and
        # truncate only long ones to a common cap. Their order is unchanged.
        lo, hi = 1, _QWEN_ITEM_BUDGET
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if sum(min(size, mid) for size in lengths) <= document_budget:
                lo = mid
            else:
                hi = mid - 1
        docs = [clip(doc, lo) for doc in docs]
    if any(not doc.strip() for doc in docs):
        raise ValueError("Rerank document is empty after applying the input budget")
    total = n * query_units + sum(measure(doc) for doc in docs)
    if total > budget:
        raise ValueError("Rerank documents cannot fit within the request budget")
    logger.info(
        f"Qwen3 rerank request: {n} documents, query {query_units}, "
        f"total {total} {'UTF-8 bytes' if conservative else 'estimated tokens'}"
    )
    return query, docs


@register_reranker("api_rerank")
class ApiRerankReranker(BaseReranker):
    """Reranker that calls the Qwen3-Rerank API (OpenAI-compatible /reranks)."""

    def get_similarity_score(self, s1: list[str], s2: list[str]) -> np.ndarray:
        """Not used — this reranker overrides ``rerank()`` directly with a cross-encoder."""
        raise NotImplementedError(
            "ApiRerankReranker uses rerank(), not get_similarity_score()"
        )

    def compute_scores(
        self, candidates: list[Paper], corpus: list[CorpusPaper]
    ) -> np.ndarray:
        if not candidates:
            return np.array([], dtype=float)
        cfg = self.config.reranker.api_rerank

        client = OpenAI(
            api_key=cfg.key,
            base_url=f"{cfg.base_url.rstrip('/')}",
        )

        bounded = _is_dashscope_qwen(cfg)
        if bounded:
            query, documents = _prepare_dashscope_request(candidates, corpus, cfg, self.config)
        else:
            query_max_tokens = cfg.get("query_max_tokens") or 30000
            query = self._build_interest_query(corpus, query_max_tokens, self.config)
            documents = [c.title + " " + c.abstract for c in candidates]

        body: dict = {
            "model": cfg.model,
            "query": query,
            "documents": documents,
            "top_n": len(candidates),
        }
        if cfg.instruct:
            body["instruct"] = cfg.instruct

        try:
            response = client.post("/reranks", body=body, cast_to=object)
        except BadRequestError as exc:
            if not bounded or not _is_length_error(exc):
                raise
            logger.warning("Qwen3 rerank rejected input length; retrying once with a conservative byte budget")
            query, documents = _prepare_dashscope_request(
                candidates, corpus, cfg, self.config, conservative=True,
            )
            body = {**body, "query": query, "documents": documents}
            response = client.post("/reranks", body=body, cast_to=object)
        results = response["results"]

        # Build index → score map, preserving the original candidate order.
        score_map: dict[int, float] = {}
        for r in results:
            score_map[r["index"]] = r["relevance_score"]
        if bounded and set(score_map) != set(range(len(candidates))):
            raise ValueError("Qwen3 rerank did not return a score for every candidate")

        return np.array(
            [score_map.get(i, 0.0) * 10 for i in range(len(candidates))],
            dtype=float,
        )

    # ------------------------------------------------------------------
    # internal helpers
    # ------------------------------------------------------------------

    @staticmethod
    def _build_interest_query(
        corpus: list[CorpusPaper], max_tokens: int, config=None
    ) -> str:
        """Fuse the user's Zotero corpus into a representative query string.

        Rated corpora are ordered by combined rating/recency priority and
        annotated with their preference level. Unrated corpora retain the
        legacy newest-first representation.
        The query is capped at *max_tokens* to stay within model limits
        while carrying as much of the user's interest profile as possible.
        """
        enc = tiktoken.encoding_for_model("gpt-4o")
        header, full, _ = _profile_lines(corpus, config)
        lines = [header] if header else []
        tokens_used = len(enc.encode_ordinary(header)) + 1 if header else 0
        for line in full:
            line_tokens = len(enc.encode_ordinary(line)) + 1  # separator
            if tokens_used + line_tokens > max_tokens:
                break
            lines.append(line)
            tokens_used += line_tokens
        return "\n\n".join(lines)
