"""Master Test Suite 08 — Live Subprocess E2E & OS-Pipe Wire Protocols (Category C13).

100% deterministic offline OS-process verification covering:
1. ``python -m research_intel`` entrypoint & in-process ``__main__.py`` execution
2. Live ``ri mcp serve`` stdio JSON-RPC 2.0 OS-pipe wire protocol (MCP 2026-07-28,
   SEP-2640 skills, SEP-2663 tasks, MCP Apps UI, tools/call, error handling, clean EOF)
3. Live subprocess ``ri eval`` full command matrix (list-tasks, metrics, mast, parity,
   score-offline)
4. Live subprocess ``ri interop`` round-trips (obsidian-export, pandoc-bundle, bbt-import)
5. Live subprocess ``ri batch`` validate / run / fail-fast / resume / drift / status
6. Live subprocess ``ri migrate-legacy`` E2E + ``ri doctor`` + SHA-256 provenance chain check
7. Live subprocess ``ri build-plugins``, ``ri completion``, and ``ri cache``
"""

from __future__ import annotations

import json
import os
import queue
import runpy
import shutil
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from openpyxl import Workbook

import research_intel
from research_intel import __version__
from research_intel.adapters.sync import find_engine_root
from research_intel.core.io_utils import read_text_utf8, write_json, write_text_utf8
from research_intel.core.provenance import verify_provenance_chain
from research_intel.core.workspace import Workspace
from research_intel.evals.inspect_tasks import get_task_spec
from research_intel.knowledge.store import add_claim, add_evidence
from research_intel.mcp.protocol import (
    INVALID_PARAMS,
    MCP_PROTOCOL_VERSION,
    MCP_SKILLS_EXTENSION_ID,
    MCP_TASKS_EXTENSION_ID,
    MCP_UI_EXTENSION_ID,
    METHOD_NOT_FOUND,
    PARSE_ERROR,
    SKILL_RESOURCE_MIME,
    SKILL_URI_PREFIX,
)
from research_intel.mcp.tools import EVIDENCE_EXPLORER_URI, TOOL_NAMES
from research_intel.mcp.transports import STDIO_TRUST_WARNING_PREFIX
from research_intel.schemas.catalog import (
    CslAuthor,
    CslIssued,
    CslItem,
    SourceFiles,
    SourceIdentifiers,
    SourceRecord,
    SourceVerification,
)
from research_intel.schemas.claims import (
    ClaimEntailment,
    ClaimRecord,
    EntailmentStatus,
    EvidenceLink,
)
from research_intel.schemas.common import (
    SCHEMA_VERSION,
    CliEnvelope,
    EvidenceTier,
    ExitCode,
    VerificationStatus,
)
from research_intel.schemas.evidence import EvidenceUnit, SourceSpan

REPO_ROOT: Path = find_engine_root()
SUBPROCESS_TIMEOUT_SEC: float = 20.0
MCP_PIPE_TIMEOUT_SEC: float = 15.0
SAMPLE_SHA256: str = "a" * 64

LEGACY_MATRIX_COLUMNS: list[str] = [
    "Kaynak ID",
    "Yazar",
    "Yıl",
    "Çalışmanın başlığı",
    "Araştırma amacı",
    "Yöntem",
    "Veri/örneklem",
    "Temel bulgular",
    "Sınırlılıklar",
    "Projeyle ilişkisi",
    "DOI",
    "Doğrulama durumu",
    "Okunan kaynak",
    "Satırı hazırlayan / tarih",
]


# ---------------------------------------------------------------------------
# Subprocess & OS-Pipe Helpers (Linux + Windows .venv Safe)
# ---------------------------------------------------------------------------


def _python_exe() -> str:
    """Return active venv interpreter path WITHOUT .resolve() so venv site-packages stay active."""
    return str(Path(sys.executable))


def _ri_command(*args: str) -> list[str]:
    """Return cross-platform subprocess argv invoking the .venv ``ri`` binary."""
    exe_dir = Path(sys.executable).parent
    preferred = exe_dir / ("ri.exe" if sys.platform == "win32" else "ri")
    if preferred.is_file():
        return [str(preferred), *args]
    return [_python_exe(), "-m", "research_intel", *args]


def _clean_subprocess_env() -> dict[str, str]:
    """Build deterministic UTF-8 subprocess environment with zero live API secrets."""
    env = dict(os.environ)
    env["PYTHONUTF8"] = "1"
    env["PYTHONIOENCODING"] = "utf-8"
    for key in (
        "OPENALEX_API_KEY",
        "S2_API_KEY",
        "ZOTERO_API_KEY",
        "RI_MCP_AUTH_TOKEN",
    ):
        env.pop(key, None)
    return env


def _run_subprocess(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    stdin_text: str | None = None,
    timeout: float = SUBPROCESS_TIMEOUT_SEC,
) -> subprocess.CompletedProcess[str]:
    """Execute a real OS subprocess with UTF-8 encoding and strict wall-clock timeout."""
    return subprocess.run(
        cmd,
        cwd=str(cwd) if cwd is not None else None,
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        env=_clean_subprocess_env(),
        timeout=timeout,
        check=False,
    )


def _run_ri_json(
    *args: str,
    cwd: Path | None = None,
    stdin_text: str | None = None,
    timeout: float = SUBPROCESS_TIMEOUT_SEC,
) -> tuple[subprocess.CompletedProcess[str], dict[str, Any]]:
    """Run ``ri ...`` as a real OS process, parse stdout JSON, and validate ``CliEnvelope``."""
    proc = _run_subprocess(
        _ri_command(*args),
        cwd=cwd,
        stdin_text=stdin_text,
        timeout=timeout,
    )
    assert proc.stdout.strip(), (
        f"Expected JSON stdout from {args!r}; exit={proc.returncode}, stderr={proc.stderr!r}"
    )
    payload = json.loads(proc.stdout)
    envelope = CliEnvelope.model_validate(payload)
    assert envelope.schema_version == SCHEMA_VERSION
    return proc, payload


class _McpStdioPipeClient:
    """Cross-platform line-delimited JSON-RPC 2.0 client over live OS pipes.

    Uses background reader threads with bounded queue waits so blocking OS pipes
    can never deadlock on either Linux or Windows, and guarantees process termination
    in ``close()`` / ``__exit__``.
    """

    def __init__(self, cmd: list[str], *, cwd: Path | None = None) -> None:
        self.proc = subprocess.Popen(
            cmd,
            cwd=str(cwd) if cwd is not None else None,
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            encoding="utf-8",
            errors="replace",
            bufsize=1,
            env=_clean_subprocess_env(),
        )
        assert self.proc.stdin is not None
        assert self.proc.stdout is not None
        assert self.proc.stderr is not None

        self._stdout_queue: queue.Queue[str | None] = queue.Queue()
        self._stderr_chunks: list[str] = []
        self._closed = False

        self._stdout_thread = threading.Thread(target=self._pump_stdout, daemon=True)
        self._stderr_thread = threading.Thread(target=self._pump_stderr, daemon=True)
        self._stdout_thread.start()
        self._stderr_thread.start()

    def _pump_stdout(self) -> None:
        assert self.proc.stdout is not None
        try:
            for line in self.proc.stdout:
                self._stdout_queue.put(line)
        finally:
            self._stdout_queue.put(None)

    def _pump_stderr(self) -> None:
        assert self.proc.stderr is not None
        for chunk in self.proc.stderr:
            self._stderr_chunks.append(chunk)

    def send_raw(self, raw_line: str) -> None:
        """Write one newline-terminated UTF-8 frame to the live server stdin pipe."""
        assert self.proc.stdin is not None
        if not raw_line.endswith("\n"):
            raw_line += "\n"
        self.proc.stdin.write(raw_line)
        self.proc.stdin.flush()

    def send_json(self, obj: dict[str, Any]) -> None:
        """Serialize a JSON-RPC 2.0 object as one line-delimited frame."""
        self.send_raw(json.dumps(obj, ensure_ascii=False, separators=(",", ":")))

    def recv_json(self, *, timeout: float = MCP_PIPE_TIMEOUT_SEC) -> dict[str, Any]:
        """Read and parse the next line-delimited JSON-RPC 2.0 response frame."""
        try:
            line = self._stdout_queue.get(timeout=timeout)
        except queue.Empty as exc:
            raise TimeoutError(
                f"Timed out after {timeout}s waiting for MCP stdio response; "
                f"stderr={self.stderr_text()!r}"
            ) from exc
        if line is None:
            raise EOFError(
                f"MCP stdio server closed stdout unexpectedly; "
                f"returncode={self.proc.poll()}, stderr={self.stderr_text()!r}"
            )
        parsed = json.loads(line)
        assert isinstance(parsed, dict)
        return parsed

    def rpc(
        self,
        req_id: int | str,
        method: str,
        params: dict[str, Any] | None = None,
        *,
        timeout: float = MCP_PIPE_TIMEOUT_SEC,
    ) -> dict[str, Any]:
        """Send a JSON-RPC 2.0 request and assert the response carries matching ``id``."""
        frame: dict[str, Any] = {"jsonrpc": "2.0", "id": req_id, "method": method}
        if params is not None:
            frame["params"] = params
        self.send_json(frame)
        resp = self.recv_json(timeout=timeout)
        assert resp.get("jsonrpc") == "2.0"
        assert resp.get("id") == req_id
        return resp

    def stderr_text(self) -> str:
        return "".join(self._stderr_chunks)

    def close_stdin_and_wait(self, *, timeout: float = MCP_PIPE_TIMEOUT_SEC) -> tuple[int, str]:
        """Close stdin gracefully, wait for clean EOF exit, and collect stderr."""
        if not self._closed:
            self._closed = True
            if self.proc.stdin is not None and not self.proc.stdin.closed:
                try:
                    self.proc.stdin.close()
                except OSError:
                    pass
        exit_code = self.proc.wait(timeout=timeout)
        self._stdout_thread.join(timeout=5.0)
        self._stderr_thread.join(timeout=5.0)
        return exit_code, self.stderr_text()

    def terminate_cleanup(self) -> None:
        """Guarantee subprocess termination and pipe closure in ``finally`` blocks."""
        if self.proc.stdin is not None and not self.proc.stdin.closed:
            try:
                self.proc.stdin.close()
            except OSError:
                pass
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5.0)
        self._stdout_thread.join(timeout=2.0)
        self._stderr_thread.join(timeout=2.0)
        for stream in (self.proc.stdout, self.proc.stderr):
            if stream is not None and not stream.closed:
                try:
                    stream.close()
                except OSError:
                    pass

    def __enter__(self) -> _McpStdioPipeClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.terminate_cleanup()


