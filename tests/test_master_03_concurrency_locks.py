"""Master Test Suite 03 (Category C7): Concurrency, Locking & Race Isolation.

100% deterministic offline verification of:
1. 8-thread concurrent provenance hash-chain appending & verification (``core/provenance.py``).
2. 8-thread concurrent store locking across ``sources/catalog.json``, ``knowledge/evidence.jsonl``,
   ``knowledge/claims.jsonl``, and ``sources/screening.jsonl`` under ``workspace_file_lock``.
3. 6-thread concurrent ``cli.app.main`` ``ContextVar`` stdout/stderr & parser isolation.
4. SQLite FTS5 WAL concurrent reader queries during incremental ``sync_index`` and atomic
   ``rebuild_index(force=True)`` (``index/sqlite_fts.py``).
5. 6-thread concurrent HTTP cache read/write/304 ETag revalidation & ``evict_cache()``
   (``discovery/http_client.py`` via ``httpx.MockTransport`` — zero live network calls).
"""

from __future__ import annotations

import contextlib
import io
import json
import sqlite3
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

from research_intel.audit.screening import (
    ScreeningBlockedError,
    init_rubric,
    load_screening_records,
    prepare_screening,
    record_screening,
)
from research_intel.cli import app as cli_app
from research_intel.core.io_utils import read_text_utf8, workspace_file_lock
from research_intel.core.provenance import (
    load_events,
    record_event,
    record_events_batch,
    verify_provenance_chain,
)
from research_intel.core.workspace import Workspace
from research_intel.discovery.http_client import (
    AcademicHttpClient,
    cache_key_for_url,
    canonical_cache_url,
)
from research_intel.index.sqlite_fts import (
    index_db_path,
    index_status,
    query_fts,
    rebuild_index,
    sync_index,
)
from research_intel.knowledge.store import (
    DuplicateRecordError,
    add_claim,
    add_evidence,
    load_claims,
    load_evidence,
)
from research_intel.schemas.catalog import (
    CslItem,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.claims import ClaimRecord, EvidenceLink
from research_intel.schemas.common import EvidenceTier, ExitCode, VerificationStatus
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan


def _make_verified_source(
    source_id: str,
    citekey: str,
    title: str,
    abstract: str,
    doi: str,
) -> SourceRecord:
    return SourceRecord(
        source_id=source_id,
        citekey=citekey,
        csl=CslItem(
            id=citekey,
            type="article-journal",
            title=title,
            abstract=abstract,
        ),
        identifiers=SourceIdentifiers(doi=doi),
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
        ),
    )


def _make_l2_evidence(evidence_id: str, source_id: str, quote: str) -> EvidenceUnit:
    return EvidenceUnit(
        evidence_id=evidence_id,
        source_id=source_id,
        kind="finding",
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        verbatim_quote=quote,
        anchor=SourceSpan(parser_engine="api_abstract", anchor_status="abstract_matched"),
        anchor_verified=False,
    )


def _make_l2_claim(claim_id: str, evidence_id: str, statement: str) -> ClaimRecord:
    return ClaimRecord(
        claim_id=claim_id,
        statement=statement,
        modality="descriptive",
        strongest_evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        scope_caveats=["Abstract-only L2 scope caveat."],
        evidence_links=[EvidenceLink(evidence_id=evidence_id, relation="supports")],
    )


class _ThreadLocalStream:
    """Thread-keyed stream router installed on sys.stdout/stderr for concurrency isolation tests."""

    def __init__(self, fallback: Any) -> None:
        self._fallback = fallback
        self._buffers: dict[int, io.StringIO] = {}
        self._lock = threading.Lock()

    def register(self) -> io.StringIO:
        buf = io.StringIO()
        with self._lock:
            self._buffers[threading.get_ident()] = buf
        return buf

    def unregister(self) -> None:
        with self._lock:
            self._buffers.pop(threading.get_ident(), None)

    def _target(self) -> Any:
        buf = self._buffers.get(threading.get_ident())
        return buf if buf is not None else self._fallback

    def write(self, data: str) -> int:
        return int(self._target().write(data))

    def writelines(self, lines: Any) -> None:
        self._target().writelines(lines)

    def flush(self) -> None:
        self._target().flush()

    @property
    def encoding(self) -> str:
        return "utf-8"


# ---------------------------------------------------------------------------
# 1. 8-Thread Concurrent Provenance Hash-Chain (core/provenance.py)
# ---------------------------------------------------------------------------


