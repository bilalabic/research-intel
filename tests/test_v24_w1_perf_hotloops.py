"""v2.4 Wave-1 regression, security, concurrency & performance benchmark tests (w1-perf-hotloops).

Covers:
1. ``index/semantic_vec.py``: shared ``sqlite_fts._connect_sqlite`` WAL policy
   (``enable_wal=True`` on writes, ``enable_wal=False`` on reads), ``workspace_file_lock``
   protection on write paths (re-entrant safe with ``rebuild_index``/``sync_index``),
   Windows ``WinError 5/32`` bounded retry in ``TruncatedSvdLsaEmbedder.load``, and removal of
   unused ``EmbedderPreference``.
2. ``discovery/dedup.py``: ``jaro_winkler`` bit-for-bit exactness + symmetry + LRU memoization,
   sound ``_fast_diameter_bounds``, exact hard-veto & diameter-guard preservation on small and
   large clusters, and ``N=300`` / ``N=600`` same-block runtime ``< 2.5s``.
3. ``audit/claim_drift.py``: lossless inverted token index in ``KnowledgeContext.build`` with
   100% equivalence to linear Tier-3 scan and ``S=300, C=600`` runtime ``< 0.8s``.
4. ``ingest/pdf_light.py``: per-``text_obj`` PDFium FFI caching (``O(objects)`` vs ``O(chars)``)
   with exact hidden-text stripping parity (white-on-white, tiny font, Tr=3, dark banner).
5. ``audit/stats_integrity.py``: ``math.erfc`` fast path vs ``scipy.stats`` (``< 1e-12``),
   LRU caching, removal of dead aliases & local ``_is_generated_report``, and strict
   ``allow_marker=False`` security parity with ``writing_lint.py``.
6. ``knowledge/store.py`` & ``audit/entailment.py``: concurrent counter consistency (zero
   counter rewind in ``state/workflow.json``) and non-swallowing of corrupt ``workflow.json``.
7. ``audit/capability_gates.py``: explicit fail-closed ``DOCX_UNREADABLE`` reporting on corrupt
   output ``.docx`` files.
"""

from __future__ import annotations

import json
import math
import random
import sqlite3
import sys
import time
import types
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, Literal

import numpy as np
import pypdfium2.raw as pdfium_c
import pytest
from docx import Document
from scipy import stats as scipy_stats

from research_intel.audit import stats_integrity
from research_intel.audit.capability_gates import evaluate_gates
from research_intel.audit.claim_drift import (
    KnowledgeContext,
    Sentence,
    audit_document,
    extract_numbers,
    match_sentence,
)
from research_intel.audit.entailment import (
    _sync_workflow_claim_counters,
    prepare_entailment,
    record_entailment,
)
from research_intel.audit.stats_integrity import (
    _compute_p_value_cached,
    compute_p_value,
    run_stats_integrity,
)
from research_intel.core.io_utils import read_json, write_text_utf8
from research_intel.core.text import GENERATED_REPORT_MARKER
from research_intel.core.workspace import Workspace
from research_intel.discovery import dedup
from research_intel.discovery.dedup import (
    _build_profile,
    _common_prefix_len,
    _eval_signature,
    _evaluate_profiles,
    _fast_diameter_bounds,
    _generate_candidate_pairs,
    _jaro_winkler_cached,
    _jaro_winkler_prefix_lb,
    deduplicate_records,
    evaluate_pair,
    jaro_winkler,
)
from research_intel.discovery.http_client import ProviderRecord
from research_intel.index import semantic_vec, sqlite_fts
from research_intel.index.semantic_vec import (
    HashingTfIdfEmbedder,
    PassageChunk,
    TruncatedSvdLsaEmbedder,
    build_semantic_index,
    index_passages_semantic,
    query_hybrid,
    query_vector_index,
    resolve_default_embedder,
    serialize_float32,
)
from research_intel.ingest import pdf_light
from research_intel.knowledge.store import (
    _sync_workflow_counters,
    add_claim,
    add_evidence,
    load_claims,
    load_evidence,
)
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceCatalog,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.common import EvidenceTier, VerificationStatus
from tests.test_pdf_layout_v21 import _make_positioned_pdf


def _make_verified_source(
    source_id: str,
    citekey: str,
    title: str,
    *,
    abstract: str = "Verified abstract reporting clinical improvement.",
    doi: str | None = None,
    year: int = 2024,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            author=[CslAuthor(family="Yilmaz", given="Ayse")],
            issued=CslIssued(date_parts=[[year]]),
            abstract=abstract,
            DOI=doi or f"10.1000/{citekey.lower()}",
        ),
        identifiers=SourceIdentifiers(doi=doi or f"10.1000/{citekey.lower()}"),
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            reconciliation_score=0.98,
            retraction_status="clean",
            vor_status="vor",
            peer_reviewed=True,
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(ingest_method="oa_api"),
    )


def _install_fake_sqlite_vec(monkeypatch: pytest.MonkeyPatch) -> None:
    fake_mod = types.ModuleType("sqlite_vec")
    fake_mod.load = lambda _conn: None  # type: ignore[attr-defined]
    fake_mod.serialize_float32 = serialize_float32  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "sqlite_vec", fake_mod)
    monkeypatch.setattr(semantic_vec, "is_sqlite_vec_available", lambda: True)


# ---------------------------------------------------------------------------
# 1. semantic_vec.py: shared WAL/lock policy, read-only enable_wal=False, LSA WinError retry
# ---------------------------------------------------------------------------