# ---------------------------------------------------------------------------
# Workspace Seeding Helpers (100% Deterministic Offline)
# ---------------------------------------------------------------------------


def _seed_verified_workspace(ws_dir: Path) -> Workspace:
    """Seed an already-initialized workspace with 2 verified sources, evidence, claim, synthesis."""
    ws = Workspace(ws_dir)
    catalog = ws.load_catalog()

    src_l1 = SourceRecord(
        source_id="src-cohen-1960-kappa",
        citekey="Cohen1960Nominal",
        csl=CslItem(
            id="Cohen1960Nominal",
            type="article-journal",
            title="A Coefficient of Agreement for Nominal Scales",
            author=[CslAuthor(family="Cohen", given="Jacob")],
            issued=CslIssued(date_parts=[[1960]]),
            container_title="Educational and Psychological Measurement",
            volume="20",
            issue="1",
            page="37-46",
            DOI="10.1177/001316446002000104",
            abstract="Defines chance-corrected nominal inter-rater agreement kappa.",
        ),
        identifiers=SourceIdentifiers(
            doi="10.1177/001316446002000104",
            zotero_item_key="ZOTE2E01",
        ),
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        lifecycle_status="full_text_parsed",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            vor_status="vor",
            sources_consulted=["crossref", "openalex"],
        ),
        files=SourceFiles(
            local_pdf_path="sources/pdfs/cohen1960.pdf",
            pdf_sha256=SAMPLE_SHA256,
            ingest_method="oa_api",
        ),
        tags=["statistics", "interrater"],
    )

    src_l2 = SourceRecord(
        source_id="src-yilmaz-2024-tr",
        citekey="Yilmaz2024Citation",
        csl=CslItem(
            id="Yilmaz2024Citation",
            type="article-journal",
            title="Türkçe Bilimsel Metinlerde Atıf Doğrulama Protokolleri",
            author=[CslAuthor(family="Yılmaz", given="Ayşe")],
            issued=CslIssued(date_parts=[[2024]]),
            container_title="Bilişim Teknolojileri Dergisi",
            DOI="10.17671/gazibtd.2024001",
            abstract="Bu çalışma Türkçe bilimsel yayınlarda deterministik atıf kontrolünü ölçer.",
        ),
        identifiers=SourceIdentifiers(doi="10.17671/gazibtd.2024001"),
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        lifecycle_status="verified",
        verification=SourceVerification(
            status=VerificationStatus.VERIFIED,
            retraction_status="clean",
            vor_status="vor",
            sources_consulted=["crossref"],
        ),
        files=SourceFiles(ingest_method="abstract_only"),
        tags=["turkish-nlp", "verification"],
    )

    catalog.upsert(src_l1)
    catalog.upsert(src_l2)
    ws.save_catalog(catalog)

    ev_l1 = EvidenceUnit(
        evidence_id="ev-cohen-0001",
        source_id=src_l1.source_id,
        evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        kind="quote",
        verbatim_quote="The coefficient kappa is the proportion of agreement after chance.",
        anchor=SourceSpan(
            parser_engine="pypdfium2",
            doc_sha256=SAMPLE_SHA256,
            page_no=2,
            char_start=100,
            char_end=165,
            anchor_status="exact_match",
        ),
        anchor_verified=True,
    )
    add_evidence(ws, ev_l1)

    ev_l2 = EvidenceUnit(
        evidence_id="ev-yilmaz-0002",
        source_id=src_l2.source_id,
        evidence_tier=EvidenceTier.L2_ABSTRACT_ONLY,
        kind="abstract_summary",
        verbatim_quote="Bu çalışma Türkçe bilimsel yayınlarda deterministik atıf kontrolünü ölçer.",
        anchor=SourceSpan(
            parser_engine="api_abstract",
            anchor_status="abstract_matched",
        ),
        anchor_verified=True,
    )
    add_evidence(ws, ev_l2)

    claim = ClaimRecord(
        claim_id="clm-kappa-0001",
        statement="Cohen's kappa corrects nominal inter-rater agreement for chance agreement.",
        modality="methodological",
        strongest_evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
        scope_caveats=["Applies to nominal rating scales."],
        evidence_links=[
            EvidenceLink(
                evidence_id=ev_l1.evidence_id,
                relation="supports",
                evidence_tier=EvidenceTier.L1_FULLTEXT_SPAN,
            )
        ],
        entailment=ClaimEntailment(
            status=EntailmentStatus.SUPPORTED,
            deterministic_numbers_ok=True,
            tier_overclaim_ok=True,
            overreach_flags=[],
            rationale="Direct verbatim L1 quote supports the methodological definition.",
        ),
    )
    add_claim(ws, claim)

    write_text_utf8(
        ws.synthesis_dir / "theme-agreement.md",
        "# Agreement Synthesis\n\n"
        "Combining [[Cohen1960Nominal]] with [[Yilmaz2024Citation]] provides a reproducible "
        "foundation for bilingual verification audits.\n",
    )
    return ws


def _parse_yaml_frontmatter(markdown_text: str) -> dict[str, Any]:
    """Parse leading ``---`` YAML frontmatter from an exported Markdown note."""
    lines = markdown_text.splitlines()
    assert lines and lines[0].strip() == "---", "Missing opening YAML frontmatter delimiter"
    end_idx = next((idx for idx in range(1, len(lines)) if lines[idx].strip() == "---"), None)
    assert end_idx is not None, "Missing closing YAML frontmatter delimiter"
    loaded = yaml.safe_load("\n".join(lines[1:end_idx]))
    assert isinstance(loaded, dict)
    return loaded