def test_c7_01_eight_thread_concurrent_provenance_hash_chain(tmp_path: Path) -> None:
    """8 threads x 10 events = 80 chained events with zero torn lines and unbroken SHA-256 chain."""
    ws = Workspace.init_workspace(tmp_path / "ws-prov", locale="en", title="Provenance Chain WS")
    barrier = threading.Barrier(8)

    def _worker(tid: int) -> list[str]:
        barrier.wait()
        emitted: list[str] = []
        # 6 single record_event calls + 2 two-event record_events_batch calls = 10 events/thread
        for idx in range(6):
            ev = record_event(
                ws,
                activity_type="source_verify",
                tool_name=f"ri verify worker-{tid}",
                used_entity_ids=[f"src-t{tid}-{idx:02d}"],
                summary_note=f"Thread {tid} single event {idx}",
            )
            emitted.append(ev.prov_id)
        for batch_idx in range(2):
            batch = record_events_batch(
                ws,
                [
                    {
                        "activity_type": "api_discovery",
                        "tool_name": f"ri discover batch-{tid}",
                        "summary_note": f"Thread {tid} batch {batch_idx} item a",
                    },
                    {
                        "activity_type": "export_artifact",
                        "tool_name": f"ri export batch-{tid}",
                        "summary_note": f"Thread {tid} batch {batch_idx} item b",
                    },
                ],
            )
            emitted.extend(e.prov_id for e in batch)
        return emitted

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [pool.submit(_worker, tid) for tid in range(8)]
        all_ids = [pid for fut in futs for pid in fut.result()]

    assert len(all_ids) == 80
    assert len(set(all_ids)) == 80

    raw_lines = [ln for ln in read_text_utf8(ws.provenance_path).splitlines() if ln.strip()]
    assert len(raw_lines) == 80
    for line_no, raw in enumerate(raw_lines, start=1):
        parsed = json.loads(raw)
        assert isinstance(parsed, dict), f"Line {line_no} is not a JSON object"
        assert parsed.get("chain_prev_sha256"), f"Missing chain_prev_sha256 at line {line_no}"
        assert parsed.get("chain_event_sha256"), f"Missing chain_event_sha256 at line {line_no}"

    events = load_events(ws)
    assert len(events) == 80
    assert {e.prov_id for e in events} == set(all_ids)

    chain_report = verify_provenance_chain(ws)
    assert chain_report["ok"] is True, f"Chain verification failed: {chain_report['errors']}"
    assert chain_report["exit_code"] == int(ExitCode.OK)
    assert chain_report["events_total"] == 80
    assert chain_report["chained_events"] == 80
    assert chain_report["legacy_unchained_events"] == 0
    assert chain_report["errors"] == []

    # Tampering with chain_prev_sha256 link after concurrent append MUST fail closed with
    # PROVENANCE_CHAIN_BROKEN_LINK (closing mutation M03).
    tampered_lines = list(raw_lines)
    mid_idx = 39  # 1-based line 40
    mid_obj = json.loads(tampered_lines[mid_idx])
    orig_prev = mid_obj["chain_prev_sha256"]
    mid_obj["chain_prev_sha256"] = ("0" if orig_prev.startswith("f") else "f") * 64
    tampered_lines[mid_idx] = json.dumps(mid_obj, ensure_ascii=False, separators=(",", ":"))
    ws.provenance_path.write_text("\n".join(tampered_lines) + "\n", encoding="utf-8")

    tampered_report = verify_provenance_chain(ws)
    assert tampered_report["ok"] is False
    assert tampered_report["exit_code"] == int(ExitCode.GATE_BLOCKED)
    broken_links = [
        e for e in tampered_report["errors"] if e["code"] == "PROVENANCE_CHAIN_BROKEN_LINK"
    ]
    assert len(broken_links) >= 1
    assert broken_links[0]["line"] == mid_idx + 1

    # Deleting a middle record leaves every surviving event self-hash valid; ONLY the
    # chain_prev_sha256 link check catches the deletion with PROVENANCE_CHAIN_BROKEN_LINK.
    deleted_lines = raw_lines[:20] + raw_lines[21:]
    ws.provenance_path.write_text("\n".join(deleted_lines) + "\n", encoding="utf-8")
    deleted_report = verify_provenance_chain(ws)
    assert deleted_report["ok"] is False
    assert deleted_report["exit_code"] == int(ExitCode.GATE_BLOCKED)
    assert {e["code"] for e in deleted_report["errors"]} == {"PROVENANCE_CHAIN_BROKEN_LINK"}


def test_c7_01b_provenance_chain_stays_intact_across_record_event_and_knowledge_store(
    tmp_path: Path,
) -> None:
    """Mixing record_event() with add_evidence()/add_claim() MUST preserve an unbroken hash chain.

    Catches any bypass where knowledge/store.py appends unchained rows after chained events
    (which causes verify_provenance_chain / `ri check all` to fail closed with Exit 4).
    """
    ws = Workspace.init_workspace(tmp_path / "ws-mixed-prov", locale="en", title="Mixed Chain WS")
    src = _make_verified_source(
        "src-mix-0001",
        "Mix2026a",
        "Reproducible Provenance Study",
        "Hash chaining detects retroactive provenance tampering across all stores.",
        "10.1000/mix.2026.1",
    )
    with ws.update_catalog() as cat:
        cat.upsert(src)

    record_event(ws, activity_type="source_verify", tool_name="ri verify source")
    add_evidence(
        ws,
        _make_l2_evidence(
            "ev-mix-000001",
            "src-mix-0001",
            "Hash chaining detects retroactive provenance tampering across all stores.",
        ),
    )
    add_claim(
        ws,
        _make_l2_claim(
            "clm-mix-000001",
            "ev-mix-000001",
            "Deterministic hash chains remain valid after adding evidence and claims.",
        ),
    )
    record_event(ws, activity_type="export_artifact", tool_name="ri export bib")

    chain_report = verify_provenance_chain(ws)
    assert chain_report["ok"] is True, f"Broken provenance chain: {chain_report['errors']}"
    assert chain_report["exit_code"] == int(ExitCode.OK)
    assert chain_report["events_total"] == 4
    assert chain_report["chained_events"] == 4
    assert chain_report["errors"] == []


