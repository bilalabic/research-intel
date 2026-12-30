# Security Policy

**Research Intelligence Kit (`research-intel`)** treats security and scientific integrity as fail-closed system invariants (`exit_code = 4` on integrity or security gate failure).

---

## 1. Supported Versions

| Version | Security Support Status | Notes |
| :--- | :--- | :--- |
| `2.4.x` | **Supported** | Current release — active security fixes, CycloneDX SBOM & SLSA build provenance |
| `2.3.x` | Maintenance (security only) | Upgrade to `2.4.x` (`SCHEMA_VERSION = "2.0.0"` compatible) |
| `<= 2.2.x` | End of life | Upgrade to `2.4.x` |

---

## 2. Reporting a Vulnerability

**Please do not report security vulnerabilities through public GitHub issues, discussions, or pull requests.**

Report suspected vulnerabilities privately using **GitHub Security Advisories**:

- **Private Advisory Portal:** `https://github.com/bilalabic/research-intel/security/advisories/new`

Include in your report:

1. Affected component, CLI command, or module path (e.g., `src/research_intel/core/security.py`, `src/research_intel/core/http_transport.py`, `mcp/transports.py`).
2. Affected version (`ri --version`) and OS / Python version.
3. Minimal offline reproduction steps or proof-of-concept payload.
4. Impact assessment (e.g., SSRF bypass, path traversal, secret exposure, prompt-injection escape, gate bypass).

### Response Targets

- **Initial acknowledgment:** within **72 hours**
- **Triage & severity confirmation:** within **7 days**
- **Remediation plan or patch release:** targeted within **14 days** for High/Critical issues

---

## 3. Threat Model & Fail-Closed Security Invariants

`research-intel` processes untrusted academic documents (PDFs, JATS/GROBID XML, DOCX, BibTeX/RIS, CSV/XLSX), queries remote scholarly APIs, and exposes a local MCP `2026-07-28` server for AI host agents. Layer 0 enforces the following deterministic defenses:

### 3.1 Secret & PII Hygiene

- Optional credentials (`OPENALEX_API_KEY`, `S2_API_KEY`, `ZOTERO_API_KEY`, `RI_MCP_AUTH_TOKEN`) are read strictly from environment variables and transmitted only via approved HTTP headers (`Authorization: Bearer`, `x-api-key`) to allowlisted HTTPS origins.
- Secrets are **never** placed in query URLs, cached under `.research/cache/`, printed to `stderr`, emitted in MCP task responses (`redact_recursive`), or written to `logs/provenance.jsonl`.
- `ri check privacy` scans drafts, DOCX comments/footnotes/endnotes, and provenance logs for PII (including delimited TCKN, emails, phone numbers, and secret token patterns).

### 3.2 Network, SSRF & DNS-Rebinding Defense

- All outbound academic API requests traverse `PinnedPublicTransport` / `PinnedPublicBackend` (`src/research_intel/core/http_transport.py`, `src/research_intel/core/security.py`, `src/research_intel/discovery/http_client.py`), which performs single-lookup public-IP validation and pins the TCP connection to the validated IP while preserving TLS SNI and `Host` headers (eliminating DNS-rebinding TOCTOU).
- Private/loopback/link-local IPv4 & IPv6 ranges are blocked (except explicit local Zotero loopback `127.0.0.1:23119`), HTTPS-to-HTTP downgrades are rejected, and sensitive headers are stripped across cross-origin redirects.
- Ethical discovery boundaries (`ADR-010`) permanently forbid HTML scraping and block automated harvesting of `tez.yok.gov.tr`.

### 3.3 Filesystem, Path Traversal & Symlink Containment

- All workspace, pack, and asset paths pass through `resolve_safe_path()` blocking `..` escapes, POSIX backslash escapes (`..\`), NUL bytes, and Windows NTFS reserved device names (`CON`, `NUL`, `PRN`, `AUX`, `COM1`–`COM9`, `LPT1`–`LPT9`).
- Symlinks are forbidden across skill roots, Domain Packs, plugin bundles, and Hijacked Journal CSV overlays (`CI-G2`, fail-closed `PathEscapeError`).

### 3.4 Untrusted Document & Parser Hardening

- **PDF Hidden-Text Prompt-Injection Stripping:** `src/research_intel/ingest/pdf_light.py` deterministically strips white-on-white text, `<1pt` invisible font runs, and PDF text-rendering mode `Tr=3` invisible streams while emitting `PDF_HIDDEN_TEXT_INJECTION_DETECTED` warnings.
- **Resource & Injection Bounds:** `_NoAliasSafeLoader` blocks YAML alias/DAG expansion bombs; GROBID XML parsing blocks XXE (including UTF-16 BOM payloads); OOXML archives enforce zip-bomb expansion limits; declarative pack regexes enforce static ReDoS bounds (`compile_safe_regex`); CSV/XLSX exports neutralize spreadsheet formula injection (CWE-1236).
- **Zero User Code Execution in Custom Packs:** Declarative custom packs under `.research/packs/` or `~/.research-intel/packs/` are validated purely via JSON against `ALLOWED_VALIDATOR_ENTRY_POINTS` (`research_intel.packs.declarative:validate_declarative_pack`) — arbitrary Python entry points fail closed.

### 3.5 Sandbox Boundaries, Review Packets & Provenance Integrity

- Disposable runtime state (caches, SQLite FTS5 index, review packets, batch checkpoints) is confined strictly under git-ignored `<workspace>/.research/`.
- Subagent roles split into `read_only_cli` and `packet_write_cli` (writes restricted to `.research/`, forbidding `edit_file`/`Edit`).
- Review packets (`.research/{screening,entailment,citation_context,drift}/`) are SHA-256 tamper-sealed and verified with constant-time `hmac.compare_digest`.
- `logs/provenance.jsonl` maintains a SHA-256 hash chain (`chain_prev_sha256` / `chain_event_sha256`) audited by `ri check all --strict`.

### 3.6 MCP `2026-07-28` Transport Security

- `ri mcp serve` pins every operation to an explicit `--workspace-root` boundary (`WORKSPACE_BOUNDARY_VIOLATION` on escape).
- Streamable HTTP (`POST /mcp`) enforces localhost binding by default, `Host`/`Origin` validation, `SEP-2243` `Mcp-Method`/`Mcp-Name` header checks, optional OAuth 2.1 Bearer verification (`--require-auth` + RFC 9728 `/.well-known/oauth-protected-resource`), and rejects query-string tokens and deprecated legacy `2024-11-05` SSE.
- Offline MCP Apps UI (`ui://research-intel/evidence-explorer`) enforces `default-src 'none'` CSP with zero external CDN dependencies.