def _build_legacy_v01_fixture(root: Path) -> Path:
    """Create a realistic v0.1 tubitak-2209a-kit legacy folder for subprocess migration tests."""
    root.mkdir(parents=True, exist_ok=True)

    write_json(
        root / "project.json",
        {
            "project": {
                "title": "Türkçe Akademik Kanıt Doğrulama ve Sentez Sistemi",
                "short_name": "kanit-dogrulama-e2e",
                "keywords": ["kanıt", "doğrulama", "açık bilim"],
                "scientific_field": "Bilgisayar Bilimleri",
                "priority_area": "Yapay Zekâ ve Veri Bilimi",
                "project_type": "software",
            },
            "team": {
                "lead": {
                    "name": "Ayşe Yılmaz",
                    "department": "Bilgisayar Mühendisliği",
                    "year": "4",
                },
                "members": [{"name": "Mehmet Kaya", "department": "İstatistik"}],
                "advisor": {
                    "name": "Prof. Dr. Zeynep Demir",
                    "title": "Prof. Dr.",
                    "institution": "Örnek Üniversitesi",
                },
            },
            "call": {"rules_file": "2209a-2026.json"},
            "timeline": {"duration_months": 10, "start": "2026-12-01"},
            "budget": {
                "total_tl": 7500,
                "items": {
                    "Makine Teçhizat": 0,
                    "Hizmet Alımı": 4000,
                    "Sarf Malzemesi": 2500,
                    "Ulaşım": 1000,
                },
            },
            "documents": {
                "proposal": "report/drafts/proposal.md",
                "tybs": "report/tybs/tybs-application.md",
                "external_source_registry": None,
            },
            "checks": {
                "extra_brands": ["AcmeCloud"],
                "internal_id_patterns": ["INTERNAL-\\d+"],
                "institution_aliases": {"TÜİK": "Türkiye İstatistik Kurumu"},
                "ethics_required": False,
            },
            "ai_tools": ["Claude Code", "Codex"],
        },
    )

    write_json(
        root / "sources" / "references.json",
        [
            {
                "id": "cohen1960",
                "type": "article",
                "authors": ["Cohen, J."],
                "year": 1960,
                "title": "A Coefficient of Agreement for Nominal Scales",
                "venue": "Educational and Psychological Measurement",
                "volume": "20",
                "issue": "1",
                "pages": "37-46",
                "doi": "10.1177/001316446002000104",
                "abstract": "Introduces kappa as a chance-corrected coefficient of agreement.",
                "status": "VERIFIED",
                "notes": "Temel yöntem kaynağı",
            },
            {
                "id": "tuik2024",
                "type": "web",
                "authors": ["Türkiye İstatistik Kurumu"],
                "cite_as": "TÜİK",
                "year": 2024,
                "title": "Yükseköğretim Araştırma İstatistikleri",
                "venue": "TÜİK Resmi Yayını",
                "url": "https://data.tuik.gov.tr/example",
                "status": "PUBLISHER_PAGE",
                "notes": "Resmi istatistik verisi",
            },
        ],
    )
    write_json(
        root / "sources" / "verification" / "cohen1960.json",
        {
            "id": "cohen1960",
            "status": "VERIFIED",
            "agreeing_sources": ["crossref", "openalex"],
            "checked_utc": "2026-10-15T10:30:00Z",
        },
    )
    (root / "sources" / "pdf").mkdir(parents=True, exist_ok=True)
    (root / "sources" / "pdf" / "cohen1960.pdf").write_bytes(b"%PDF-1.4\n%minimal-pdf\n")

    # Legacy cache containing a fake secret to prove BUG-02 cache exclusion during migration
    write_json(
        root / "sources" / "cache" / "legacy_openalex.json",
        {"url": "https://api.openalex.org/works?api_key=LEAKED_LEGACY_KEY_99999"},
    )

    wb = Workbook()
    sheet = wb.active
    assert sheet is not None
    sheet.title = "Matris"
    sheet.append(LEGACY_MATRIX_COLUMNS)
    sheet.append(
        [
            "cohen1960",
            "Cohen, J.",
            1960,
            "A Coefficient of Agreement for Nominal Scales",
            "Nominal ölçeklerde değerlendiriciler arası uyumu ölçmek",
            "Şans düzeltmeli istatistiksel katsayı türetimi",
            "Kuramsal örnek tablolar",
            "Kappa katsayısı şans uyumunu düzelterek tutarlı ölçüm sağlar.",
            "Marjinal dağılım çarpıklığına duyarlıdır.",
            "Önerilen değerlendirme protokolünün ana metriğidir.",
            "10.1177/001316446002000104",
            "VERIFIED",
            "PDF tam metin",
            "Ayşe / 2026-10-16",
        ]
    )
    wb.save(root / "sources" / "literature-matrix.xlsx")

    write_text_utf8(
        root / "sources" / "search-log.md",
        "# Literatür arama günlüğü\n\n"
        "| Tarih | Veri tabanı | Query | Filtre | Sonuç | Taranan | Dahil | Not |\n"
        "| --- | --- | --- | --- | --- | --- | --- | --- |\n"
        "| 2026-10-15 | Crossref | nominal agreement kappa | 1960-2026 | "
        "42 | 15 | 1 | Temel kaynak |\n",
    )

    # Multi-row legacy AI log (including email & token to verify privacy scrubbing + hash chain)
    write_text_utf8(
        root / "logs" / "ai-use-log.md",
        "# ÜYZ kullanım kaydı\n\n"
        "| Tarih | Araç / sürüm | Aşama / bölüm | Nitelik | Çıktı dosyası | İnsan doğrulaması |\n"
        "| --- | --- | --- | --- | --- | --- |\n"
        "| 2026-10-18 | Claude Sonnet 4.6 | Yöntem dil düzenleme | "
        "Akademik üslup kontrolü | report/drafts/proposal.md | Ayşe 2026-10-18 |\n"
        "| 2026-10-19 | Codex GPT-5.4 | Literatür özetleme | "
        "İletişim: test.student@example.edu kaynak taraması | "
        "report/drafts/proposal.md | Mehmet 2026-10-19 |\n",
    )

    write_text_utf8(
        root / "report" / "drafts" / "proposal.md",
        "# Öneri Taslağı\n\nBu çalışma deterministik kanıt doğrulamasını inceler.\n",
    )
    return root


# ---------------------------------------------------------------------------
# 1. `python -m research_intel` Entrypoint & `__main__.py` Execution
# ---------------------------------------------------------------------------