# ---------------------------------------------------------------------------
# 2. Concurrent Store Locking (catalog, evidence, claims, screening)
# ---------------------------------------------------------------------------


def test_c7_02_eight_thread_concurrent_store_locking_zero_lost_writes(tmp_path: Path) -> None:
    """8 threads concurrently mutate catalog, evidence, claims, and screening with 0 lost writes."""
    ws = Workspace.init_workspace(tmp_path / "ws-store", locale="en", title="Store Lock WS")

    # Seed 12 verified sources and 6 pre-seeded evidence records so claim threads can link safely.
    with ws.update_catalog() as cat:
        for idx in range(12):
            cat.upsert(
                _make_verified_source(
                    source_id=f"src-seed-{idx:04d}",
                    citekey=f"Seed{idx:04d}a",
                    title=f"Concurrent Store Study {idx}",
                    abstract=f"Empirical finding summary number {idx} from peer-reviewed study.",
                    doi=f"10.1000/store.{idx}",
                )
            )
    for idx in range(6):
        add_evidence(
            ws,
            _make_l2_evidence(
                evidence_id=f"ev-preseed-{idx:04d}",
                source_id=f"src-seed-{idx:04d}",
                quote=f"Empirical finding summary number {idx} from peer-reviewed study.",
            ),
        )

    init_rubric(
        ws,
        {
            "rubric_id": "concurrent-prisma-rubric",
            "framework": "PICO",
            "research_question": "Does file locking prevent lost concurrent screening writes?",
            "criteria": [
                {
                    "criterion_id": "pop-1",
                    "element": "Population",
                    "include": "Peer-reviewed empirical studies",
                    "exclude": "Editorials",
                }
            ],
        },
    )
    pkt_a = prepare_screening(ws, stage="title_abstract", slot="a")
    pkt_b = prepare_screening(ws, stage="title_abstract", slot="b")

    barrier = threading.Barrier(8)
    errors: list[tuple[str, int, str, str]] = []

    def _catalog_worker(tid: int) -> None:
        try:
            barrier.wait()
            for j in range(6):
                sid = f"src-dyn-t{tid}-{j:02d}"
                ck = f"Dyn{tid}{j:02d}a"
                with ws.update_catalog() as cat:
                    cat.upsert(
                        _make_verified_source(
                            source_id=sid,
                            citekey=ck,
                            title=f"Dynamic Source {tid}-{j}",
                            abstract=f"Dynamic abstract {tid}-{j}.",
                            doi=f"10.1000/dyn.{tid}.{j}",
                        )
                    )
        except Exception as exc:  # noqa: BLE001
            errors.append(("catalog", tid, type(exc).__name__, str(exc)))

    def _evidence_worker(tid: int) -> None:
        try:
            barrier.wait()
            for j in range(6):
                add_evidence(
                    ws,
                    _make_l2_evidence(
                        evidence_id=f"ev-dyn-t{tid}-{j:02d}",
                        source_id=f"src-seed-{j:04d}",
                        quote=f"Concurrent evidence quote from worker {tid} index {j}.",
                    ),
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(("evidence", tid, type(exc).__name__, str(exc)))

    def _claim_worker(tid: int) -> None:
        try:
            barrier.wait()
            for j in range(6):
                add_claim(
                    ws,
                    _make_l2_claim(
                        claim_id=f"clm-dyn-t{tid}-{j:02d}",
                        evidence_id=f"ev-preseed-{j:04d}",
                        statement=f"Concurrent claim statement emitted by thread {tid} index {j}.",
                    ),
                )
        except Exception as exc:  # noqa: BLE001
            errors.append(("claim", tid, type(exc).__name__, str(exc)))

    def _screening_worker(slot: str, packet: dict[str, Any]) -> None:
        try:
            barrier.wait()
            record_screening(
                ws,
                {
                    "batch_id": packet["batch_id"],
                    "slot": slot,
                    "batch_sha256": packet["batch_sha256"],
                    "screener_id": f"reviewer-{slot}",
                    "screener_kind": "human",
                    "votes": [
                        {"source_id": sid, "decision": "include"}
                        for sid in packet["source_ids"]
                    ],
                },
            )
        except Exception as exc:  # noqa: BLE001
            errors.append(("screening", 0 if slot == "a" else 1, type(exc).__name__, str(exc)))

    with ThreadPoolExecutor(max_workers=8) as pool:
        futs = [
            pool.submit(_catalog_worker, 0),
            pool.submit(_catalog_worker, 1),
            pool.submit(_evidence_worker, 2),
            pool.submit(_evidence_worker, 3),
            pool.submit(_claim_worker, 4),
            pool.submit(_claim_worker, 5),
            pool.submit(_screening_worker, "a", pkt_a),
            pool.submit(_screening_worker, "b", pkt_b),
        ]
        for fut in futs:
            fut.result()

    assert errors == [], f"Unexpected concurrency errors: {errors}"

    # Verify zero JSONDecodeError / corruption and zero lost writes across every persisted store.
    catalog_raw = json.loads(read_text_utf8(ws.catalog_path))
    assert isinstance(catalog_raw, dict)
    catalog = ws.load_catalog()
    assert len(catalog.sources) == 12 + 12  # 12 seed + 2*6 dynamic

    evidence_lines = [ln for ln in read_text_utf8(ws.evidence_path).splitlines() if ln.strip()]
    assert len(evidence_lines) == 6 + 12
    for ln in evidence_lines:
        assert isinstance(json.loads(ln), dict)
    assert len(load_evidence(ws)) == 18

    claim_lines = [ln for ln in read_text_utf8(ws.claims_path).splitlines() if ln.strip()]
    assert len(claim_lines) == 12
    for ln in claim_lines:
        assert isinstance(json.loads(ln), dict)
    assert len(load_claims(ws)) == 12

    screening_path = ws.sources_dir / "screening.jsonl"
    screening_lines = [ln for ln in read_text_utf8(screening_path).splitlines() if ln.strip()]
    assert len(screening_lines) == 12 * 2
    for ln in screening_lines:
        assert isinstance(json.loads(ln), dict)
    assert len(load_screening_records(ws)) == 24

    # Workflow state JSON must remain cleanly parseable after concurrent counter syncs.
    state = ws.load_state()
    assert state.workspace_id == ws.load_config().workspace_id


def test_c7_02b_workspace_file_lock_exclusion_reentrancy_and_race_guards(tmp_path: Path) -> None:
    """Verify mutual exclusion, timeout, same-thread re-entrancy, and duplicate-insert races."""
    lock_target = tmp_path / "shared.json"

    # 1. Same-thread re-entrancy does not deadlock
    with workspace_file_lock(lock_target, timeout_sec=1.0):
        with workspace_file_lock(lock_target, timeout_sec=1.0):
            lock_target.write_text("reentrant-ok\n", encoding="utf-8")

    # 2. Cross-thread mutual exclusion & deterministic timeout when held
    held_evt = threading.Event()
    release_evt = threading.Event()

    def _holder() -> None:
        with workspace_file_lock(lock_target, timeout_sec=2.0):
            held_evt.set()
            release_evt.wait(timeout=2.0)

    t = threading.Thread(target=_holder)
    t.start()
    try:
        assert held_evt.wait(timeout=2.0)
        with pytest.raises(TimeoutError):
            with workspace_file_lock(lock_target, timeout_sec=0.05):
                pass
    finally:
        release_evt.set()
        t.join(timeout=2.0)

    # 3. 6-thread race inserting the exact same evidence_id -> exactly 1 winner, 5 duplicates
    ws = Workspace.init_workspace(tmp_path / "ws-race", locale="en", title="Race Guard WS")
    with ws.update_catalog() as cat:
        cat.upsert(
            _make_verified_source(
                "src-race-0001",
                "Race2026a",
                "Race Title",
                "Race abstract quote.",
                "10.1000/race.1",
            )
        )
    barrier_ev = threading.Barrier(6)

    def _race_evidence(_tid: int) -> str:
        barrier_ev.wait()
        try:
            add_evidence(ws, _make_l2_evidence("ev-race-unique1", "src-race-0001", "Race quote."))
            return "created"
        except DuplicateRecordError:
            return "duplicate"

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes_ev = [fut.result() for fut in [pool.submit(_race_evidence, i) for i in range(6)]]
    assert outcomes_ev.count("created") == 1
    assert outcomes_ev.count("duplicate") == 5
    assert len(load_evidence(ws)) == 1

    # 4. 4-thread race on identical screening (batch_id, slot="a") -> 1 winner, 3 blocked
    init_rubric(
        ws,
        {
            "rubric_id": "race-rubric",
            "framework": "PICO",
            "research_question": "Does slot lock prevent duplicate concurrent commits?",
            "criteria": [
                {"criterion_id": "c1", "element": "P", "include": "Studies", "exclude": "None"}
            ],
        },
    )
    pkt = prepare_screening(ws, stage="title_abstract", slot="a")
    barrier_scr = threading.Barrier(4)

    def _race_screen(tid: int) -> str:
        barrier_scr.wait()
        try:
            record_screening(
                ws,
                {
                    "batch_id": pkt["batch_id"],
                    "slot": "a",
                    "batch_sha256": pkt["batch_sha256"],
                    "screener_id": f"screener-a-{tid}",
                    "screener_kind": "human",
                    "votes": [{"source_id": "src-race-0001", "decision": "include"}],
                },
            )
            return "committed"
        except ScreeningBlockedError as exc:
            assert exc.code == "SLOT_ALREADY_COMMITTED"
            return "blocked"

    with ThreadPoolExecutor(max_workers=4) as pool:
        outcomes_scr = [fut.result() for fut in [pool.submit(_race_screen, i) for i in range(4)]]
    assert outcomes_scr.count("committed") == 1
    assert outcomes_scr.count("blocked") == 3
    assert len(load_screening_records(ws)) == 1


# ---------------------------------------------------------------------------
# 3. Concurrent cli.app.main ContextVar Isolation (6 Threads)
# ---------------------------------------------------------------------------


def test_c7_03_six_thread_cli_main_contextvar_stdout_stderr_isolation(tmp_path: Path) -> None:
    """6 threads invoke cli.app.main simultaneously with zero cross-thread stdout/stderr bleed."""
    workspaces = [
        Workspace.init_workspace(
            tmp_path / f"ws-cli-{i}",
            workspace_id=f"cli-thread-ws-{i}",
            locale="en",
            title=f"CLI Thread Workspace {i}",
        )
        for i in range(6)
    ]

    tl_out = _ThreadLocalStream(sys.stdout)
    tl_err = _ThreadLocalStream(sys.stderr)
    orig_out, orig_err = sys.stdout, sys.stderr
    sys.stdout = tl_out  # type: ignore[assignment]
    sys.stderr = tl_err  # type: ignore[assignment]

    barrier = threading.Barrier(6)

    def _cli_worker(tid: int) -> list[tuple[str, int]]:
        out_buf = tl_out.register()
        err_buf = tl_err.register()
        seen: list[tuple[str, int]] = []
        try:
            barrier.wait()
            ws_root = str(workspaces[tid].root)
            expected_ws_id = f"cli-thread-ws-{tid}"
            for step in range(4):
                out_buf.truncate(0)
                out_buf.seek(0)
                err_buf.truncate(0)
                err_buf.seek(0)
                mode = (tid + step) % 4
                if mode == 0:
                    rc = cli_app.main(["--version", "--json"])
                    out_txt = out_buf.getvalue()
                    err_txt = err_buf.getvalue()
                    assert rc == 0
                    assert out_txt.strip().startswith("research-intel "), f"Bleed: {out_txt!r}"
                    assert err_txt == "", f"Unexpected stderr bleed: {err_txt!r}"
                    seen.append(("version", rc))
                elif mode == 1:
                    rc = cli_app.main(["status", "--workspace", ws_root, "--json"])
                    out_txt = out_buf.getvalue()
                    err_txt = err_buf.getvalue()
                    assert rc == 0
                    assert err_txt == "", f"Unexpected stderr bleed: {err_txt!r}"
                    parsed = json.loads(out_txt)
                    assert parsed["ok"] is True
                    assert parsed["workspace_id"] == expected_ws_id
                    assert isinstance(parsed["telemetry"].get("duration_ms"), (int, float))
                    seen.append(("status_json", rc))
                elif mode == 2:
                    rc = cli_app.main(["status", "--bogus-concurrent-opt", "--json"])
                    out_txt = out_buf.getvalue()
                    err_txt = err_buf.getvalue()
                    assert rc == int(ExitCode.USAGE_ERROR)
                    assert err_txt == "", f"JSON argparse error bled to stderr: {err_txt!r}"
                    parsed = json.loads(out_txt)
                    assert parsed["ok"] is False
                    assert parsed["errors"][0]["code"] == "ARGPARSE_ERROR"
                    seen.append(("argparse_json", rc))
                else:
                    rc = cli_app.main(["status", "--bogus-concurrent-opt"])
                    out_txt = out_buf.getvalue()
                    err_txt = err_buf.getvalue()
                    assert rc == int(ExitCode.USAGE_ERROR)
                    assert out_txt == "", f"Non-JSON argparse error bled to stdout: {out_txt!r}"
                    assert "unrecognized arguments" in err_txt
                    seen.append(("argparse_human", rc))
            return seen
        finally:
            tl_out.unregister()
            tl_err.unregister()

    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_cli_worker, i) for i in range(6)]
            results = [fut.result() for fut in futs]
    finally:
        sys.stdout = orig_out
        sys.stderr = orig_err

    assert len(results) == 6
    assert all(len(r) == 4 for r in results)
    assert cli_app._STDOUT_DISPATCH_DEPTH == 0
    assert cli_app._ARGPARSE_ERROR_AS_EXCEPTION_VAR.get() is False