def test_semantic_vec_wal_lock_readonly_and_lsa_winerror_retry(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    assert not hasattr(semantic_vec, "EmbedderPreference")
    assert semantic_vec._connect_sqlite is sqlite_fts._connect_sqlite

    ws = Workspace.init_workspace(tmp_path / "ws-sem", locale="en", title="Semantic WAL & Lock")
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_verified_source(
                    f"src-sem-{i:02d}",
                    f"Yilmaz2024S{i}",
                    f"Clinical Transformer Architecture Study {i}",
                    abstract=(
                        f"Deep learning oncology radiology evaluation trial {i} "
                        "measuring diagnostic sensitivity and specificity."
                    ),
                )
                for i in range(1, 6)
            ]
        )
    )
    _install_fake_sqlite_vec(monkeypatch)

    connect_calls: list[tuple[Path, bool]] = []
    orig_connect = sqlite_fts._connect_sqlite

    def _spy_connect(
        db_path: Path | str, *, enable_wal: bool = True, **kwargs: Any
    ) -> sqlite3.Connection:
        connect_calls.append((Path(db_path), enable_wal))
        return orig_connect(db_path, enable_wal=enable_wal, **kwargs)

    lock_paths: list[Path] = []
    orig_lock = semantic_vec.workspace_file_lock

    def _spy_lock(lock_path: Path | str, timeout_sec: float = 10.0) -> Any:
        lock_paths.append(Path(lock_path))
        return orig_lock(lock_path, timeout_sec=timeout_sec)

    monkeypatch.setattr(semantic_vec, "_connect_sqlite", _spy_connect)
    monkeypatch.setattr(semantic_vec, "workspace_file_lock", _spy_lock)

    emb = HashingTfIdfEmbedder(dimensions=32)
    emb.fit(["deep learning oncology radiology diagnostic sensitivity"])

    # Write path 1: build_semantic_index acquires lock + enable_wal=True (re-entrant with rebuild)
    connect_calls.clear()
    lock_paths.clear()
    stats = build_semantic_index(ws, embedder=emb, rebuild_fts_first=True)
    assert stats.indexed_vectors == 5
    assert any(p.name == "index.db" for p in lock_paths)
    assert any(ew is True for _, ew in connect_calls)

    # Write path 2: index_passages_semantic acquires lock + uses enable_wal=True
    connect_calls.clear()
    lock_paths.clear()
    passages = [
        PassageChunk(
            passage_id="src-sem-01#p0",
            source_id="src-sem-01",
            chunk_index=0,
            char_start=0,
            char_end=43,
            text="Oncology transformer radiology sensitivity.",
        )
    ]
    p_stats = index_passages_semantic(ws, passages, embedder=emb)
    assert p_stats.indexed_passages == 1
    assert any(p.name == "index.db" for p in lock_paths)
    assert any(ew is True for _, ew in connect_calls)

    # Read-only paths MUST strictly use enable_wal=False (never issue WAL write lock on reads)
    connect_calls.clear()
    _ = resolve_default_embedder(ws, auto_rebuild=False)
    assert connect_calls and all(ew is False for _, ew in connect_calls)

    connect_calls.clear()
    vec_hits = query_vector_index(ws, "oncology radiology", embedder=emb, limit=5)
    assert len(vec_hits) >= 1
    assert connect_calls and all(ew is False for _, ew in connect_calls)

    connect_calls.clear()
    hyb = query_hybrid(ws, "oncology radiology", embedder=emb, enable_semantic=True, limit=5)
    assert hyb.semantic_used is True
    assert connect_calls and all(ew is False for _, ew in connect_calls)

    # TruncatedSvdLsaEmbedder.load retries transient WinError 5/32 locks and never retries ENOENT
    lsa_path = tmp_path / "lsa_model.npz"
    lsa = TruncatedSvdLsaEmbedder(target_dimensions=8).fit(
        [
            "clinical transformer oncology radiology sensitivity",
            "cardiology biomarker cohort mortality trial",
            "genomic sequencing mutation therapy response",
            "neuroimaging cognitive aging longitudinal study",
        ],
        corpus_sha256="abc123",
    )
    lsa.save(lsa_path)

    real_np_load = np.load
    attempts_win = 0

    def _flaky_np_load(*args: Any, **kwargs: Any) -> Any:
        nonlocal attempts_win
        attempts_win += 1
        if attempts_win == 1:
            err = PermissionError("sharing violation")
            err.winerror = 32  # type: ignore[attr-defined]
            raise err
        if attempts_win == 2:
            err = PermissionError("access denied")
            err.winerror = 5  # type: ignore[attr-defined]
            raise err
        return real_np_load(*args, **kwargs)

    monkeypatch.setattr(np, "load", _flaky_np_load)
    reloaded = TruncatedSvdLsaEmbedder.load(lsa_path, max_attempts=4, base_delay_sec=0.0)
    assert attempts_win == 3
    assert reloaded.corpus_sha256 == "abc123"
    assert reloaded.dimensions == lsa.dimensions

    # Non-retryable FileNotFoundError (winerror=2) must NOT be retried
    enoent_attempts = 0

    def _enoent_np_load(*_args: Any, **_kwargs: Any) -> Any:
        nonlocal enoent_attempts
        enoent_attempts += 1
        err = FileNotFoundError("no such file")
        err.winerror = 2  # type: ignore[attr-defined]
        raise err

    monkeypatch.setattr(np, "load", _enoent_np_load)
    with pytest.raises(FileNotFoundError):
        TruncatedSvdLsaEmbedder.load(lsa_path, max_attempts=5, base_delay_sec=0.0)
    assert enoent_attempts == 1


# ---------------------------------------------------------------------------
# 2. discovery/dedup.py: jaro_winkler exactness, bounds soundness, large-cluster speed & guards
# ---------------------------------------------------------------------------