class TestPythonModuleEntrypoint:
    def test_python_m_research_intel_version_subprocess(self) -> None:
        proc = _run_subprocess([_python_exe(), "-m", "research_intel", "--version"])
        assert proc.returncode == int(ExitCode.OK), proc.stderr
        assert f"research-intel {__version__}" in proc.stdout
        assert f"research-intel {research_intel.__version__}" in proc.stdout
        assert "Traceback" not in proc.stderr

    def test_python_m_research_intel_doctor_json_subprocess(self, tmp_path: Path) -> None:
        proc = _run_subprocess(
            [_python_exe(), "-m", "research_intel", "doctor", "--json"],
            cwd=tmp_path,
        )
        assert proc.returncode == int(ExitCode.OK), proc.stderr
        payload = json.loads(proc.stdout)
        envelope = CliEnvelope.model_validate(payload)
        assert envelope.schema_version == "2.0.0"
        assert envelope.command == "ri doctor"
        assert envelope.ok is True
        assert envelope.exit_code == int(ExitCode.OK)
        assert payload["data"]["engine_version"] == research_intel.__version__
        assert payload["data"]["checks"]["python"]["ok"] is True
        assert payload["data"]["checks"]["license_hygiene"]["ok"] is True
        assert "Traceback" not in proc.stderr

    def test_in_process_runpy_executes_dunder_main_module(
        self,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        """Execute ``src/research_intel/__main__.py`` in-process for 100% module coverage."""
        monkeypatch.setattr(sys, "argv", ["research_intel", "--version"])
        with pytest.raises(SystemExit) as exc_info:
            runpy.run_module("research_intel", run_name="__main__")
        assert exc_info.value.code == 0
        captured = capsys.readouterr()
        assert f"research-intel {__version__}" in captured.out
        assert captured.err == ""


# ---------------------------------------------------------------------------
# 2. Live `ri mcp serve` Stdio JSON-RPC 2.0 OS-Pipe E2E Tests
# ---------------------------------------------------------------------------


class TestLiveMcpStdioWireProtocol:
    def test_live_mcp_serve_stdio_full_jsonrpc_session(self, tmp_path: Path) -> None:
        ws_dir = tmp_path / "mcp-lit-ws"
        init_proc, init_payload = _run_ri_json(
            "init",
            str(ws_dir),
            "--pack",
            "literature-review",
            "--locale",
            "tr",
            "--json",
        )
        assert init_proc.returncode == int(ExitCode.OK), init_proc.stderr
        assert init_payload["ok"] is True

        cmd = _ri_command("mcp", "serve", "--workspace", str(ws_dir))
        client = _McpStdioPipeClient(cmd, cwd=tmp_path)
        try:
            # 1. initialize -> MCP 2026-07-28 + 3 extensions (UI, Skills, Tasks)
            init_resp = client.rpc(
                1,
                "initialize",
                {
                    "protocolVersion": MCP_PROTOCOL_VERSION,
                    "clientInfo": {"name": "w8-subprocess-e2e", "version": "1.0.0"},
                    "capabilities": {},
                },
            )
            assert "result" in init_resp
            init_res = init_resp["result"]
            assert init_res["protocolVersion"] == "2026-07-28"
            assert init_res["stateless"] is True
            extensions = init_res["capabilities"]["extensions"]
            assert MCP_SKILLS_EXTENSION_ID in extensions
            assert MCP_TASKS_EXTENSION_ID in extensions
            assert MCP_UI_EXTENSION_ID in extensions

            # Notification (no 'id') must produce ZERO stdout frame (JSON-RPC 2.0 §4.1)
            client.send_json({"jsonrpc": "2.0", "method": "notifications/initialized"})

            # 2. tools/list -> exact 5 coarse tools
            tools_resp = client.rpc(2, "tools/list", {})
            tools_list = tools_resp["result"]["tools"]
            assert len(tools_list) == 5
            assert [t["name"] for t in tools_list] == list(TOOL_NAMES)
            assert [t["name"] for t in tools_list] == [
                "discover_sources",
                "verify_catalog",
                "query_evidence",
                "audit_workspace",
                "export_artifact",
            ]

            # 3. skills/list -> exact 16 canonical skills with skill:// URIs
            skills_resp = client.rpc(3, "skills/list", {})
            skills_list = skills_resp["result"]["skills"]
            assert len(skills_list) == 16
            for skill in skills_list:
                assert skill["uri"] == f"{SKILL_URI_PREFIX}{skill['name']}"
                assert skill["mimeType"] == SKILL_RESOURCE_MIME

            # 4. skills/get (valid skill -> SKILL.md markdown)
            skill_get_ok = client.rpc(
                4,
                "skills/get",
                {"name": "init-research-workspace", "includeReferences": False},
            )
            skill_res = skill_get_ok["result"]
            assert skill_res["name"] == "init-research-workspace"
            assert skill_res["uri"] == "skill://init-research-workspace"
            assert "name: init-research-workspace" in skill_res["content"]
            assert skill_res["content"].startswith("---")

            # 5. skills/get (path traversal -> JSON-RPC -32602 INVALID_PARAMS)
            skill_get_bad = client.rpc(5, "skills/get", {"name": "../etc/passwd"})
            assert "error" in skill_get_bad
            assert skill_get_bad["error"]["code"] == INVALID_PARAMS
            assert skill_get_bad["error"]["data"]["code"] == "INVALID_SKILL_NAME"

            # 6. tasks/list -> structured tasks list cleanly on fresh workspace
            tasks_resp = client.rpc(6, "tasks/list", {})
            assert isinstance(tasks_resp["result"]["tasks"], list)
            assert tasks_resp["result"]["tasks"] == []

            # 7. resources/list + resources/read (skill:// and ui://)
            res_list_resp = client.rpc(7, "resources/list", {})
            resources = res_list_resp["result"]["resources"]
            resource_uris = {r["uri"] for r in resources}
            assert EVIDENCE_EXPLORER_URI in resource_uris
            assert "skill://init-research-workspace" in resource_uris
            assert len([u for u in resource_uris if u.startswith(SKILL_URI_PREFIX)]) == 16

            res_read_skill = client.rpc(
                8,
                "resources/read",
                {"uri": "skill://init-research-workspace"},
            )
            skill_contents = res_read_skill["result"]["contents"]
            assert len(skill_contents) == 1
            assert skill_contents[0]["uri"] == "skill://init-research-workspace"
            assert skill_contents[0]["mimeType"] == SKILL_RESOURCE_MIME
            assert "init-research-workspace" in skill_contents[0]["text"]

            res_read_ui = client.rpc(
                9,
                "resources/read",
                {"uri": EVIDENCE_EXPLORER_URI},
            )
            ui_contents = res_read_ui["result"]["contents"]
            assert len(ui_contents) == 1
            assert ui_contents[0]["uri"] == EVIDENCE_EXPLORER_URI
            assert "<html" in ui_contents[0]["text"].lower()

            # 8. tools/call (audit_workspace) -> real CG1..CG5 evaluation JSON
            audit_resp = client.rpc(
                10,
                "tools/call",
                {"name": "audit_workspace", "arguments": {"strict": False}},
            )
            assert "result" in audit_resp
            audit_res = audit_resp["result"]
            structured = audit_res["structuredContent"]
            audit_env = CliEnvelope.model_validate(structured)
            assert audit_env.schema_version == "2.0.0"
            assert audit_env.command == "ri check gates"
            assert audit_env.capability_gates is not None
            assert set(audit_env.capability_gates.keys()) == {
                "CG1_WORKSPACE_VALID",
                "CG2_SOURCES_VERIFIED",
                "CG3_EVIDENCE_LINKED",
                "CG4_CLAIMS_AUDITED",
                "CG5_PACK_VALIDATED",
            }
            assert audit_env.capability_gates["CG1_WORKSPACE_VALID"] == "passed"
            assert structured["data"]["privacy"]["ok"] is True
            # Text content mirrors structuredContent JSON cleanly
            text_payload = json.loads(audit_res["content"][0]["text"])
            assert text_payload["capability_gates"] == structured["capability_gates"]

            # 9. Wire protocol hardening checks over live pipe (deprecated method + parse error)
            dep_resp = client.rpc(11, "roots/list", {})
            assert dep_resp["error"]["code"] == METHOD_NOT_FOUND

            client.send_raw("{not-valid-json")
            parse_err_resp = client.recv_json()
            assert parse_err_resp["error"]["code"] == PARSE_ERROR

            # Server remains alive and responsive after parse error
            ping_resp = client.rpc(12, "ping", {})
            assert ping_resp["result"]["ok"] is True

            # 10. Close stdin and verify clean exit 0 with ADR-006 stderr warning & 0 tracebacks
            exit_code, stderr_text = client.close_stdin_and_wait()
            assert exit_code == 0, (
                f"Expected clean exit 0 on stdin EOF, got {exit_code}: {stderr_text}"
            )
            assert STDIO_TRUST_WARNING_PREFIX in stderr_text
            assert "Traceback" not in stderr_text
        finally:
            client.terminate_cleanup()

    def test_mcp_cli_discover_and_call_parity_and_tasks_get_live_pipe(
        self,
        tmp_path: Path,
    ) -> None:
        """Verify ``ri mcp discover``, ``ri mcp call``, and SEP-2663 ``tasks/get`` over stdio."""
        ws_dir = tmp_path / "mcp-tasks-ws"
        init_proc, _ = _run_ri_json(
            "init",
            str(ws_dir),
            "--pack",
            "tubitak-2209a",
            "--locale",
            "tr",
            "--json",
        )
        assert init_proc.returncode == int(ExitCode.OK)
        _seed_verified_workspace(ws_dir)

        # CLI `ri mcp discover --json`
        disc_proc, disc_payload = _run_ri_json(
            "mcp",
            "discover",
            "--workspace",
            str(ws_dir),
            "--json",
        )
        assert disc_proc.returncode == int(ExitCode.OK), disc_proc.stderr
        assert disc_payload["data"]["protocolVersion"] == "2026-07-28"
        assert len(disc_payload["data"]["tools"]) == 5
        assert len(disc_payload["data"]["skills"]) == 16

        # CLI `ri mcp call audit_workspace --json`
        call_proc, call_payload = _run_ri_json(
            "mcp",
            "call",
            "audit_workspace",
            "--workspace",
            str(ws_dir),
            "--json",
        )
        assert call_proc.returncode in {int(ExitCode.OK), int(ExitCode.GATE_BLOCKED)}
        assert "CG1_WORKSPACE_VALID" in call_payload["capability_gates"]

        # Persist a batch run checkpoint, then query via live stdio `tasks/list` & `tasks/get`
        spec_path = tmp_path / "mcp-task-spec.yaml"
        write_text_utf8(
            spec_path,
            yaml.safe_dump(
                {
                    "schema_version": "2.0.0",
                    "batch_name": "mcp-pipe-task",
                    "steps": [
                        {"step_id": "idx", "kind": "rebuild_index"},
                        {"step_id": "priv", "kind": "check_privacy"},
                    ],
                },
                sort_keys=False,
            ),
        )
        batch_proc, batch_payload = _run_ri_json(
            "batch",
            "run",
            "--spec",
            str(spec_path),
            "--workspace",
            str(ws_dir),
            "--run-id",
            "mcp-e2e-task-01",
            "--json",
        )
        assert batch_proc.returncode == int(ExitCode.OK), batch_proc.stderr
        assert batch_payload["data"]["status"] == "passed"

        client = _McpStdioPipeClient(
            _ri_command("mcp", "serve", "--workspace", str(ws_dir)),
            cwd=tmp_path,
        )
        try:
            t_list = client.rpc("t1", "tasks/list", {"status": "completed"})
            tasks = t_list["result"]["tasks"]
            assert len(tasks) == 1
            assert tasks[0]["taskId"] == "mcp-e2e-task-01"
            assert tasks[0]["status"] == "completed"
            assert tasks[0]["progress"]["percent"] == 100.0

            t_get = client.rpc("t2", "tasks/get", {"taskId": "mcp-e2e-task-01"})
            assert t_get["result"]["taskId"] == "mcp-e2e-task-01"
            assert len(t_get["result"]["result"]["steps"]) == 2

            # Boundary violation via live pipe tools/call fails closed (never leaks host FS)
            escape_resp = client.rpc(
                "t3",
                "tools/call",
                {"name": "audit_workspace", "arguments": {"workspace_root": "/etc"}},
            )
            esc_env = escape_resp["result"]["structuredContent"]
            assert esc_env["ok"] is False
            assert esc_env["errors"][0]["code"] == "WORKSPACE_BOUNDARY_VIOLATION"

            exit_code, stderr_text = client.close_stdin_and_wait()
            assert exit_code == 0
            assert "Traceback" not in stderr_text
        finally:
            client.terminate_cleanup()


# ---------------------------------------------------------------------------
# 3. Live Subprocess `ri eval` Full Command Matrix
# ---------------------------------------------------------------------------


class TestLiveEvalSubprocessMatrix:
    def test_eval_list_tasks_subprocess(self) -> None:
        proc, payload = _run_ri_json("eval", "list-tasks", "--json")
        assert proc.returncode == int(ExitCode.OK), proc.stderr
        assert payload["ok"] is True
        assert payload["data"]["count"] == 5
        assert [t["task_id"] for t in payload["data"]["tasks"]] == [
            "GT-01",
            "GT-02",
            "GT-03",
            "GT-04",
            "GT-05",
        ]

    def test_eval_metrics_pass_fail_closed_and_metrics_only_subprocess(
        self,
        tmp_path: Path,
    ) -> None:
        gold = ["10.1000/a", "10.1000/b", "10.1000/c", "10.1000/d"]
        passing_payload = {
            "trials": {"n": 10, "c": 10, "k": 3, "estimator": "plugin"},
            "citations": {
                "predicted_citations": gold,
                "gold_citations": gold,
                "supported_flags": [True, True, True, True],
                "caught_defects": ["D1", "D2", "D3", "D4", "D5"],
                "total_defects": ["D1", "D2", "D3", "D4", "D5"],
            },
            "judge_calibration": {
                "human_labels": ["SUPPORTED"] * 10 + ["OVERREACH"] * 10 + ["CONTRADICTED"] * 5,
                "judge_labels": ["SUPPORTED"] * 10 + ["OVERREACH"] * 10 + ["CONTRADICTED"] * 5,
            },
            "summary": {
                "mast_failure_rate": 0.01,
            },
        }
        pass_file = tmp_path / "eval_metrics_pass.json"
        write_json(pass_file, passing_payload)

        proc_ok, res_ok = _run_ri_json("eval", "metrics", "--input", str(pass_file), "--json")
        assert proc_ok.returncode == int(ExitCode.OK), proc_ok.stderr
        assert res_ok["ok"] is True
        assert res_ok["data"]["trials"]["pass_at_k"] == pytest.approx(1.0)
        assert res_ok["data"]["trials"]["pass_hat_k"] == pytest.approx(1.0)
        assert res_ok["data"]["citation_metrics"]["citation_precision"] == pytest.approx(1.0)
        assert res_ok["data"]["judge_calibration"]["hard_gate_ready"] is True
        assert res_ok["data"]["l3_gates"]["ok"] is True

        # Failing L3 gate -> fail-closed exit 4, whereas --metrics-only exits 0
        failing_payload = dict(passing_payload, summary={"mast_failure_rate": 0.25})
        fail_file = tmp_path / "eval_metrics_fail.json"
        write_json(fail_file, failing_payload)

        proc_fail, res_fail = _run_ri_json("eval", "metrics", "--input", str(fail_file), "--json")
        assert proc_fail.returncode == int(ExitCode.GATE_BLOCKED)
        assert res_fail["ok"] is False
        assert "mast_failure_rate" in res_fail["data"]["l3_gates"]["failed_gates"]

        proc_only, res_only = _run_ri_json(
            "eval",
            "metrics",
            "--input",
            str(fail_file),
            "--metrics-only",
            "--json",
        )
        assert proc_only.returncode == int(ExitCode.OK), proc_only.stderr
        assert res_only["ok"] is True
        assert res_only["data"]["l3_gates"]["ok"] is False

    def test_eval_mast_subprocess(self, tmp_path: Path) -> None:
        ws_dir = tmp_path / "mast-ws"
        init_proc, _ = _run_ri_json("init", str(ws_dir), "--pack", "journal-article", "--json")
        assert init_proc.returncode == int(ExitCode.OK)

        proc, payload = _run_ri_json("eval", "mast", "--workspace", str(ws_dir), "--json")
        assert proc.returncode == int(ExitCode.OK), proc.stderr
        assert payload["ok"] is True
        assert payload["data"]["ok"] is True
        assert payload["data"]["mast_failure_rate"] == 0.0
        assert payload["data"]["findings"] == []

    def test_eval_parity_subprocess_via_file_and_stdin(self, tmp_path: Path) -> None:
        gates = {
            "CG1_WORKSPACE_VALID": "passed",
            "CG2_SOURCES_VERIFIED": "passed",
            "CG3_EVIDENCE_LINKED": "passed",
            "CG4_CLAIMS_AUDITED": "passed",
            "CG5_PACK_VALIDATED": "passed",
        }
        parity_payload = {
            "runs_by_host": {
                "Claude Code": [
                    {
                        "task_id": "GT-01",
                        "schema_valid": True,
                        "fabricated_dois": 0,
                        "gate_decisions": gates,
                        "quality_score": 94.0,
                        "citation_precision": 0.98,
                        "citation_recall": 0.95,
                    }
                ],
                "OpenAI Codex": [
                    {
                        "task_id": "GT-01",
                        "schema_valid": True,
                        "fabricated_dois": 0,
                        "gate_decisions": gates,
                        "quality_score": 91.5,
                        "citation_precision": 0.96,
                        "citation_recall": 0.93,
                    }
                ],
                "Google Antigravity": [
                    {
                        "task_id": "GT-01",
                        "schema_valid": True,
                        "fabricated_dois": 0,
                        "gate_decisions": gates,
                        "quality_score": 93.0,
                        "citation_precision": 0.97,
                        "citation_recall": 0.94,
                    }
                ],
            }
        }
        parity_file = tmp_path / "parity.json"
        write_json(parity_file, parity_payload)

        proc_file, res_file = _run_ri_json("eval", "parity", "--input", str(parity_file), "--json")
        assert proc_file.returncode == int(ExitCode.OK), proc_file.stderr
        assert res_file["ok"] is True
        assert res_file["data"]["ok"] is True
        assert res_file["data"]["l1_contract_parity"] == pytest.approx(1.0)
        assert res_file["data"]["max_score_spread"] == pytest.approx(2.5)

        # Verify PowerShell-safe --stdin transport produces identical parity result
        proc_stdin, res_stdin = _run_ri_json(
            "eval",
            "parity",
            "--stdin",
            "--json",
            stdin_text=json.dumps(parity_payload),
        )
        assert proc_stdin.returncode == int(ExitCode.OK), proc_stdin.stderr
        assert res_stdin["ok"] is True
        assert res_stdin["data"]["l1_contract_parity"] == pytest.approx(1.0)
        assert res_stdin["data"]["max_score_spread"] == pytest.approx(2.5)

    def test_eval_score_offline_subprocess_pass_and_fail_closed(self, tmp_path: Path) -> None:
        spec = get_task_spec("GT-01")
        valid_sub = {
            "schema_valid": True,
            "predicted_citations": list(spec["gold_citations"]),
            "supported_flags": [True] * len(spec["gold_citations"]),
            "gates_passed": list(spec["required_gates"]),
            "skills_used": list(spec["required_skills"]),
            "checks_passed": list(spec["expected_checks"]),
            "retracted_leaks": 0,
            "synthetic_leaks": 0,
            "mast_failure_rate": 0.0,
            "has_critical_fm3": False,
        }
        sub_file = tmp_path / "gt01_valid.json"
        write_json(sub_file, valid_sub)

        proc_ok, res_ok = _run_ri_json(
            "eval",
            "score-offline",
            "--task-id",
            "GT-01",
            "--input",
            str(sub_file),
            "--json",
        )
        assert proc_ok.returncode == int(ExitCode.OK), proc_ok.stderr
        assert res_ok["ok"] is True
        assert res_ok["data"]["ok"] is True
        assert res_ok["data"]["hard_failures"] == []
        assert res_ok["data"]["quality_score"] >= spec["min_quality_score"]

        # Omitting supported_flags must fail closed with exit 4
        bad_sub = dict(valid_sub)
        del bad_sub["supported_flags"]
        bad_file = tmp_path / "gt01_bad.json"
        write_json(bad_file, bad_sub)

        proc_bad, res_bad = _run_ri_json(
            "eval",
            "score-offline",
            "--task-id",
            "GT-01",
            "--input",
            str(bad_file),
            "--json",
        )
        assert proc_bad.returncode == int(ExitCode.GATE_BLOCKED)
        assert res_bad["ok"] is False
        assert res_bad["data"]["ok"] is False


# ---------------------------------------------------------------------------
# 4. Live Subprocess `ri interop` Round-Trip (Obsidian, Pandoc, Better BibTeX)
# ---------------------------------------------------------------------------


class TestLiveInteropSubprocessRoundTrip:
    def test_obsidian_export_pandoc_bundle_and_bbt_import_subprocesses(
        self,
        tmp_path: Path,
    ) -> None:
        ws_dir = tmp_path / "interop-ws"
        init_proc, _ = _run_ri_json(
            "init",
            str(ws_dir),
            "--pack",
            "tubitak-2209a",
            "--locale",
            "tr",
            "--json",
        )
        assert init_proc.returncode == int(ExitCode.OK), init_proc.stderr
        _seed_verified_workspace(ws_dir)

        # 1. `ri interop obsidian-export`
        obs_dir = tmp_path / "obsidian-vault"
        obs_proc, obs_payload = _run_ri_json(
            "interop",
            "obsidian-export",
            "--workspace",
            str(ws_dir),
            "--out",
            str(obs_dir),
            "--json",
        )
        assert obs_proc.returncode == int(ExitCode.OK), obs_proc.stderr
        assert obs_payload["ok"] is True
        assert obs_payload["data"]["sources_exported"] == 2
        assert obs_payload["data"]["evidence_exported"] == 2
        assert obs_payload["data"]["claims_exported"] == 1
        assert obs_payload["data"]["synthesis_exported"] == 1

        cohen_note_path = obs_dir / "sources" / "Cohen1960Nominal.md"
        claim_note_path = obs_dir / "claims" / "clm-kappa-0001.md"
        assert cohen_note_path.is_file()
        assert claim_note_path.is_file()

        cohen_note = read_text_utf8(cohen_note_path)
        cohen_fm = _parse_yaml_frontmatter(cohen_note)
        assert cohen_fm["citekey"] == "Cohen1960Nominal"
        assert cohen_fm["doi"] == "10.1177/001316446002000104"
        assert cohen_fm["evidence_tier"] == "L1_FULLTEXT_SPAN"
        assert "[[ev-cohen-0001]]" in cohen_note
        assert "[[clm-kappa-0001]]" in cohen_note

        claim_note = read_text_utf8(claim_note_path)
        assert "[[Cohen1960Nominal]]" in claim_note
        assert "[[ev-cohen-0001]]" in claim_note

        # Verify pure LF UTF-8 without BOM across all exported notes
        for written_str in obs_payload["data"]["files_written"]:
            raw = Path(written_str).read_bytes()
            assert not raw.startswith(b"\xef\xbb\xbf")
            assert b"\r" not in raw

        # 2. `ri interop pandoc-bundle`
        draft_md = tmp_path / "manuscript_draft.md"
        write_text_utf8(
            draft_md,
            "# Methodological Note\n\n"
            "Chance-corrected reliability [[Cohen1960Nominal]] and Turkish validation "
            "(Yılmaz, 2024) support deterministic audit trails.\n",
        )
        pandoc_dir = tmp_path / "pandoc-bundle"
        pan_proc, pan_payload = _run_ri_json(
            "interop",
            "pandoc-bundle",
            str(draft_md),
            "--workspace",
            str(ws_dir),
            "--out",
            str(pandoc_dir),
            "--style",
            "apa",
            "--format",
            "docx",
            "--json",
        )
        assert pan_proc.returncode == int(ExitCode.OK), pan_proc.stderr
        assert pan_payload["ok"] is True
        pan_data = pan_payload["data"]
        norm_md_path = Path(pan_data["normalized_markdown"])
        bib_path = Path(pan_data["bibliography_path"])
        manifest_path = Path(pan_data["manifest_path"])
        assert norm_md_path.is_file()
        assert bib_path.is_file()
        assert manifest_path.is_file()
        assert pan_data["bibliography_entries_count"] == 2
        assert "@Cohen1960Nominal" in read_text_utf8(norm_md_path)
        assert "@Yilmaz2024Citation" in read_text_utf8(norm_md_path)
        assert "Cohen1960Nominal" in read_text_utf8(bib_path)

        # 3. `ri interop bbt-import` (file + idempotent deduplication + --stdin)
        bbt_file = tmp_path / "better_bibtex.json"
        bbt_payload = {
            "items": [
                {
                    "id": "Knuth1984Literate",
                    "citation-key": "Knuth1984Literate",
                    "type": "article-journal",
                    "title": "Literate Programming",
                    "author": [{"family": "Knuth", "given": "Donald E."}],
                    "issued": {"date-parts": [[1984]]},
                    "container-title": "The Computer Journal",
                    "DOI": "10.1093/comjnl/27.2.97",
                    "abstract": "Introduces literate programming for human-readable programs.",
                },
                {
                    "id": "Demir2023Tez",
                    "type": "thesis",
                    "title": "Bilimsel Kaynak Doğrulama Yöntemleri",
                    "author": [{"family": "Demir", "given": "Can"}],
                    "issued": {"literal": "2023"},
                    "publisher": "İstanbul Teknik Üniversitesi",
                },
            ]
        }
        write_json(bbt_file, bbt_payload)

        bbt_proc, bbt_res = _run_ri_json(
            "interop",
            "bbt-import",
            "--workspace",
            str(ws_dir),
            "--input",
            str(bbt_file),
            "--save",
            "--json",
        )
        assert bbt_proc.returncode == int(ExitCode.OK), bbt_proc.stderr
        assert bbt_res["ok"] is True
        assert bbt_res["data"]["new_count"] == 2
        assert bbt_res["data"]["saved_count"] == 2

        catalog = Workspace(ws_dir).load_catalog()
        assert len(catalog.sources) == 4
        assert catalog.get_by_citekey("Knuth1984Literate") is not None
        assert catalog.get_by_citekey("Demir2023Tez") is not None

        # Re-importing the exact same payload via --stdin deduplicates both cleanly
        dup_proc, dup_res = _run_ri_json(
            "interop",
            "bbt-import",
            "--workspace",
            str(ws_dir),
            "--stdin",
            "--save",
            "--json",
            stdin_text=json.dumps(bbt_payload),
        )
        assert dup_proc.returncode == int(ExitCode.OK), dup_proc.stderr
        assert dup_res["ok"] is True
        assert dup_res["data"]["input_path"] == "stdin"
        assert dup_res["data"]["new_count"] == 0
        assert dup_res["data"]["duplicates_skipped"] == 2


# ---------------------------------------------------------------------------
# 5. Live Subprocess `ri batch validate|run|status` & Crash-Resume
# ---------------------------------------------------------------------------


class TestLiveBatchSubprocessLifecycle:
    def test_batch_validate_fail_fast_resume_status_and_drift_rejection(
        self,
        tmp_path: Path,
    ) -> None:
        ws_dir = tmp_path / "batch-e2e-ws"
        init_proc, _ = _run_ri_json(
            "init",
            str(ws_dir),
            "--pack",
            "tubitak-2209a",
            "--locale",
            "tr",
            "--json",
        )
        assert init_proc.returncode == int(ExitCode.OK), init_proc.stderr
        ws = _seed_verified_workspace(ws_dir)

        # Inject a retracted source so step 2 (verify_catalog) triggers fail-fast (exit 4)
        catalog = ws.load_catalog()
        catalog.upsert(
            SourceRecord(
                source_id="src-retracted-crash-01",
                citekey="Retracted2023Crash",
                csl=CslItem(
                    id="Retracted2023Crash",
                    type="article-journal",
                    title="Fabricated Benchmark Study",
                    author=[CslAuthor(family="Doe", given="Jane")],
                    issued=CslIssued(date_parts=[[2023]]),
                    DOI="10.1000/retracted-crash-01",
                ),
                identifiers=SourceIdentifiers(doi="10.1000/retracted-crash-01"),
                evidence_tier=EvidenceTier.RETRACTED_BLOCKED,
                lifecycle_status="blocked_retracted",
                verification=SourceVerification(
                    status=VerificationStatus.RETRACTED_BLOCKED,
                    retraction_status="retracted",
                    retraction_reason="Editorial retraction for fabricated data",
                    sources_consulted=["retraction_watch_offline"],
                ),
                files=SourceFiles(ingest_method="abstract_only"),
            )
        )
        ws.save_catalog(catalog)

        spec_dict: dict[str, Any] = {
            "schema_version": "2.0.0",
            "batch_name": "e2e-crash-resume",
            "fail_fast": True,
            "steps": [
                {"step_id": "step-index", "kind": "rebuild_index"},
                {
                    "step_id": "step-verify",
                    "kind": "verify_catalog",
                    "params": {"offline": True},
                },
                {"step_id": "step-gates", "kind": "check_gates", "params": {"strict": False}},
                {"step_id": "step-privacy", "kind": "check_privacy"},
            ],
        }
        spec_file = tmp_path / "batch_spec.yaml"
        write_text_utf8(spec_file, yaml.safe_dump(spec_dict, sort_keys=False))

        # 1. `ri batch validate`
        val_proc, val_res = _run_ri_json(
            "batch",
            "validate",
            "--spec",
            str(spec_file),
            "--workspace",
            str(ws_dir),
            "--json",
        )
        assert val_proc.returncode == int(ExitCode.OK), val_proc.stderr
        assert val_res["ok"] is True
        assert val_res["data"]["valid"] is True
        assert val_res["data"]["steps_count"] == 4
        assert len(val_res["data"]["spec_sha256"]) == 64

        # 2. `ri batch run` -> fail-fast halts on retracted source, checkpoint persisted
        run_id = "e2e-run-001"
        fail_proc, fail_res = _run_ri_json(
            "batch",
            "run",
            "--spec",
            str(spec_file),
            "--workspace",
            str(ws_dir),
            "--run-id",
            run_id,
            "--json",
            timeout=45.0,
        )
        assert fail_proc.returncode == int(ExitCode.GATE_BLOCKED)
        assert fail_res["ok"] is False
        assert fail_res["data"]["status"] == "failed"

        cp_file = ws_dir / ".research" / "batch-runs" / f"{run_id}.json"
        assert cp_file.is_file()
        steps_by_id = {s["step_id"]: s for s in fail_res["data"]["steps"]}
        assert steps_by_id["step-index"]["status"] == "passed"
        assert steps_by_id["step-verify"]["status"] == "failed"
        assert steps_by_id["step-gates"]["status"] == "skipped"
        assert steps_by_id["step-privacy"]["status"] == "skipped"

        # 3. `ri batch status --run-id` inspects persisted failed checkpoint
        st_fail_proc, st_fail_res = _run_ri_json(
            "batch",
            "status",
            "--workspace",
            str(ws_dir),
            "--run-id",
            run_id,
            "--json",
        )
        assert st_fail_proc.returncode == int(ExitCode.OK), st_fail_proc.stderr
        assert st_fail_res["data"]["run"]["run_id"] == run_id
        assert st_fail_res["data"]["run"]["status"] == "failed"

        # 4. Remove retracted source and resume -> step-index skipped from checkpoint, rest pass!
        fixed_catalog = ws.load_catalog()
        fixed_catalog.sources = [
            s for s in fixed_catalog.sources if s.source_id != "src-retracted-crash-01"
        ]
        ws.save_catalog(fixed_catalog)

        res_proc, res_payload = _run_ri_json(
            "batch",
            "run",
            "--spec",
            str(spec_file),
            "--workspace",
            str(ws_dir),
            "--run-id",
            run_id,
            "--resume",
            "--json",
            timeout=45.0,
        )
        assert res_proc.returncode == int(ExitCode.OK), res_proc.stderr
        assert res_payload["ok"] is True
        assert res_payload["data"]["status"] == "passed"
        assert res_payload["data"]["resumed"] is True
        assert res_payload["data"]["resumed_step_ids"] == ["step-index"]
        assert all(s["status"] == "passed" for s in res_payload["data"]["steps"])

        # 5. `ri batch status` (listing all runs) matches resumed passed state
        st_all_proc, st_all_res = _run_ri_json(
            "batch",
            "status",
            "--workspace",
            str(ws_dir),
            "--json",
        )
        assert st_all_proc.returncode == int(ExitCode.OK), st_all_proc.stderr
        assert st_all_res["data"]["count"] == 1
        assert st_all_res["data"]["latest"]["run_id"] == run_id
        assert st_all_res["data"]["latest"]["status"] == "passed"

        # 6. Spec drift on --resume fails closed (exit 2, BATCH_SPEC_DRIFT)
        drifted_spec = dict(spec_dict, fail_fast=False)
        drifted_file = tmp_path / "batch_spec_drifted.yaml"
        write_text_utf8(drifted_file, yaml.safe_dump(drifted_spec, sort_keys=False))

        drift_proc, drift_res = _run_ri_json(
            "batch",
            "run",
            "--spec",
            str(drifted_file),
            "--workspace",
            str(ws_dir),
            "--run-id",
            run_id,
            "--resume",
            "--json",
            timeout=45.0,
        )
        assert drift_proc.returncode == int(ExitCode.USAGE_ERROR)
        assert drift_res["ok"] is False
        assert drift_res["errors"][0]["code"] == "BATCH_SPEC_DRIFT"


# ---------------------------------------------------------------------------
# 6. Live Subprocess `ri migrate-legacy` E2E + SHA-256 Provenance Chain Check
# ---------------------------------------------------------------------------


class TestLiveMigrateLegacySubprocess:
    def test_migrate_legacy_out_doctor_privacy_and_provenance_chain(
        self,
        tmp_path: Path,
    ) -> None:
        legacy_dir = _build_legacy_v01_fixture(tmp_path / "legacy-2209a")
        new_ws = tmp_path / "migrated-v2-ws"

        # Dry-run leaves target directory absent
        dry_proc, dry_res = _run_ri_json(
            "migrate-legacy",
            str(legacy_dir),
            "--out",
            str(new_ws),
            "--dry-run",
            "--json",
        )
        assert dry_proc.returncode == int(ExitCode.OK), dry_proc.stderr
        assert dry_res["ok"] is True
        assert dry_res["data"]["dry_run"] is True
        assert not new_ws.exists()

        # Real migration subprocess
        mig_proc, mig_res = _run_ri_json(
            "migrate-legacy",
            str(legacy_dir),
            "--out",
            str(new_ws),
            "--json",
        )
        assert mig_proc.returncode == int(ExitCode.OK), mig_proc.stderr
        assert mig_res["ok"] is True
        counts = mig_res["data"]["counts"]
        assert counts["sources"] == 2
        assert counts["evidence_units"] == 1
        assert counts["provenance_events"] == 3  # 2 legacy AI log rows + 1 legacy_migration event
        assert counts["search_history_entries"] == 1
        assert mig_res["data"]["skipped_legacy_cache"] is True
        assert not (new_ws / "sources" / "cache").exists()

        # Migrated workspace passes `ri doctor --workspace <new_ws> --json`
        doc_proc, doc_res = _run_ri_json(
            "doctor",
            "--workspace",
            str(new_ws),
            "--json",
        )
        assert doc_proc.returncode == int(ExitCode.OK), doc_proc.stderr
        assert doc_res["ok"] is True

        # Migrated workspace passes `ri check privacy` (zero leaked email/secret)
        priv_proc, priv_res = _run_ri_json(
            "check",
            "privacy",
            "--workspace",
            str(new_ws),
            "--json",
        )
        assert priv_proc.returncode == int(ExitCode.OK), priv_proc.stderr
        assert priv_res["ok"] is True
        assert "test.student@example.edu" not in read_text_utf8(
            new_ws / "logs" / "provenance.jsonl"
        )

        # Wave 5.2 fix verification: hash-chained provenance is cryptographically valid!
        chain_report = verify_provenance_chain(Workspace(new_ws))
        assert chain_report["ok"] is True
        assert chain_report["exit_code"] == int(ExitCode.OK)
        assert chain_report["events_total"] == 3
        assert chain_report["chained_events"] == 3
        assert chain_report["legacy_unchained_events"] == 0
        assert chain_report["errors"] == []
        assert isinstance(chain_report["head_sha256"], str)
        assert len(chain_report["head_sha256"]) == 64


# ---------------------------------------------------------------------------
# 7. Live Subprocess `ri build-plugins`, `ri completion`, & `ri cache`
# ---------------------------------------------------------------------------


class TestLiveBuildPluginsCompletionAndCache:
    def test_build_plugins_subprocess_zero_symlinks_and_full_bundles(
        self,
        tmp_path: Path,
    ) -> None:
        plug_dir = tmp_path / "dist-plugins"
        proc, payload = _run_ri_json(
            "build-plugins",
            "--out",
            str(plug_dir),
            "--json",
            cwd=REPO_ROOT,
        )
        assert proc.returncode == int(ExitCode.OK), proc.stderr
        assert payload["ok"] is True
        assert payload["data"]["skills_count"] == 16
        assert payload["data"]["roles_count"] == 6

        agent_dir = plug_dir / "agent-plugin"
        claude_dir = plug_dir / "claude-plugin"
        sha_manifest = plug_dir / "manifest.sha256.json"
        assert sha_manifest.is_file()

        for bundle_dir in (agent_dir, claude_dir):
            assert (bundle_dir / "skills").is_dir()
            assert len([p for p in (bundle_dir / "skills").iterdir() if p.is_dir()]) == 16
            assert (bundle_dir / "agents").is_dir()
            assert (bundle_dir / "AGENTS.md").is_file()
            assert (bundle_dir / "mcp_config.json").is_file()

        assert (agent_dir / "plugin.json").is_file()
        assert (agent_dir / "agents" / "codex").is_dir()
        assert (agent_dir / "codex" / "mcp_research_intel.toml").is_file()
        assert (claude_dir / ".claude-plugin" / "plugin.json").is_file()
        assert (claude_dir / ".claude-plugin" / "marketplace.json").is_file()
        assert (claude_dir / ".mcp.json").is_file()

        # Strict zero-symlink guarantee across the entire output tree
        symlinks = [p for p in plug_dir.rglob("*") if p.is_symlink()]
        assert symlinks == [], f"Unexpected symlinks in plugin bundles: {symlinks}"

        manifest_data = json.loads(read_text_utf8(sha_manifest))
        assert manifest_data["manifest_sha256"] == payload["data"]["manifest_sha256"]

    def test_completion_bash_zsh_powershell_subprocesses(self, tmp_path: Path) -> None:
        bash_proc = _run_subprocess(_ri_command("completion", "bash"))
        assert bash_proc.returncode == int(ExitCode.OK), bash_proc.stderr
        assert "_ri_completions()" in bash_proc.stdout
        assert "complete -o default -F _ri_completions ri" in bash_proc.stdout
        assert "Traceback" not in bash_proc.stderr

        # Pipe check via `bash -n` when bash is available on POSIX hosts
        bash_bin = shutil.which("bash") if sys.platform != "win32" else None
        if bash_bin is not None:
            syntax_proc = _run_subprocess([bash_bin, "-n"], stdin_text=bash_proc.stdout)
            assert syntax_proc.returncode == 0, (
                f"Generated bash completion failed bash -n: {syntax_proc.stderr}"
            )

        zsh_proc = _run_subprocess(_ri_command("completion", "zsh"))
        assert zsh_proc.returncode == int(ExitCode.OK), zsh_proc.stderr
        assert zsh_proc.stdout.startswith("#compdef ri")
        assert "_ri()" in zsh_proc.stdout

        ps_out = tmp_path / "ri-completion.ps1"
        ps_proc, ps_payload = _run_ri_json(
            "completion",
            "powershell",
            "--out",
            str(ps_out),
            "--json",
        )
        assert ps_proc.returncode == int(ExitCode.OK), ps_proc.stderr
        assert ps_payload["ok"] is True
        assert ps_out.is_file()
        assert "Register-ArgumentCompleter -Native -CommandName 'ri'" in read_text_utf8(ps_out)

    def test_cache_status_and_prune_dry_run_and_live_subprocesses(
        self,
        tmp_path: Path,
    ) -> None:
        ws_dir = tmp_path / "cache-ws"
        init_proc, _ = _run_ri_json("init", str(ws_dir), "--pack", "journal-article", "--json")
        assert init_proc.returncode == int(ExitCode.OK), init_proc.stderr

        cache_dir = ws_dir / ".research" / "cache"
        cache_dir.mkdir(parents=True, exist_ok=True)

        now = datetime.now(UTC)
        old_ts = (now - timedelta(days=14)).isoformat().replace("+00:00", "Z")
        fresh_ts = (now - timedelta(hours=2)).isoformat().replace("+00:00", "Z")

        old_entry = cache_dir / ("1" * 64 + ".json")
        fresh_entry = cache_dir / ("2" * 64 + ".json")
        rw_csv = cache_dir / "retraction_watch.csv"

        write_json(
            old_entry,
            {
                "url": "https://api.crossref.org/works/10.1000/old",
                "status_code": 200,
                "fetched_utc": old_ts,
                "body": {"ok": True},
            },
        )
        write_json(
            fresh_entry,
            {
                "url": "https://api.crossref.org/works/10.1000/fresh",
                "status_code": 200,
                "fetched_utc": fresh_ts,
                "etag": '"abc123"',
                "body": {"ok": True},
            },
        )
        write_text_utf8(rw_csv, "Record ID,Title,OriginalPaperDOI\n1,Sample,10.1000/ret\n")

        # 1. `ri cache status --json`
        st_proc, st_res = _run_ri_json("cache", "status", "--workspace", str(ws_dir), "--json")
        assert st_proc.returncode == int(ExitCode.OK), st_proc.stderr
        assert st_res["ok"] is True
        assert st_res["data"]["entry_count"] == 2
        assert st_res["data"]["etag_entries"] == 1
        assert st_res["data"]["non_cache_files"] == 1

        # 2. `ri cache prune --older-than-days 7 --dry-run --json` (preserves everything on disk)
        dry_proc, dry_res = _run_ri_json(
            "cache",
            "prune",
            "--workspace",
            str(ws_dir),
            "--older-than-days",
            "7",
            "--dry-run",
            "--json",
        )
        assert dry_proc.returncode == int(ExitCode.OK), dry_proc.stderr
        assert dry_res["ok"] is True
        assert dry_res["data"]["dry_run"] is True
        assert dry_res["data"]["pruned_count"] == 1
        assert dry_res["data"]["pruned_files"] == [old_entry.name]
        assert old_entry.is_file()
        assert fresh_entry.is_file()
        assert rw_csv.is_file()

        # 3. Live prune removes only expired entry and preserves fresh entry + non-cache CSV
        live_proc, live_res = _run_ri_json(
            "cache",
            "prune",
            "--workspace",
            str(ws_dir),
            "--older-than-days",
            "7",
            "--json",
        )
        assert live_proc.returncode == int(ExitCode.OK), live_proc.stderr
        assert live_res["ok"] is True
        assert live_res["data"]["dry_run"] is False
        assert live_res["data"]["pruned_count"] == 1
        assert live_res["data"]["remaining_entries"] == 1
        assert live_res["data"]["non_cache_files_preserved"] == 1
        assert not old_entry.exists()
        assert fresh_entry.is_file()
        assert rw_csv.is_file()