# ---------------------------------------------------------------------------
# 4. SQLite FTS5 WAL Concurrent Query + Rebuild (index/sqlite_fts.py)
# ---------------------------------------------------------------------------


def test_c7_04_sqlite_fts5_wal_concurrent_readers_with_sync_and_rebuild(tmp_path: Path) -> None:
    """Concurrent readers query_fts while writer syncs & force-rebuilds with 0 OperationalError."""
    ws = Workspace.init_workspace(tmp_path / "ws-fts", locale="tr", title="FTS5 WAL Concurrency")
    with ws.update_catalog() as cat:
        for idx in range(15):
            cat.upsert(
                _make_verified_source(
                    source_id=f"src-fts-{idx:04d}",
                    citekey=f"Fts{idx:04d}a",
                    title=f"Yapay Zekâ ve İşitme Çalışması {idx}",
                    abstract=(
                        f"Bilingual quantum acoustic transformer benchmark iteration {idx} "
                        "evaluating cochlear speech intelligibility."
                    ),
                    doi=f"10.1000/fts.{idx}",
                )
            )
    add_evidence(
        ws,
        _make_l2_evidence(
            "ev-fts-000001",
            "src-fts-0000",
            "Bilingual quantum acoustic transformer benchmark improves speech intelligibility.",
        ),
    )

    initial_stats = rebuild_index(ws, force=True)
    assert initial_stats.total_docs == 16

    # Confirm WAL journal mode is active on .research/index.db
    with contextlib.closing(sqlite3.connect(str(index_db_path(ws)))) as conn:
        jm = conn.execute("PRAGMA journal_mode;").fetchone()
        assert jm is not None and str(jm[0]).lower() == "wal"

    # Phase A: 5 concurrent readers + 1 writer performing incremental WAL sync_index()
    sync_errors: list[tuple[str, int, str, str]] = []
    queries = ("quantum", "işitme", "transformer", "cochlear", "yapay")
    barrier_a = threading.Barrier(6)

    def _reader_sync(tid: int) -> int:
        hit_total = 0
        barrier_a.wait()
        for step in range(25):
            try:
                hits = query_fts(ws, queries[(tid + step) % len(queries)], auto_rebuild=False)
                assert isinstance(hits, list)
                assert len(hits) >= 1
                hit_total += len(hits)
            except Exception as exc:  # noqa: BLE001
                sync_errors.append((f"reader-{tid}", step, type(exc).__name__, str(exc)))
        return hit_total

    def _writer_sync() -> None:
        barrier_a.wait()
        for step in range(8):
            try:
                with ws.update_catalog() as cat:
                    rec = cat.get_by_id("src-fts-0000")
                    assert rec is not None
                    rec.csl.abstract = (
                        f"Bilingual quantum acoustic transformer benchmark sync update {step} "
                        "evaluating cochlear speech intelligibility."
                    )
                    cat.upsert(rec)
                sync_index(ws)
            except Exception as exc:  # noqa: BLE001
                sync_errors.append(("writer-sync", step, type(exc).__name__, str(exc)))

    with ThreadPoolExecutor(max_workers=6) as pool:
        reader_futs = [pool.submit(_reader_sync, t) for t in range(5)]
        writer_fut = pool.submit(_writer_sync)
        writer_fut.result()
        totals_a = [f.result() for f in reader_futs]

    assert sync_errors == [], f"SQLite FTS5 WAL sync concurrency errors: {sync_errors}"
    assert all(n > 0 for n in totals_a)