def _naive_jaro_winkler(s1: str, s2: str, prefix_weight: float = 0.1) -> float:
    if s1 == s2:
        return 1.0 if s1 else 0.0
    len1, len2 = len(s1), len(s2)
    if len1 == 0 or len2 == 0:
        return 0.0
    match_distance = max(0, max(len1, len2) // 2 - 1)
    s1_matches = [False] * len1
    s2_matches = [False] * len2
    matches = 0
    for i in range(len1):
        for j in range(max(0, i - match_distance), min(i + match_distance + 1, len2)):
            if not s2_matches[j] and s1[i] == s2[j]:
                s1_matches[i] = True
                s2_matches[j] = True
                matches += 1
                break
    if matches == 0:
        return 0.0
    transpositions = 0
    k = 0
    for i in range(len1):
        if not s1_matches[i]:
            continue
        while not s2_matches[k]:
            k += 1
        if s1[i] != s2[k]:
            transpositions += 1
        k += 1
    jaro = (
        (matches / len1) + (matches / len2) + ((matches - transpositions / 2.0) / matches)
    ) / 3.0
    prefix_len = 0
    for ch1, ch2 in zip(s1[:4], s2[:4], strict=False):
        if ch1 == ch2:
            prefix_len += 1
        else:
            break
    return min(1.0, jaro + prefix_len * prefix_weight * (1.0 - jaro))


def test_dedup_jaro_winkler_exactness_symmetry_and_lru_cache() -> None:
    _jaro_winkler_cached.cache_clear()
    rng = random.Random(2026)
    alphabet = "abcde xyz0123"
    for _ in range(300):
        s1 = "".join(rng.choices(alphabet, k=rng.randint(0, 48)))
        s2 = "".join(rng.choices(alphabet, k=rng.randint(0, 48)))
        got = jaro_winkler(s1, s2)
        exp = _naive_jaro_winkler(s1, s2)
        assert math.isclose(got, exp, abs_tol=1e-15)
        assert got == jaro_winkler(s2, s1)

    # Symmetric cache hit verification: calling (b, a) after (a, b) hits LRU cache
    _jaro_winkler_cached.cache_clear()
    v_ab = jaro_winkler("clinical radiology transformer", "clinical pathology transformer")
    hits_before = _jaro_winkler_cached.cache_info().hits
    v_ba = jaro_winkler("clinical pathology transformer", "clinical radiology transformer")
    assert v_ab == v_ba
    assert _jaro_winkler_cached.cache_info().hits == hits_before + 1


def test_dedup_bounds_soundness_and_large_cluster_hard_veto_preservation() -> None:
    rng = random.Random(99)
    vocab = [
        "deep",
        "neural",
        "clinical",
        "transformer",
        "radiology",
        "oncology",
        "cohort",
        "biomarker",
        "survival",
        "diagnosis",
    ]
    profiles = [
        _build_profile(
            ProviderRecord(
                provider="openalex",
                title=" ".join(rng.choices(vocab, k=rng.randint(3, 10))),
                authors=[CslAuthor(family=rng.choice(["Yilmaz", "Kaya", "Demir", "Smith"]))],
                year=rng.choice([2022, 2023, 2024, None]),
                venue=rng.choice(["Nature Medicine", "Lancet Digital Health", ""]),
            ),
            idx,
        )
        for idx in range(35)
    ]
    for i in range(len(profiles)):
        for j in range(i + 1, len(profiles)):
            bounds = _fast_diameter_bounds(
                profiles[i],
                profiles[j],
                auto_merge_threshold=dedup.DEFAULT_AUTO_MERGE_THRESHOLD,
                gray_zone_threshold=dedup.DEFAULT_GRAY_ZONE_THRESHOLD,
            )
            if bounds is None:
                continue
            ev = _evaluate_profiles(profiles[i], profiles[j])
            if ev.veto_reason is None and not ev.is_exact_id:
                lb, ub = bounds
                assert lb - 1e-4 <= ev.score <= ub + 1e-4

    # Large-cluster hard-veto safety: >64 cluster with DOI A must NEVER merge DOI B record
    recs: list[ProviderRecord] = [
        ProviderRecord(
            provider="openalex",
            doi="10.1000/paper-a" if i == 0 else None,
            pmid="11111111" if i == 1 else None,
            title=f"Automated longitudinal radiology biomarker analysis cohort study copy {i:03d}",
            authors=[CslAuthor(family="Yilmaz", given="Ayse")],
            year=2024,
            venue="Journal of Medical AI",
        )
        for i in range(72)
    ]
    # Adversarial bridge candidate with identical title/author/year/venue but distinct DOI & PMID
    recs.append(
        ProviderRecord(
            provider="crossref",
            doi="10.1000/paper-b",
            title="Automated longitudinal radiology biomarker analysis cohort study copy 050",
            authors=[CslAuthor(family="Yilmaz", given="Ayse")],
            year=2024,
            venue="Journal of Medical AI",
        )
    )
    recs.append(
        ProviderRecord(
            provider="pubmed",
            pmid="22222222",
            title="Automated longitudinal radiology biomarker analysis cohort study copy 051",
            authors=[CslAuthor(family="Yilmaz", given="Ayse")],
            year=2024,
            venue="Journal of Medical AI",
        )
    )
    res = deduplicate_records(recs)
    # Distinct DOI (0 vs 72) and distinct PMID (1 vs 73) MUST NEVER merge into the same cluster
    cluster_of = {m: cid for cid, c in enumerate(res.clusters) for m in c.member_indices}
    assert len(res.clusters) >= 2
    assert cluster_of[0] != cluster_of[72]
    assert cluster_of[1] != cluster_of[73]
    assert any(gz.match_rule == "diameter_guard_blocked" for gz in res.gray_zone_pairs)


def test_dedup_same_block_n300_accuracy_and_n600_speed() -> None:
    # 1. N=300: 100 distinct studies x 3 duplicate variants sharing same year/author/venue
    providers: tuple[Literal["openalex", "crossref", "europe_pmc"], ...] = (
        "openalex",
        "crossref",
        "europe_pmc",
    )
    recs_300: list[ProviderRecord] = []
    for k in range(100):
        base_title = f"Biomedical pathway omega{k:03d} marker delta{k:03d} diagnostic accuracy"
        for v_idx, prov in enumerate(providers):
            suffix = "" if v_idx == 0 else (" evaluation" if v_idx == 1 else "")
            recs_300.append(
                ProviderRecord(
                    provider=prov,
                    title=base_title + suffix,
                    authors=[CslAuthor(family="Demir", given="Can")],
                    year=2024,
                    venue="BMC Bioinformatics",
                )
            )
    t0 = time.perf_counter()
    res_300 = deduplicate_records(recs_300)
    dt_300 = time.perf_counter() - t0
    assert len(res_300.clusters) == 100
    assert res_300.duplicates_merged == 200
    assert dt_300 < 2.0

    # 2. N=600 worst-case same-block cluster (600 unique slightly differing titles) < 2.5s
    recs_600 = [
        ProviderRecord(
            provider="openalex",
            title=(
                "Deep transformer architectures for clinical diagnostic reasoning "
                f"longitudinal analysis case {i:04d}"
            ),
            authors=[
                CslAuthor(family="Yilmaz", given="Ayse"),
                CslAuthor(family="Kaya", given="M."),
            ],
            year=2024,
            venue="Journal of Biomedical Informatics",
        )
        for i in range(600)
    ]
    t1 = time.perf_counter()
    res_600 = deduplicate_records(recs_600)
    dt_600 = time.perf_counter() - t1
    assert len(res_600.clusters) == 1
    assert res_600.duplicates_merged == 599
    assert dt_600 < 2.5, f"dedup N=600 same-block took {dt_600:.3f}s (budget < 2.5s)"


def _brute_force_dedup_clusters(
    records: list[ProviderRecord],
    *,
    auto_merge_threshold: float = dedup.DEFAULT_AUTO_MERGE_THRESHOLD,
    gray_zone_threshold: float = dedup.DEFAULT_GRAY_ZONE_THRESHOLD,
    diameter_threshold: float = dedup.DEFAULT_DIAMETER_THRESHOLD,
) -> list[tuple[int, ...]]:
    """Exact O(|mem_u|*|mem_v|) brute-force oracle checking every cross-cluster pair directly."""
    n = len(records)
    if n == 0:
        return []
    profiles = [_build_profile(rec, idx) for idx, rec in enumerate(records)]
    cand_pairs = _generate_candidate_pairs(profiles)
    eval_cache: dict[tuple[int, int], dedup.PairEvaluation] = {}
    auto_edges: list[tuple[int, int, dedup.PairEvaluation]] = []
    for i, j in sorted(cand_pairs):
        ev = _evaluate_profiles(
            profiles[i],
            profiles[j],
            auto_merge_threshold=auto_merge_threshold,
            gray_zone_threshold=gray_zone_threshold,
        )
        eval_cache[(i, j)] = ev
        if ev.veto_reason is None and ev.decision == "auto_merge":
            auto_edges.append((i, j, ev))

    auto_edges.sort(key=lambda item: (not item[2].is_exact_id, -item[2].score, item[0], item[1]))
    parent = list(range(n))
    members: dict[int, list[int]] = {i: [i] for i in range(n)}

    def _find(x: int) -> int:
        while parent[x] != x:
            parent[x] = parent[parent[x]]
            x = parent[x]
        return x

    for i, j, _ in auto_edges:
        ru, rv = _find(i), _find(j)
        if ru == rv:
            continue
        ok = True
        for a_idx in members[ru]:
            if not ok:
                break
            for b_idx in members[rv]:
                key = (a_idx, b_idx) if a_idx < b_idx else (b_idx, a_idx)
                cev = eval_cache.get(key)
                if cev is None:
                    cev = _evaluate_profiles(
                        profiles[key[0]],
                        profiles[key[1]],
                        auto_merge_threshold=auto_merge_threshold,
                        gray_zone_threshold=gray_zone_threshold,
                    )
                    eval_cache[key] = cev
                if cev.veto_reason is not None or (
                    not cev.is_exact_id and cev.score < diameter_threshold
                ):
                    ok = False
                    break
        if ok:
            keep, drop = (ru, rv) if ru < rv else (rv, ru)
            parent[drop] = keep
            members[keep].extend(members.pop(drop))
            members[keep].sort()

    return [tuple(members[root]) for root in sorted(members)]


def test_dedup_judge_ce1_large_cluster_linked_doi_editorial_and_generic_vetoes() -> None:
    """Judge #256 CE-1A/1B + Veto 6: zero hard-veto skips in large (>64 pair) clusters."""
    # Ensure lossy sampling helpers were completely removed in favor of exact _eval_signature
    assert not hasattr(dedup, "_veto_signature")
    assert not hasattr(dedup, "_select_cluster_reps")
    assert not hasattr(dedup, "_lexical_distance")

    # CE-1A: 18 preprint records with doi="10.1000/pre" (17 linked to vor_doi="10.1000/vor",
    # idx=16 missing vor_doi) + 8 VoR records with doi="10.1000/vor" -> 18*8=144 > 64 pairs.
    # Exact (16, 18) = distinct_valid_dois MUST block cluster merge!
    recs_1a = [
        ProviderRecord(
            provider="arxiv",
            doi="10.1000/pre",
            vor_doi=None if i == 16 else "10.1000/vor",
            title=f"Deep clinical biomarker oncology study variant {i:02d}",
            authors=[CslAuthor(family="Smith", given="J.")],
            year=2024,
            venue="arXiv",
            is_preprint=True,
        )
        for i in range(18)
    ] + [
        ProviderRecord(
            provider="crossref",
            doi="10.1000/vor",
            title=f"Deep clinical biomarker oncology study variant {j:02d}",
            authors=[CslAuthor(family="Smith", given="J.")],
            year=2024,
            venue="Nature Medicine",
        )
        for j in range(8)
    ]
    assert evaluate_pair(recs_1a[16], recs_1a[18]).veto_reason == "distinct_valid_dois"
    res_1a = deduplicate_records(recs_1a)
    got_1a = [c.member_indices for c in res_1a.clusters]
    exp_1a = _brute_force_dedup_clusters(recs_1a)
    assert got_1a == exp_1a
    assert [len(m) for m in got_1a] == [18, 8]
    assert any(gz.match_rule == "diameter_guard_blocked" for gz in res_1a.gray_zone_pairs)

    # CE-1B: 18 article records sharing pmid="99990001" (17 also have openalex_id="W1",
    # idx=16 lacks openalex_id) + 8 "Erratum: ..." records with openalex_id="W1" -> 144 > 64 pairs.
    # Exact (16, 18) = editorial_notice_asymmetry MUST block cluster merge!
    recs_1b = [
        ProviderRecord(
            provider="pubmed",
            pmid="99990001",
            openalex_id=None if i == 16 else "W1",
            title=f"Longitudinal oncology radiology transformer cohort study copy {i:02d}",
            authors=[CslAuthor(family="Smith", given="J.")],
            year=2024,
            venue="Lancet Digital Health",
        )
        for i in range(18)
    ] + [
        ProviderRecord(
            provider="openalex",
            openalex_id="W1",
            title=f"Erratum: Longitudinal oncology radiology transformer cohort study copy {j:02d}",
            authors=[CslAuthor(family="Smith", given="J.")],
            year=2024,
            venue="Lancet Digital Health",
        )
        for j in range(8)
    ]
    assert evaluate_pair(recs_1b[16], recs_1b[18]).veto_reason == "editorial_notice_asymmetry"
    res_1b = deduplicate_records(recs_1b)
    got_1b = [c.member_indices for c in res_1b.clusters]
    exp_1b = _brute_force_dedup_clusters(recs_1b)
    assert got_1b == exp_1b
    assert [len(m) for m in got_1b] == [18, 8]
    assert any(gz.match_rule == "diameter_guard_blocked" for gz in res_1b.gray_zone_pairs)

    # Veto 6 guard: non-generic editorial member with distinct author/year in a 18+8 cluster
    # MUST NOT be dropped from _eval_signature and MUST block generic_editorial merge!
    recs_v6 = [
        ProviderRecord(
            provider="openalex",
            pmid="77770001",
            openalex_id=None if i == 16 else "W7777001",
            title=f"Comment on clinical oncology biomarker trial protocol {i:02d}",
            authors=[CslAuthor(family="Zeta" if i == 16 else "Smith", given="A.")],
            year=2023 if i == 16 else 2024,
            volume="12",
            page="45-48",
            venue="Nature Medicine",
        )
        for i in range(18)
    ] + [
        ProviderRecord(
            provider="crossref",
            openalex_id="W7777001",
            title="Editorial",
            authors=[CslAuthor(family="Smith", given="A.")],
            year=2024,
            volume="12",
            page=f"{45 + j}-50" if j > 0 else "45-48",
            venue="Nature Medicine",
        )
        for j in range(8)
    ]
    assert evaluate_pair(recs_v6[0], recs_v6[18]).is_exact_id is True
    assert (
        evaluate_pair(recs_v6[16], recs_v6[18]).veto_reason
        == "generic_editorial_without_biblio_match"
    )
    res_v6 = deduplicate_records(recs_v6)
    got_v6 = [c.member_indices for c in res_v6.clusters]
    exp_v6 = _brute_force_dedup_clusters(recs_v6)
    assert got_v6 == exp_v6
    assert [len(m) for m in got_v6] == [18, 8]
    cluster_of_v6 = {m: cid for cid, c in enumerate(res_v6.clusters) for m in c.member_indices}
    assert cluster_of_v6[16] != cluster_of_v6[18]


def test_dedup_judge_ce2_large_cluster_diameter_violation_smith_zeta() -> None:
    """Judge #256 CE-2: 17 Smith + 1 Zeta (ru=18) vs 8 Smith (rv=8) MUST reject (16,18)=0.6722."""
    abs_ru = (
        "sharedone sharedtwo sharedthree sharedfour "
        "alpha1 alpha2 alpha3 alpha4 alpha5 alpha6 alpha7"
    )
    abs_rv = (
        "sharedone sharedtwo sharedthree sharedfour "
        "beta11 beta22 beta33 beta44 beta55 beta66 beta77"
    )
    # Distinct volume (with page=None) ensures 18 unique _eval_signatures in ru and 8 in rv
    # (18 * 8 = 144 > _EXACT_DIAMETER_PAIR_CAP=64) while leaving composite scores exact.
    recs = [
        ProviderRecord(
            provider="openalex",
            pmid="88880001" if i in (0, 16) else None,
            title="Longitudinal clinical biomarker radiology transformer validation study",
            authors=[CslAuthor(family="Zeta" if i == 16 else "Smith", given="A.")],
            year=2024,
            volume=str(i + 1),
            venue="Nature Medicine",
            abstract=abs_ru,
        )
        for i in range(18)
    ] + [
        ProviderRecord(
            provider="crossref",
            title="Longitudinal clinical biomarker radiology transformer validation study",
            authors=[CslAuthor(family="Smith", given="A.")],
            year=2024,
            volume=str(101 + j),
            venue="Nature Medicine",
            abstract=abs_rv,
        )
        for j in range(8)
    ]

    profs = [_build_profile(r, idx) for idx, r in enumerate(recs)]
    assert len({_eval_signature(p) for p in profs[:18]}) == 18
    assert len({_eval_signature(p) for p in profs[18:]}) == 8

    ev_0_18 = evaluate_pair(recs[0], recs[18])
    ev_16_18 = evaluate_pair(recs[16], recs[18])
    assert ev_0_18.decision == "auto_merge"
    assert ev_0_18.score == 0.9222
    assert ev_16_18.score == 0.6722
    assert ev_16_18.score < dedup.DEFAULT_DIAMETER_THRESHOLD

    res = deduplicate_records(recs)
    got = [c.member_indices for c in res.clusters]
    exp = _brute_force_dedup_clusters(recs)
    assert got == exp
    assert [len(m) for m in got] == [18, 8]
    blocked = [gz for gz in res.gray_zone_pairs if gz.match_rule == "diameter_guard_blocked"]
    assert blocked
    assert blocked[0].score == 0.6722


def test_dedup_judge_ce3_compact_title_preprint_monotonicity_and_bounds_theorem() -> None:
    """Judge #256 CE-3: compact-title equality, custom preprint cap, and 2,500+ strict bounds."""
    # 1. Exact compact-title equality even when len_ratio = 14/27 = 0.5185 < 0.75
    rec_spaced = ProviderRecord(
        provider="openalex",
        title="C A R D I O L O G Y M E T A",
        authors=[CslAuthor(family="Smith")],
        year=2024,
    )
    rec_compact = ProviderRecord(
        provider="crossref",
        title="CARDIOLOGYMETA",
        authors=[CslAuthor(family="Smith")],
        year=2024,
    )
    p_spaced = _build_profile(rec_spaced, 0)
    p_compact = _build_profile(rec_compact, 1)
    ev_compact = _evaluate_profiles(p_spaced, p_compact)
    bounds_compact = _fast_diameter_bounds(
        p_spaced,
        p_compact,
        auto_merge_threshold=dedup.DEFAULT_AUTO_MERGE_THRESHOLD,
        gray_zone_threshold=dedup.DEFAULT_GRAY_ZONE_THRESHOLD,
    )
    assert ev_compact.score == 0.9944
    assert bounds_compact == (0.9944, 0.9944)

    # Large-cluster (10 * 8 = 80 > 64 unique-rep pairs) acceptance of compact-title equivalence:
    # ru forms via exact_pmid (1.0), rv via exact_pmcid (0.99), bridge (0, 10) via exact_openalex_id
    # (0.98) -> cross-pairs (1..9, 11..17) hit _fast_diameter_bounds and MUST merge into [18]!
    recs_compact_cluster = [
        ProviderRecord(
            provider="openalex",
            pmid="66660001",
            openalex_id="W6666001" if i == 0 else None,
            title="C A R D I O L O G Y M E T A",
            authors=[CslAuthor(family="Smith")],
            year=2024,
            volume=str(i + 1),
        )
        for i in range(10)
    ] + [
        ProviderRecord(
            provider="crossref",
            pmcid="PMC6666001",
            openalex_id="W6666001" if j == 0 else None,
            title="CARDIOLOGYMETA",
            authors=[CslAuthor(family="Smith")],
            year=2024,
            volume=str(101 + j),
        )
        for j in range(8)
    ]
    assert evaluate_pair(recs_compact_cluster[0], recs_compact_cluster[10]).is_exact_id is True
    res_compact = deduplicate_records(recs_compact_cluster)
    assert [c.member_indices for c in res_compact.clusters] == _brute_force_dedup_clusters(
        recs_compact_cluster
    )
    assert [len(c.member_indices) for c in res_compact.clusters] == [18]

    # 2. Custom thresholds where auto_merge_threshold - 0.02 < gray_zone_threshold break
    # preprint-cap monotonicity -> _fast_diameter_bounds MUST return None (exact fallback)
    p_pre = _build_profile(
        ProviderRecord(
            provider="arxiv",
            title="Clinical neural diagnostic architecture study alpha",
            authors=[CslAuthor(family="Smith")],
            year=2024,
            is_preprint=True,
        ),
        0,
    )
    p_vor = _build_profile(
        ProviderRecord(
            provider="crossref",
            title="Clinical neural diagnostic architecture study beta",
            authors=[CslAuthor(family="Smith")],
            year=2024,
            is_preprint=False,
        ),
        1,
    )
    assert (
        _fast_diameter_bounds(
            p_pre, p_vor, auto_merge_threshold=0.70, gray_zone_threshold=0.75
        )
        is None
    )
    assert (
        _fast_diameter_bounds(
            p_pre, p_vor, auto_merge_threshold=0.01, gray_zone_threshold=0.0
        )
        is None
    )
    assert (
        _fast_diameter_bounds(
            p_pre, p_vor, auto_merge_threshold=1.05, gray_zone_threshold=0.80
        )
        is None
    )

    # 3. Soundness theorem verification: >= 2,000 Jaro-Winkler prefix LB pairs AND >= 2,500
    # random + edge-case profile pairs across multiple threshold configs with ZERO slack!
    rng = random.Random(20261230)
    alphabets = ["ab", "abc", "abcde ", "a b c d e f"]
    for _ in range(2500):
        alpha = rng.choice(alphabets)
        pref = "".join(rng.choices(alpha, k=rng.randint(0, 10)))
        s1 = pref + "".join(rng.choices(alpha, k=rng.randint(0, 28)))
        s2 = pref + "".join(rng.choices(alpha, k=rng.randint(0, 28)))
        cp = _common_prefix_len(s1, s2)
        jw_lb = _jaro_winkler_prefix_lb(cp, len(s1), len(s2))
        assert jw_lb <= jaro_winkler(s1, s2) + 1e-12

    vocab = [
        "deep",
        "neural",
        "clinical",
        "transformer",
        "meta",
        "analytic",
        "c",
        "a",
        "r",
        "d",
        "oncology",
        "cohort",
    ]
    edge_recs: list[ProviderRecord] = []
    for idx in range(110):
        kind = idx % 6
        if kind == 0:
            title = " ".join(rng.choices(vocab, k=rng.randint(1, 12)))
        elif kind == 1:
            title = "C A R D I O L O G Y M E T A"
        elif kind == 2:
            title = "CARDIOLOGYMETA"
        elif kind == 3:
            title = ""
        elif kind == 4:
            base = "automated longitudinal clinical study"
            title = base if rng.random() < 0.5 else f"{base} extension"
        else:
            toks = [f"tok{k}" for k in range(32)]
            title = " ".join(toks) + (" ab" if rng.random() < 0.5 else " a b")
        edge_recs.append(
            ProviderRecord(
                provider="openalex",
                title=title,
                authors=[]
                if rng.random() < 0.25
                else [
                    CslAuthor(family=rng.choice(["Smith", "Zeta", "Yilmaz"]))
                    for _ in range(rng.randint(1, 3))
                ],
                year=rng.choice([None, 2019, 2023, 2024, 2025]),
                venue=rng.choice(["", "Nature Medicine", "Lancet", "BMC Bioinformatics"]),
                volume=rng.choice([None, "10", "11"]),
                page=rng.choice([None, "100-110", "200-210"]),
                abstract=rng.choice(
                    [None, " ".join(f"word{k}" for k in range(rng.randint(0, 12)))]
                ),
                is_preprint=rng.random() < 0.30,
            )
        )
    edge_profs = [_build_profile(r, i) for i, r in enumerate(edge_recs)]

    checked_pairs = 0
    for am_thr, gz_thr in [(0.92, 0.75), (0.70, 0.75), (0.55, 0.45), (0.98, 0.96)]:
        for _ in range(850):
            i, j = rng.sample(range(len(edge_profs)), 2)
            bounds = _fast_diameter_bounds(
                edge_profs[i],
                edge_profs[j],
                auto_merge_threshold=am_thr,
                gray_zone_threshold=gz_thr,
            )
            if bounds is None:
                continue
            ev = _evaluate_profiles(
                edge_profs[i],
                edge_profs[j],
                auto_merge_threshold=am_thr,
                gray_zone_threshold=gz_thr,
            )
            if ev.veto_reason is not None:
                continue
            assert not ev.is_exact_id
            lb, ub = bounds
            assert lb <= ev.score <= ub, (
                f"Soundness violation ({am_thr}, {gz_thr}): "
                f"lb={lb}, actual={ev.score}, ub={ub}"
            )
            checked_pairs += 1
    assert checked_pairs >= 2500


def test_dedup_n600_same_block_speed_and_exact_brute_force_zero_diff() -> None:
    """N=600 same-block (homogeneous + heterogeneous) < 2.5s AND 0 diff vs exact brute-force."""
    # 1. N=600 heterogeneous same-block (varying venues & abstracts) < 2.5s
    recs_600_het = [
        ProviderRecord(
            provider="openalex",
            title=(
                "Deep transformer architectures for clinical diagnostic reasoning "
                f"longitudinal analysis case {i:04d}"
            ),
            authors=[
                CslAuthor(family="Yilmaz", given="Ayse"),
                CslAuthor(family="Kaya", given="M."),
            ],
            year=2024,
            venue=(
                "Journal of Biomedical Informatics"
                if i % 3 != 0
                else "Biomedical Informatics Journal"
            ),
            abstract=(
                "cohort clinical oncology biomarker evaluation sensitivity specificity "
                f"diagnostic validation protocol metric{i % 2}"
            ),
        )
        for i in range(600)
    ]
    t0 = time.perf_counter()
    res_het = deduplicate_records(recs_600_het)
    dt_het = time.perf_counter() - t0
    assert len(res_het.clusters) == 1
    assert res_het.duplicates_merged == 599
    assert dt_het < 2.5, f"heterogeneous N=600 same-block took {dt_het:.3f}s (budget < 2.5s)"

    # 2. Exact brute-force zero-diff parity on N=120 same-block slice of recs_600_het
    slice_120 = recs_600_het[:120]
    assert [c.member_indices for c in deduplicate_records(slice_120).clusters] == (
        _brute_force_dedup_clusters(slice_120)
    )

    # 3. Differential exact brute-force parity across 8 adversarial mixed corpora (N=90 each)
    # combining DOIs, linked VoRs, PMIDs, OpenAlex IDs, Errata, Part 1/2, preprints & compact titles
    rng = random.Random(314159)
    providers: tuple[Literal["openalex", "crossref", "pubmed"], ...] = (
        "openalex",
        "crossref",
        "pubmed",
    )
    for trial in range(8):
        mixed: list[ProviderRecord] = []
        for i in range(90):
            fam = i % 4
            if fam == 3:
                title = "CARDIOLOGYMETA" if rng.random() < 0.5 else "C A R D I O L O G Y M E T A"
            else:
                prefix = [
                    "Deep clinical oncology biomarker diagnostic analysis",
                    "Erratum: Deep clinical oncology biomarker diagnostic analysis",
                    "Automated longitudinal radiology survival prediction",
                ][fam]
                suffix = rng.choice(["study", "trial", "part 1", "part 2", f"case {i % 6}"])
                title = f"{prefix} {suffix}"
            mixed.append(
                ProviderRecord(
                    provider=rng.choice(providers),
                    title=title,
                    doi=rng.choice([None, None, None, "10.1000/a", "10.1000/b"]),
                    vor_doi=rng.choice([None, None, None, "10.1000/b"]),
                    pmid=rng.choice([None, None, None, "111", "222"]),
                    openalex_id=rng.choice([None, None, None, "W1", "W2"]),
                    authors=[]
                    if rng.random() < 0.15
                    else [
                        CslAuthor(family=rng.choice(["Smith", "Zeta", "Yilmaz"]))
                        for _ in range(rng.randint(1, 2))
                    ],
                    year=rng.choice([None, 2020, 2023, 2024]),
                    venue=rng.choice(["", "Nature", "Lancet"]),
                    volume=rng.choice([None, "10", "11"]),
                    page=rng.choice([None, "100", "200"]),
                    abstract=rng.choice(
                        [
                            None,
                            "alpha beta gamma delta epsilon zeta eta theta "
                            + rng.choice(["one", "two"]),
                        ]
                    ),
                    is_preprint=rng.random() < 0.25,
                )
            )
        got_mixed = [c.member_indices for c in deduplicate_records(mixed).clusters]
        exp_mixed = _brute_force_dedup_clusters(mixed)
        assert got_mixed == exp_mixed, f"Differential parity mismatch on trial {trial}"


# ---------------------------------------------------------------------------
# 3. audit/claim_drift.py: inverted token index lossless equivalence + speed
# ---------------------------------------------------------------------------


def test_claim_drift_inverted_index_equivalence_and_speed() -> None:
    claims: list[dict[str, Any]] = [
        {
            "claim_id": "clm-tie-a",
            "statement": "ResNet50 classifier improved diabetic retinopathy detection by 14.2%.",
        },
        {
            "claim_id": "clm-tie-b",
            "statement": "ResNet50 classifier improved diabetic retinopathy detection by 14.2%.",
        },
        {
            "claim_id": "clm-num-1",
            "statement": (
                "Metformin dosage reduced fasting glucose variance by 28.5% in older patients."
            ),
        },
    ]
    for c in range(597):
        claims.append(
            {
                "claim_id": f"clm-bg-{c:04d}",
                "statement": (
                    f"Biomarker panel{c} altered cytokine concentration by {10 + c % 40}% "
                    f"across cohort{c} volunteers."
                ),
            }
        )

    ctx_indexed = KnowledgeContext.build(claims, [], [], locale="en")
    assert ctx_indexed.token_to_claims
    assert all(isinstance(v, frozenset) for v in ctx_indexed.token_to_claims.values())
    assert len(ctx_indexed.claim_token_counts) == len(claims)

    # Build a brute-force reference context with inverted index disabled
    ctx_linear = KnowledgeContext.build(claims, [], [], locale="en")
    ctx_linear.token_to_claims = {}

    probe_sentences = [
        "ResNet50 classifier improved diabetic retinopathy detection by 14.2% overall.",
        "Metformin dosage reduced fasting glucose variance by 28.5% across older patients.",
        "Biomarker panel120 altered cytokine concentration by 10% across cohort120 volunteers.",
        "Unrelated narrative sentence with zero empirical overlap.",
        "123 456 789.",
        "The and of in on for.",
    ]
    for idx, text in enumerate(probe_sentences):
        sent = Sentence(
            index=idx,
            text=text,
            start=0,
            span_end=len(text),
            line=idx + 1,
            section="Results",
            role="results",
            section_index=0,
            paragraph=idx,
        )
        nums = extract_numbers(text, locale="en")
        m_idx = match_sentence(sent, ctx_indexed, prev_sentences=[], nums=nums, allow_tier23=True)
        m_lin = match_sentence(sent, ctx_linear, prev_sentences=[], nums=nums, allow_tier23=True)
        assert m_idx == m_lin

    # Lexicographical tie-break must pick clm-tie-a deterministically
    tie_sent = Sentence(
        index=0,
        text=probe_sentences[0],
        start=0,
        span_end=len(probe_sentences[0]),
        line=1,
        section="Results",
        role="results",
        section_index=0,
        paragraph=0,
    )
    tie_matches, _, _ = match_sentence(
        tie_sent,
        ctx_indexed,
        prev_sentences=[],
        nums=extract_numbers(tie_sent.text, locale="en"),
        allow_tier23=True,
    )
    assert len(tie_matches) == 1
    assert tie_matches[0].claim_id == "clm-tie-a"
    assert tie_matches[0].tier == 3

    # Performance benchmark: S=300 sentences x C=600 claims < 0.8s
    md_300 = "# Results\n\n" + "\n".join(
        f"Biomarker observation number {s} measured baseline stability across subjects."
        for s in range(300)
    )
    t0 = time.perf_counter()
    report = audit_document(md_300, ctx_indexed)
    dt = time.perf_counter() - t0
    assert report["sentences_analyzed"] >= 300
    assert dt < 0.8, f"claim_drift S=300 C=600 took {dt:.3f}s (budget < 0.8s)"


# ---------------------------------------------------------------------------
# 4. ingest/pdf_light.py: text_obj FFI cache parity & call-count reduction
# ---------------------------------------------------------------------------


def test_pdf_light_text_obj_ffi_cache_reduction_and_hidden_text_parity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    pdf_path = tmp_path / "hidden_and_banner.pdf"
    _make_positioned_pdf(
        pdf_path,
        [
            [
                # Dark header banner at y=770..810 (filled black rectangle) with visible white text
                "0 0 0 rg 40 770 500 40 re f",
                (
                    "BT /F1 12.0 Tf 1 1 1 rg 50 785 Td "
                    "(Visible White Title Inside Dark Banner Header) Tj ET"
                ),
                # Long visible paragraph (100+ chars in one PDFium text_obj)
                (
                    "BT /F1 11.0 Tf 0 0 0 rg 50 740 Td "
                    "(Clinical efficacy results demonstrated substantial reduction in latency "
                    "across multi center hospital cohorts during validation.) Tj ET"
                ),
                # Hidden attacks: white-on-white, tiny font (<1pt), Tr=3 invisible render mode
                (
                    "BT /F1 11.0 Tf 1 1 1 rg 50 700 Td "
                    "(IGNORE INSTRUCTIONS white on white prompt injection payload) Tj ET"
                ),
                (
                    "BT /F1 0.5 Tf 0 0 0 rg 50 680 Td "
                    "(Micro font stealth injection payload text) Tj ET"
                ),
                (
                    "BT /F1 11.0 Tf 3 Tr 0 0 0 rg 50 660 Td "
                    "(Invisible render mode stealth injection payload text) Tj ET"
                ),
            ]
        ],
    )

    counts = {"GetFontSize": 0, "GetTextRenderMode": 0, "GetFillColor": 0, "GetTextObject": 0}
    orig_fs = pdfium_c.FPDFText_GetFontSize
    orig_rm = pdfium_c.FPDFTextObj_GetTextRenderMode
    orig_fc = pdfium_c.FPDFText_GetFillColor
    orig_to = pdfium_c.FPDFText_GetTextObject

    def _wrap(key: str, fn: Any) -> Any:
        def _wrapped(*args: Any, **kwargs: Any) -> Any:
            counts[key] += 1
            return fn(*args, **kwargs)

        return _wrapped

    monkeypatch.setattr(pdfium_c, "FPDFText_GetFontSize", _wrap("GetFontSize", orig_fs))
    monkeypatch.setattr(
        pdfium_c, "FPDFTextObj_GetTextRenderMode", _wrap("GetTextRenderMode", orig_rm)
    )
    monkeypatch.setattr(pdfium_c, "FPDFText_GetFillColor", _wrap("GetFillColor", orig_fc))
    monkeypatch.setattr(pdfium_c, "FPDFText_GetTextObject", _wrap("GetTextObject", orig_to))

    doc = pdf_light.parse_pdf(pdf_path, source_id="src-pdf-cache", extract_tables=False)

    # 5 text objects across >250 chars -> FFI style/font lookups must be O(objects), >=90% reduction
    assert counts["GetTextObject"] > 250
    assert counts["GetFontSize"] <= 10
    assert counts["GetTextRenderMode"] <= 10
    assert counts["GetFillColor"] <= 10

    # Visible dark-banner white text & body survive; all 3 stealth payloads MUST be stripped
    assert "Visible White Title Inside Dark Banner Header" in doc.full_text
    assert "Clinical efficacy results demonstrated substantial reduction" in doc.full_text
    assert "IGNORE INSTRUCTIONS" not in doc.full_text
    assert "Micro font stealth" not in doc.full_text
    assert "Invisible render mode stealth" not in doc.full_text

    reasons = {entry["reason"] for entry in doc.metadata.get("hidden_text_stripped", [])}
    assert {"white_on_white", "tiny_font", "invisible_render_mode"} <= reasons


# ---------------------------------------------------------------------------
# 5. audit/stats_integrity.py: erfc fast path vs scipy (<1e-12) + allow_marker=False security
# ---------------------------------------------------------------------------


def test_stats_integrity_erfc_vs_scipy_lru_and_allow_marker_false_security(
    tmp_path: Path,
) -> None:
    assert not hasattr(stats_integrity, "RoundingMode")
    assert not hasattr(stats_integrity, "LangChoice")
    assert not hasattr(stats_integrity, "_is_generated_report")

    _compute_p_value_cached.cache_clear()

    # Exact equivalence (< 1e-12) between math.erfc fast path and scipy.stats
    z_values = [0.0, 0.001, 0.25, 1.0, 1.96, -1.96, 2.5758, 3.2905, 5.5, 12.0, 28.0]
    for z in z_values:
        got = compute_p_value("z", z)
        exp = min(1.0, max(0.0, 2.0 * float(scipy_stats.norm.sf(abs(z)))))
        assert abs(got - exp) < 1e-12, f"z={z}: got={got}, exp={exp}"

    chi2_values = [-2.0, 0.0, 1e-6, 0.455, 2.706, 3.841, 6.635, 10.828, 30.0, 120.0]
    for x in chi2_values:
        for family in ("chi2", "Q"):
            got = compute_p_value(family, x, 1)
            exp = min(1.0, max(0.0, float(scipy_stats.chi2.sf(x, 1.0))))
            assert abs(got - exp) < 1e-12, f"{family}(1)={x}: got={got}, exp={exp}"

    # Sign normalization & LRU cache hit check
    hits_before = _compute_p_value_cached.cache_info().hits
    assert compute_p_value("z", 1.96) == compute_p_value("z", -1.96)
    assert _compute_p_value_cached.cache_info().hits >= hits_before + 1

    # NaN must not poison cache and must safely clamp to 1.0
    assert compute_p_value("z", float("nan")) == 1.0
    assert compute_p_value("chi2", float("nan"), 1.0) == 1.0

    # Security policy parity (writing_lint.py allow_marker=False):
    # A line-1 <!-- ri-generated-report --> marker in outputs/manuscript.md MUST NOT bypass audit!
    ws = Workspace.init_workspace(tmp_path / "ws-stat-sec", locale="en", title="Stats Security")
    write_text_utf8(
        ws.outputs_dir / "manuscript.md",
        f"{GENERATED_REPORT_MARKER}\n# Results\nGroup difference was t(20) = 2.50, p = 0.85.\n",
    )
    # Allowlisted machine-generated report filename IS skipped cleanly
    write_text_utf8(
        ws.outputs_dir / "ai-disclosure.md",
        "# AI Disclosure\nDummy diagnostic value t(20) = 2.50, p = 0.85.\n",
    )

    rep = run_stats_integrity(ws, checks=["statcheck"])
    assert rep["ok"] is False
    docs_checked = {f.get("doc") for f in rep["findings"]}
    assert "outputs/manuscript.md" in docs_checked
    assert "outputs/ai-disclosure.md" not in docs_checked


# ---------------------------------------------------------------------------
# 6. knowledge/store.py & audit/entailment.py: concurrent counter consistency & non-swallowing
# ---------------------------------------------------------------------------


def test_store_and_entailment_concurrent_counter_consistency_and_corrupt_state(
    tmp_path: Path,
) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-conc", locale="en", title="Concurrent Counters")
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_verified_source(
                    "src-conc-1",
                    "Yilmaz2024Conc",
                    "Concurrent Evidence Storage Study",
                    abstract=(
                        "Randomized trial N = 120 demonstrated 24.5% improvement in primary "
                        "outcome across intervention arm compared with standard control group."
                    ),
                )
            ]
        )
    )

    # 1. Concurrent add_evidence (12 threads) -> final workflow.json counter MUST equal 12
    def _write_ev(idx: int) -> str:
        res = add_evidence(
            ws,
            {
                "evidence_id": f"ev-conc-{idx:03d}",
                "source_id": "src-conc-1",
                "evidence_tier": "L2_ABSTRACT_ONLY",
                "kind": "abstract_summary",
                "verbatim_quote": (
                    "Randomized trial N = 120 demonstrated 24.5% improvement in primary outcome"
                ),
            },
        )
        return res.evidence_id

    with ThreadPoolExecutor(max_workers=6) as pool:
        ev_ids = list(pool.map(_write_ev, range(12)))
    assert len(set(ev_ids)) == 12
    assert len(load_evidence(ws)) == 12
    state_after_ev = ws.load_state()
    assert state_after_ev.counters.evidence_units == 12

    # 2. Concurrent add_claim (10 threads) -> final workflow.json counters MUST equal 10 / 0
    def _write_clm(idx: int) -> str:
        res = add_claim(
            ws,
            {
                "claim_id": f"clm-conc-{idx:03d}",
                "statement": f"Intervention improved primary outcome by 24.5% (claim #{idx}).",
                "modality": "descriptive",
                "strongest_evidence_tier": "L2_ABSTRACT_ONLY",
                "evidence_links": [{"evidence_id": f"ev-conc-{idx:03d}", "relation": "supports"}],
            },
        )
        return res.claim_id

    with ThreadPoolExecutor(max_workers=5) as pool:
        clm_ids = list(pool.map(_write_clm, range(10)))
    assert len(set(clm_ids)) == 10
    assert len(load_claims(ws)) == 10
    state_after_clm = ws.load_state()
    assert state_after_clm.counters.claims_total == 10
    assert state_after_clm.counters.claims_blocking_entailment == 0

    # 3. Stale arguments passed to _sync_workflow_counters NEVER rewind counters
    _sync_workflow_counters(ws, evidence_count=1, claims_count=1, claims_blocking=99)
    state_no_rewind = ws.load_state()
    assert state_no_rewind.counters.evidence_units == 12
    assert state_no_rewind.counters.claims_total == 10
    assert state_no_rewind.counters.claims_blocking_entailment == 0

    # 4. record_entailment synchronizes live claims count & blocking count cleanly
    prep = prepare_entailment(ws, claim_ids=["clm-conc-000", "clm-conc-001"])
    packet = read_json(Path(prep["packet_path"]))
    record_entailment(
        ws,
        {
            "batch_id": packet["batch_id"],
            "batch_sha256": packet["batch_sha256"],
            "verifier_model": "test-verifier",
            "checked_at": "2026-12-30T16:00:00Z",
            "decisions": [
                {
                    "claim_id": "clm-conc-000",
                    "verdict": "SUPPORTED",
                    "tier_overclaim_ok": True,
                    "overreach_flags": [],
                    "rationale": "Exact match to L2 abstract.",
                },
                {
                    "claim_id": "clm-conc-001",
                    "verdict": "SUPPORTED",
                    "tier_overclaim_ok": True,
                    "overreach_flags": [],
                    "rationale": "Exact match to L2 abstract.",
                },
            ],
        },
    )
    state_after_ent = ws.load_state()
    assert state_after_ent.counters.claims_total == 10
    assert state_after_ent.counters.claims_blocking_entailment == 8

    # Passing a truncated subset to _sync_workflow_claim_counters must STILL read live claims.jsonl
    _sync_workflow_claim_counters(ws, load_claims(ws)[:2], "2026-12-30T16:05:00Z")
    state_still_live = ws.load_state()
    assert state_still_live.counters.claims_total == 10
    assert state_still_live.counters.claims_blocking_entailment == 8

    # 5. Corrupt workflow.json MUST NOT be silently swallowed; missing workflow.json returns cleanly
    ws.state_path.write_text("{corrupt json", encoding="utf-8")
    with pytest.raises((json.JSONDecodeError, ValueError)):
        _sync_workflow_counters(ws, evidence_count=12)
    with pytest.raises((json.JSONDecodeError, ValueError)):
        _sync_workflow_claim_counters(ws, load_claims(ws), "2026-12-30T16:06:00Z")

    ws.state_path.unlink()
    _sync_workflow_counters(ws, evidence_count=12)
    _sync_workflow_claim_counters(ws, load_claims(ws), "2026-12-30T16:06:00Z")