def test_c7_04b_sqlite_fts5_concurrent_readers_during_force_rebuild(tmp_path: Path) -> None:
    """Concurrent readers query_fts during rebuild_index(force=True) must hit 0 OperationalError.

    Exposes WAL sidecar unlink race when _full_build_atomic deletes live -wal/-shm files
    while concurrent reader threads query .research/index.db.
    """
    ws = Workspace.init_workspace(tmp_path / "ws-fts-rb", locale="tr", title="FTS5 Rebuild Conc")
    with ws.update_catalog() as cat:
        for idx in range(15):
            cat.upsert(
                _make_verified_source(
                    source_id=f"src-fts-{idx:04d}",
                    citekey=f"Fts{idx:04d}a",
                    title=f"Yapay Zekâ ve İşitme Çalışması {idx}",
                    abstract=(
                        f"Bilingual quantum acoustic transformer benchmark iteration {idx} "
                        "evaluating cochlear speech intelligibility."
                    ),
                    doi=f"10.1000/fts.{idx}",
                )
            )
    rebuild_index(ws, force=True)

    queries = ("quantum", "işitme", "transformer", "cochlear", "yapay")
    rebuild_errors: list[tuple[str, int, str, str]] = []
    barrier_b = threading.Barrier(5)

    def _reader_rebuild(tid: int) -> int:
        hit_total = 0
        barrier_b.wait()
        for step in range(20):
            try:
                hits = query_fts(ws, queries[(tid + step) % len(queries)], auto_rebuild=False)
                assert isinstance(hits, list)
                hit_total += len(hits)
            except Exception as exc:  # noqa: BLE001
                rebuild_errors.append((f"reader-{tid}", step, type(exc).__name__, str(exc)))
        return hit_total

    def _writer_rebuild() -> None:
        barrier_b.wait()
        for step in range(5):
            try:
                with ws.update_catalog() as cat:
                    rec = cat.get_by_id("src-fts-0000")
                    assert rec is not None
                    rec.csl.abstract = (
                        f"Bilingual quantum acoustic transformer live WAL frame {step}."
                    )
                    cat.upsert(rec)
                sync_index(ws)
                rebuild_index(ws, force=True)
            except Exception as exc:  # noqa: BLE001
                rebuild_errors.append(("writer-rebuild", step, type(exc).__name__, str(exc)))

    with ThreadPoolExecutor(max_workers=5) as pool:
        reader_futs_b = [pool.submit(_reader_rebuild, t) for t in range(4)]
        writer_fut_b = pool.submit(_writer_rebuild)
        writer_fut_b.result()
        totals_b = [f.result() for f in reader_futs_b]

    assert rebuild_errors == [], f"SQLite FTS5 rebuild concurrency errors: {rebuild_errors}"
    assert all(n > 0 for n in totals_b)
    assert index_status(ws).is_stale is False


def test_c7_04c_sqlite_fts5_non_corruption_error_not_swallowed_and_corrupt_recovers(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Non-corruption errors propagate without WAL unlink/docs_vec wipe; corrupt DBs recover."""
    from research_intel.index import sqlite_fts as sqlite_fts_mod

    # 1. Classifier unit checks across non-corruption vs corruption SQLite errors/codes/messages
    assert sqlite_fts_mod._is_sqlite_corruption_error(sqlite3.ProgrammingError("corrupt")) is False
    assert sqlite_fts_mod._is_sqlite_corruption_error(sqlite3.IntegrityError("malformed")) is False
    assert (
        sqlite_fts_mod._is_sqlite_corruption_error(
            sqlite3.OperationalError("database is locked")
        )
        is False
    )
    for non_corrupt_code in (3, 5, 6, 7, 8, 9, 13, 517):  # 517 == SQLITE_BUSY_SNAPSHOT
        err = sqlite3.OperationalError("corrupt message ignored when primary code is non-corrupt")
        err.sqlite_errorcode = non_corrupt_code  # type: ignore[attr-defined]
        assert sqlite_fts_mod._is_sqlite_corruption_error(err) is False
    for corrupt_code in (11, 24, 26, 267):  # 267 == SQLITE_CORRUPT_VTAB
        err = sqlite3.DatabaseError("opaque sqlite failure")
        err.sqlite_errorcode = corrupt_code  # type: ignore[attr-defined]
        assert sqlite_fts_mod._is_sqlite_corruption_error(err) is True
    for marker in (
        "failed quick_check",
        "database disk image is malformed",
        "file is not a database",
        "corrupt",
    ):
        assert sqlite_fts_mod._is_sqlite_corruption_error(sqlite3.DatabaseError(marker)) is True

    # 2. Seed valid WAL DB with sibling docs_vec* tables and active WAL sidecars
    ws = Workspace.init_workspace(tmp_path / "ws-fts-lock", locale="en", title="FTS5 Lock Guard")
    with ws.update_catalog() as cat:
        cat.upsert(
            _make_verified_source(
                source_id="src-lock-0001",
                citekey="Lock2026a",
                title="Deterministic Lock Preservation Study",
                abstract="Verifies WAL sidecars and semantic vectors survive lock contention.",
                doi="10.1000/lock.2026.1",
            )
        )
    rebuild_index(ws, force=True)
    db_path = index_db_path(ws)
    wal_path = Path(f"{db_path}-wal")
    shm_path = Path(f"{db_path}-shm")

    # Add sibling docs_vec & docs_vec_meta canary tables
    with contextlib.closing(sqlite3.connect(str(db_path))) as conn:
        with conn:
            conn.execute("CREATE TABLE docs_vec (doc_id TEXT PRIMARY KEY, emb BLOB NOT NULL);")
            conn.execute(
                "CREATE TABLE docs_vec_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);"
            )
            conn.execute(
                "INSERT INTO docs_vec (doc_id, emb) VALUES ('src-lock-0001', X'01020304');"
            )
            conn.execute("INSERT INTO docs_vec_meta (key, value) VALUES ('model', 'canary-v1');")
            conn.commit()

    # Keep a live WAL reader open while writing a frame so -wal/-shm sidecars exist on disk
    reader_conn = sqlite3.connect(str(db_path), isolation_level=None)
    try:
        reader_conn.execute("BEGIN;")
        assert reader_conn.execute("SELECT COUNT(*) FROM docs_content;").fetchone()[0] == 1
        with contextlib.closing(sqlite3.connect(str(db_path))) as writer_conn:
            with writer_conn:
                writer_conn.execute(
                    "INSERT INTO docs_vec_meta (key, value) VALUES ('wal_frame', 'live');"
                )
                writer_conn.commit()

        assert wal_path.is_file(), "Expected live -wal sidecar while reader holds snapshot"
        assert shm_path.is_file(), "Expected live -shm sidecar while reader holds snapshot"
        wal_ino_before = wal_path.stat().st_ino
        shm_ino_before = shm_path.stat().st_ino

        full_build_calls = 0
        orig_full_build = sqlite_fts_mod._full_build_atomic

        def _spy_full_build(w: Workspace, *, t0: float) -> Any:
            nonlocal full_build_calls
            full_build_calls += 1
            return orig_full_build(w, t0=t0)

        def _raise_locked(_w: Workspace, *, t0: float) -> Any:
            raise sqlite3.OperationalError("database is locked")

        monkeypatch.setattr(sqlite_fts_mod, "_full_build_atomic", _spy_full_build)
        monkeypatch.setattr(sqlite_fts_mod, "_rebuild_in_place_wal", _raise_locked)

        # OperationalError("database is locked") MUST propagate without calling _full_build_atomic
        with pytest.raises(sqlite3.OperationalError, match="database is locked"):
            rebuild_index(ws, force=True)

        assert full_build_calls == 0
        assert wal_path.is_file() and wal_path.stat().st_ino == wal_ino_before
        assert shm_path.is_file() and shm_path.stat().st_ino == shm_ino_before

        # Sibling docs_vec* tables remain intact
        with contextlib.closing(sqlite3.connect(str(db_path))) as check_conn:
            vec_row = check_conn.execute(
                "SELECT emb FROM docs_vec WHERE doc_id = 'src-lock-0001';"
            ).fetchone()
            meta_row = check_conn.execute(
                "SELECT value FROM docs_vec_meta WHERE key = 'model';"
            ).fetchone()
            assert vec_row == (b"\x01\x02\x03\x04",)
            assert meta_row == ("canary-v1",)
    finally:
        if reader_conn.in_transaction:
            reader_conn.execute("ROLLBACK;")
        reader_conn.close()

    # 3. Corrupt DB bytes MUST still recover cleanly via _full_build_atomic()
    monkeypatch.undo()
    full_build_calls_corrupt = 0
    orig_full_build_2 = sqlite_fts_mod._full_build_atomic

    def _spy_full_build_corrupt(w: Workspace, *, t0: float) -> Any:
        nonlocal full_build_calls_corrupt
        full_build_calls_corrupt += 1
        return orig_full_build_2(w, t0=t0)

    monkeypatch.setattr(sqlite_fts_mod, "_full_build_atomic", _spy_full_build_corrupt)
    db_path.write_bytes(b"not a sqlite file")

    recovered = rebuild_index(ws, force=True)
    assert full_build_calls_corrupt == 1
    assert recovered.total_docs == 1
    hits = query_fts(ws, "preservation", auto_rebuild=False)
    assert len(hits) == 1
    assert hits[0].record_id == "src-lock-0001"


# ---------------------------------------------------------------------------
# 5. Concurrent HTTP Cache Read/Write/304/Evict (discovery/http_client.py)
# ---------------------------------------------------------------------------


def test_c7_05_six_thread_concurrent_http_cache_read_write_304_evict(tmp_path: Path) -> None:
    """6 threads concurrently read, write, revalidate 304 ETag, and evict bounded HTTP cache."""
    cache_dir = tmp_path / "http_cache"
    cache_dir.mkdir(parents=True, exist_ok=True)

    lock = threading.Lock()
    not_modified_hits = 0

    def _mock_handler(request: httpx.Request) -> httpx.Response:
        nonlocal not_modified_hits
        inm = request.headers.get("if-none-match")
        path = request.url.path
        if path.startswith("/etag/") and inm == '"etag-v1"':
            with lock:
                not_modified_hits += 1
            return httpx.Response(304, headers={"ETag": '"etag-v1"'})
        return httpx.Response(
            200,
            json={"path": path, "ok": True, "pad": "x" * 128},
            headers={"ETag": '"etag-v1"'},
        )

    # Pre-seed 4 stale ETag entries so threads exercise conditional 304 revalidation immediately
    old_ts = (datetime.now(UTC) - timedelta(days=30)).isoformat().replace("+00:00", "Z")
    for idx in range(4):
        u = canonical_cache_url(f"https://api.example.org/etag/{idx}")
        key = cache_key_for_url(u)
        (cache_dir / f"{key}.json").write_text(
            json.dumps(
                {
                    "url": u,
                    "fetched_utc": old_ts,
                    "status_code": 200,
                    "content_type": "json",
                    "etag": '"etag-v1"',
                    "body": {"path": f"/etag/{idx}", "ok": True, "cached_seed": True},
                }
            )
            + "\n",
            encoding="utf-8",
        )

    max_entries = 8
    mock_client = httpx.Client(transport=httpx.MockTransport(_mock_handler))
    http = AcademicHttpClient(
        cache_dir=cache_dir,
        client=mock_client,
        use_cache=True,
        cache_ttl_seconds=60.0,
        max_cache_entries=max_entries,
        sleep_fn=lambda _: None,
        emit_stderr_warnings=False,
    )

    barrier = threading.Barrier(6)
    errors: list[tuple[int, int, str, str]] = []

    def _worker(tid: int) -> None:
        barrier.wait()
        for step in range(12):
            try:
                if step % 4 == 0:
                    # Trigger conditional ETag 304 revalidation (with tiny TTL=1s on stale seed)
                    url = f"https://api.example.org/etag/{(tid + step) % 4}"
                    res = http.get_json(url, cache_ttl_seconds=60.0)
                    assert res.ok, f"Expected ok for {url}: {res}"
                    assert isinstance(res.payload, dict)
                elif step % 4 == 1:
                    # Write distinct new URLs to pressure LRU eviction ceiling
                    url = f"https://api.example.org/items/t{tid}-{step}"
                    res = http.get_json(url)
                    assert res.ok
                    assert res.payload["path"] == f"/items/t{tid}-{step}"
                elif step % 4 == 2:
                    # Read shared hot URLs (cache hit + os.utime under concurrent eviction)
                    url = f"https://api.example.org/items/t{(tid + 1) % 6}-1"
                    res = http.get_json(url)
                    assert res.ok
                    assert isinstance(res.payload, dict)
                else:
                    # Concurrent explicit cache eviction
                    stats = http.evict_cache()
                    assert stats["remaining_entries"] >= 0
                    time.sleep(0.001)
            except Exception as exc:  # noqa: BLE001
                errors.append((tid, step, type(exc).__name__, str(exc)))

    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            futs = [pool.submit(_worker, tid) for tid in range(6)]
            for fut in futs:
                fut.result()

        final_evict = http.evict_cache()
    finally:
        mock_client.close()

    assert errors == [], f"Concurrent HTTP cache errors: {errors}"
    assert not_modified_hits >= 1, "Expected at least one conditional 304 ETag revalidation hit"
    assert final_evict["remaining_entries"] <= max_entries

    remaining_files = [p for p in cache_dir.glob("*.json") if not p.name.startswith(".ri_tmp_")]
    assert len(remaining_files) <= max_entries
    for fpath in remaining_files:
        parsed = json.loads(fpath.read_text(encoding="utf-8"))
        assert isinstance(parsed, dict)
        assert "body" in parsed