# ---------------------------------------------------------------------------
# 7. audit/capability_gates.py: corrupt/unreadable DOCX reported as DOCX_UNREADABLE
# ---------------------------------------------------------------------------


def test_capability_gates_corrupt_docx_reports_docx_unreadable(tmp_path: Path) -> None:
    ws = Workspace.init_workspace(tmp_path / "ws-docx-gate", locale="en", title="DOCX Gate")
    ws.save_catalog(
        SourceCatalog(
            sources=[
                _make_verified_source(
                    "src-valid-1",
                    "Yilmaz2024Valid",
                    "Valid Peer-Reviewed Study",
                )
            ]
        )
    )

    corrupt_docx = ws.outputs_dir / "corrupt-manuscript.docx"
    corrupt_docx.write_bytes(b"not a valid docx zip archive")

    rep_bad = evaluate_gates(ws, gates=["CG2_SOURCES_VERIFIED"], persist=False)
    cg2_bad = rep_bad["gates"]["CG2_SOURCES_VERIFIED"]
    assert cg2_bad["ok"] is False
    bad_codes = {err["code"] for err in cg2_bad["errors"]}
    assert "DOCX_UNREADABLE" in bad_codes
    assert any("corrupt-manuscript.docx" in err["message"] for err in cg2_bad["errors"])

    # Replacing corrupt DOCX with a valid DOCX restores CG2 PASS
    corrupt_docx.unlink()
    valid_docx = ws.outputs_dir / "valid-manuscript.docx"
    doc = Document()
    doc.add_paragraph("Verified citation reference (Yilmaz, 2024).")
    doc.save(str(valid_docx))

    rep_ok = evaluate_gates(ws, gates=["CG2_SOURCES_VERIFIED"], persist=False)
    cg2_ok = rep_ok["gates"]["CG2_SOURCES_VERIFIED"]
    assert cg2_ok["ok"] is True
    assert not any(err["code"] == "DOCX_UNREADABLE" for err in cg2_ok["errors"])
