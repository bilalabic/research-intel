"""Canonical research workspace discovery, initialization, and typed store I/O."""

from __future__ import annotations

import contextlib
import re
import shutil
from collections.abc import Iterator, Sequence
from pathlib import Path
from typing import TYPE_CHECKING, Any

from research_intel.core.io_utils import read_text_utf8, workspace_file_lock, write_text_utf8
from research_intel.core.security import resolve_safe_path
from research_intel.core.text import fold_tr
from research_intel.schemas.common import (
    GateState,
    Locale,
    SkillDistributionMode,
    utc_now_iso,
)

if TYPE_CHECKING:
    from research_intel.schemas.catalog import SourceCatalog
from research_intel.schemas.state import (
    CapabilityGatesMap,
    GateCheckResult,
    PackStageState,
    WorkflowState,
)
from research_intel.schemas.workspace import (
    ActivePackRef,
    PrivacyPolicy,
    ProjectType,
    WorkspaceConfig,
)

DEFAULT_PACK_RULES: dict[str, str] = {
    "tubitak-2209a": "rules/2209a-2026.json",
    "journal-article": "rules/imrad-styles.json",
    "literature-review": "rules/prisma-2020.json",
    "thesis": "rules/thesis-structure.json",
    "grant-proposal": "rules/grant-generic.json",
}

_WORKSPACE_GITIGNORE = """# Disposable and privacy-isolated Research Intelligence layer
.research/

# Local secrets, environment files, and private keys (NEVER commit)
.env
.env.*
*.pem
*.key

# Copyrighted local PDFs and raw private datasets
sources/pdfs/
data/raw/

# Python / editor artifacts
.venv/
__pycache__/
*.py[cod]
.pytest_cache/
.ruff_cache/
.DS_Store
Thumbs.db
"""

_WORKSPACE_GITATTRIBUTES = """# Enforce pure LF line endings for cross-platform & CI-G8 hygiene
* text=auto eol=lf
*.md text eol=lf
*.json text eol=lf
*.jsonl text eol=lf
*.yaml text eol=lf
*.yml text eol=lf
*.bib text eol=lf
*.py text eol=lf
*.ps1 text eol=crlf
"""


def default_title_for_locale(locale: Locale) -> str:
    """Return a clean localized default project title when ``--title`` is omitted."""
    return "Araştırma Projesi" if locale == "tr" else "Research Intelligence Project"


def slugify_workspace_id(raw: str) -> str:
    """Convert arbitrary text or folder name into a valid schema v2.0 kebab-case workspace_id."""
    folded = fold_tr(raw, ascii_fold=True)
    slug = re.sub(r"[^a-z0-9]+", "-", folded).strip("-")
    slug = re.sub(r"-{2,}", "-", slug)
    if len(slug) < 2:
        slug = "research-workspace"
    return slug[:64].rstrip("-")


def _md_safe_inline(text: str) -> str:
    """Collapse newlines and escape pipes so user titles never break Markdown headings/tables."""
    return " ".join(text.splitlines()).strip().replace("|", r"\|")


def _render_agents_md(config: WorkspaceConfig, *, stages: Sequence[str] = ()) -> str:
    pack = config.active_pack
    stages_str = " -> ".join(stages) if stages else "-"
    safe_title = _md_safe_inline(config.title)
    if config.locale == "tr":
        return f"""# Araştırma Çalışma Alanı Talimatları (`{config.workspace_id}`)

- **Başlık:** {safe_title}
- **Aktif Paket:** `{pack.pack_id}` (`v{pack.pack_version}`, `{pack.rules_file}`)
- **Aşamalar:** {stages_str}
- **Dil (`locale`):** `{config.locale}` · **Proje Türü:** `{config.project_type}`
- **Skill Dağıtım Modu:** `{config.skill_distribution_mode}`

## Çalışma Kuralları

1. **Önce Deterministik Çekirdek (Layer 0):** Doğrulama, ayrıştırma, eleştirel değerlendirme
   (`ri appraisal`), istatistik/meta-analiz (`ri stats meta`), bütüncül denetim
   (`ri check all --strict --json`) ve dışa aktarımları `ri <cmd> --json` ile yürütün
   (rehberli adımlar için `ri quickstart`).
2. **PowerShell 5.1 UTF-8 Güvenliği:** Yapılandırılmış JSON/YAML yüklerini her zaman
   `--input <file.json>` veya `--stdin` üzerinden verin (satır içi ham JSON kullanmayın).
3. **Fail-Closed Kanıt Disiplini:** `UNVERIFIED_BLOCKED` veya `RETRACTED_BLOCKED` kaynaklara
   asla atıf yapmayın. `L1_FULLTEXT_SPAN`, `L2_ABSTRACT_ONLY` ve `L3_METADATA_CITED`
   etiketlerini koruyun.
4. **Gizlilik ve Sır Sınırı:** Kanonik proje dosyaları `workspace.json`,
   `state/workflow.json`, `sources/catalog.json`, `knowledge/*.jsonl` ve
   `logs/provenance.jsonl` içindedir (sıfır API anahtarı, e-posta, PII veya ham istem).
   Geçici önbellekler, indeksler ve inceleme paketleri `.research/` içinde kalır (git-ignored).
5. **Proje Belgeleri:** Çalışma özeti için `README.md`, araştırma planı için
   `RESEARCH_PLAN.md`, karar ve açık sorular için `logs/decisions.md` ile
   `logs/open-questions.md` dosyalarını güncel tutun.
"""
    return f"""# Research Workspace Instructions (`{config.workspace_id}`)

- **Title:** {safe_title}
- **Active Pack:** `{pack.pack_id}` (`v{pack.pack_version}`, `{pack.rules_file}`)
- **Stages:** {stages_str}
- **Locale:** `{config.locale}` · **Project Type:** `{config.project_type}`
- **Skill Distribution Mode:** `{config.skill_distribution_mode}`

## Operating Rules

1. **Deterministic Kernel First (Layer 0):** Run verification, ingestion, critical appraisal
   (`ri appraisal`), statistics/meta-analysis (`ri stats meta`), full integrity audits
   (`ri check all --strict --json`), and exports via `ri <cmd> --json` (run `ri quickstart`
   for guided next steps).
2. **PowerShell 5.1 UTF-8 Safety:** Always pass structured JSON/YAML payloads via
   `--input <file.json>` or `--stdin` (never raw inline JSON CLI arguments).
3. **Fail-Closed Evidence Discipline:** Never cite `UNVERIFIED_BLOCKED` or
   `RETRACTED_BLOCKED` sources. Preserve `L1_FULLTEXT_SPAN`, `L2_ABSTRACT_ONLY`, and
   `L3_METADATA_CITED` evidence tier labels.
4. **Privacy & Secret Boundary:** Canonical files live in `workspace.json`,
   `state/workflow.json`, `sources/catalog.json`, `knowledge/*.jsonl`, and
   `logs/provenance.jsonl` (zero secrets, emails, PII, or raw prompts). Disposable caches,
   indexes, and review packets stay inside `.research/` (git-ignored).
5. **Project Charter & Logs:** Keep `README.md`, `RESEARCH_PLAN.md`, `logs/decisions.md`,
   and `logs/open-questions.md` up to date throughout the study.
"""


def _render_workspace_readme_md(
    config: WorkspaceConfig,
    *,
    display_name: str,
    stages: Sequence[str] = (),
) -> str:
    pack = config.active_pack
    stages_str = " -> ".join(stages) if stages else "-"
    safe_title = _md_safe_inline(config.title)
    first_stage = stages[0] if stages else None
    pack_check_cmd = (
        f"ri pack check --stage {first_stage} --strict --json"
        if first_stage
        else "ri pack check --strict --json"
    )
    pack_line = f"{display_name} (`{pack.pack_id}` `v{pack.pack_version}`, `{pack.rules_file}`)"
    if config.locale == "tr":
        return f"""# {safe_title}

- **Çalışma Alanı Kimliği:** `{config.workspace_id}`
- **Aktif Domain Pack:** {pack_line}
- **Aşamalar:** {stages_str}
- **Dil (`locale`):** `{config.locale}` · **Proje Türü:** `{config.project_type}`

## Klasör Sözleşmesi

| Yol | Amaç |
| :--- | :--- |
| `workspace.json` | Kanonik çalışma alanı yapılandırması ve paket ayarları |
| `state/workflow.json` | Kalite kapıları (`CG1`..`CG5`) ve aktif paket aşaması |
| `RESEARCH_PLAN.md` | Araştırma soruları, hipotezler, yöntem, etik ve sapma günlüğü |
| `AGENTS.md` / `CLAUDE.md` | Yapay zeka ajanları için deterministik çalışma kuralları |
| `sources/` | Kaynak kataloğu (`catalog.json`) ve yerel PDF arşivi (`pdfs/`) |
| `knowledge/` | Kanıtlar (`evidence.jsonl`), iddialar (`claims.jsonl`), `synthesis/` |
| `analysis/` | Tekrarlanabilir istatistik, meta-analiz ve görselleştirme betikleri |
| `outputs/` | Taslaklar (`drafts/`), şablonlar (`templates/`) ve nihai teslimatlar |
| `logs/` | Köken günlüğü (`provenance.jsonl`), `decisions.md`, `open-questions.md` |
| `.research/` | Geçici önbellek, FTS5 indeksi ve denetim paketleri (git-ignored) |

## Çekirdek Kalite Kapıları (`CG1`..`CG5`)

1. `CG1_WORKSPACE_VALID` — `workspace.json` ve `state/workflow.json` şema doğrulaması.
2. `CG2_SOURCES_VERIFIED` — `sources/catalog.json` doğrulandı, engelli kaynak yok,
   `L1`/`L2`/`L3` katmanları açık.
3. `CG3_EVIDENCE_LINKED` — `knowledge/evidence.jsonl` kayıtları doğrulanmış `source_id`
   ve konum çapalarına bağlı.
4. `CG4_CLAIMS_AUDITED` — `knowledge/claims.jsonl` yetim iddia içermez, Layer B
   gerektirme ve çapraz tutarlılık denetimi geçti.
5. `CG5_PACK_VALIDATED` — Aktif Domain Pack kuralları, gizlilik taraması ve AI/ÜYZ
   beyanı doğrulandı.

## İlk Gün Hızlı Başlangıç (`ri` CLI)

```bash
ri doctor
ri status
ri quickstart
ri discover search "<sorgu>" --save --json
ri verify catalog --json
ri appraisal list --json
ri stats meta --input analysis/meta-input.json --json
{pack_check_cmd}
ri check all --strict --json
```

## Güvenlik ve Gizlilik Sınırları

- API anahtarlarını (`OPENALEX_API_KEY`, `S2_API_KEY`, `ZOTERO_API_KEY`,
  `RI_MCP_AUTH_TOKEN`) yalnızca ortam değişkenlerinde tutun; `.env`, `*.pem`, `*.key`
  ve `.research/` dizinini sürüm kontrolüne asla eklemeyin.
- Telifli PDF dosyaları `sources/pdfs/`, ham özel veriler `data/raw/` altında kalır
  (git-ignored).
- `UNVERIFIED_BLOCKED` veya `RETRACTED_BLOCKED` kaynakları asla bulgu veya metin içi
  atıf olarak kullanmayın.
"""
    return f"""# {safe_title}

- **Workspace ID:** `{config.workspace_id}`
- **Active Domain Pack:** {pack_line}
- **Workflow Stages:** {stages_str}
- **Locale:** `{config.locale}` · **Project Type:** `{config.project_type}`

## Workspace Folder Contract

| Path | Purpose |
| :--- | :--- |
| `workspace.json` | Canonical workspace configuration and Domain Pack settings |
| `state/workflow.json` | Capability Gates (`CG1`..`CG5`) and active pack stage tracking |
| `RESEARCH_PLAN.md` | Study charter: RQs, hypotheses, methods, ethics, deviations |
| `AGENTS.md` / `CLAUDE.md` | Deterministic kernel instructions for coding/research agents |
| `sources/` | Verified catalog (`catalog.json`) and local PDFs (`pdfs/`) |
| `knowledge/` | Anchored `evidence.jsonl`, `claims.jsonl`, and `synthesis/` |
| `analysis/` | Reproducible statistics, meta-analysis, and plot scripts |
| `outputs/` | Manuscript drafts (`drafts/`), templates, final deliverables |
| `logs/` | Provenance (`provenance.jsonl`), `decisions.md`, `open-questions.md` |
| `.research/` | Disposable caches, FTS5 index, review packets (git-ignored) |

## Core Capability Gates (`CG1`..`CG5`)

1. `CG1_WORKSPACE_VALID` — Valid `workspace.json` and `state/workflow.json`.
2. `CG2_SOURCES_VERIFIED` — `sources/catalog.json` verified with zero blocked sources
   and explicit `L1`/`L2`/`L3` tiers.
3. `CG3_EVIDENCE_LINKED` — `knowledge/evidence.jsonl` anchored to verified `source_id`
   entries.
4. `CG4_CLAIMS_AUDITED` — `knowledge/claims.jsonl` linked (zero orphans), Layer B
   entailment passed, cross-doc consistent.
5. `CG5_PACK_VALIDATED` — Active Domain Pack validators pass, privacy scan clean, AI
   disclosure exported.

## Day-1 Quickstart (`ri` CLI)

```bash
ri doctor
ri status
ri quickstart
ri discover search "<query>" --save --json
ri verify catalog --json
ri appraisal list --json
ri stats meta --input analysis/meta-input.json --json
{pack_check_cmd}
ri check all --strict --json
```

## Security & Privacy Guardrails

- Keep API credentials (`OPENALEX_API_KEY`, `S2_API_KEY`, `ZOTERO_API_KEY`,
  `RI_MCP_AUTH_TOKEN`) strictly in environment variables; never commit `.env`, `*.pem`,
  `*.key`, or `.research/`.
- Keep copyrighted PDFs in `sources/pdfs/` and raw private datasets in `data/raw/`
  (git-ignored).
- Never cite `UNVERIFIED_BLOCKED` or `RETRACTED_BLOCKED` sources; preserve honest
  `L1`/`L2`/`L3` evidence tier labels.
"""


def _render_research_plan_md(
    config: WorkspaceConfig,
    *,
    display_name: str,
    stages: Sequence[str] = (),
) -> str:
    pack = config.active_pack
    stages_str = " -> ".join(stages) if stages else "-"
    safe_title = _md_safe_inline(config.title)
    if config.locale == "tr":
        stage_checklist = (
            "\n".join(f"- [ ] Aşama `{st}` tamamlandı" for st in stages)
            if stages
            else "- [ ] Aktif paket aşamaları tanımlandı"
        )
        return f"""# Araştırma Planı ve Çalışma Sözleşmesi — {safe_title}

> Bu belge FAIR4RS, TIER Protocol 4.0, OSF ön-kayıt ve The Turing Way ilkeleri
> doğrultusunda çalışma başlangıcında doldurulur; protokol sapmaları şeffaf biçimde
> kaydedilir.

## 1. Proje Kimliği

| Alan | Değer |
| :--- | :--- |
| Çalışma Alanı Kimliği | `{config.workspace_id}` |
| Başlık | {safe_title} |
| Aktif Domain Pack | {display_name} (`{pack.pack_id}` `v{pack.pack_version}`) |
| Kural Dosyası | `{pack.rules_file}` |
| Aşamalar | {stages_str} |
| Dil / Proje Türü | `{config.locale}` / `{config.project_type}` |
| Oluşturulma Tarihi (UTC) | `{config.created_at}` |

## 2. Araştırma Soruları, Hipotezler ve Değişkenler

- **Ana Araştırma Sorusu (RQ1):** (Net ve ölçülebilir biçimde tanımlayın)
- **Alt Araştırma Soruları (RQ2..RQk):** (Varsa ikincil araştırma sorularını ekleyin)
- **Sınanabilir Hipotezler (H1..Hk):** (Etki yönü ve eşik değerleri belirtin)
- **İşlemsel Değişkenler ve Başarı Ölçütleri:** (Bağımsız, bağımlı, kontrol
  değişkenleri ve hedef ölçütler)

## 3. Kapsam, Dahil Etme / Dışlama Ölçütleri ve Tarama Stratejisi

- **Dahil Etme Ölçütleri:** (Popülasyon/alan, çalışma tasarımı, yıl aralığı, yayın dili)
- **Dışlama Ölçütleri:** (Kapsam dışı türler, tekrarlanan kayıtlar, geri çekilmiş yayınlar)
- **Veri Tabanları ve Tekrarlanabilir Sorgular:** (`ri discover search` ve
  `ri tr-discover` komutları ile tarih damgalı sorgular)
- **Eleme ve Hakem Protokolü:** (Çift kör eleme rubriği için `ri screen init-rubric`,
  çakışma çözümü için `ri screen resolve`)

## 4. Yöntem, Eleştirel Değerlendirme ve İstatistik Planı

- **Çalışma Tasarımı:** (Deneysel, gözlemsel, sistematik derleme veya karma yöntem)
- **Eleştirel Değerlendirme ve Kanıt Kesinliği:** (Cochrane RoB 2 / ROBINS-I v2 /
  QUADAS-2 ve GRADE SoF için `ri appraisal record|grade|plot`)
- **İstatistiksel Analiz ve Meta-Analiz:** (`ri stats` testleri, `ri stats meta` etki
  büyüklüğü/heterojenlik ve `ri check stats-integrity` adli tutarlılık denetimi)
- **Tekrarlanabilirlik (FAIR4RS / TIER 4.0):** (Analiz betikleri `analysis/` altında,
  ham veri salt-okunur `data/raw/` altında, bağımlılıklar ve rastgele tohumlar sabit)

## 5. Risk, Etik, Veri Yönetişimi ve Gizlilik Kontrol Listesi

- [ ] Etik kurul / kurum izni gereksinimi değerlendirildi ve belge durumu kaydedildi.
- [ ] Kişisel veri (PII), TCKN, e-posta ve gizli anahtarların kanonik dosyalara
  girmediği doğrulandı (`ri check privacy --json`).
- [ ] Telifli PDF dosyaları (`sources/pdfs/`) ve ham veriler (`data/raw/`) `.gitignore`
  kapsamında korundu.
- [ ] Demo veya kurgusal test verileri gerçek bulgulardan ve `outputs/` teslimatlarından
  kesin olarak ayrıldı.

## 6. Kilometre Taşları ve Protokol Sapmaları Günlüğü

### Paket Aşamaları

{stage_checklist}

### Protokol Sapmaları

| Tarih | Aşama | Sapma Açıklaması | Gerekçe ve Etki | Karar Kaydı |
| :--- | :--- | :--- | :--- | :--- |
| - | - | Başlangıç planı oluşturuldu | İlk çalışma alanı kurulumu | `logs/decisions.md` |

> Açık yöntem sorularını `logs/open-questions.md`, kesinleşen kararları
> `logs/decisions.md` dosyasına kaydedin.

## 7. Teslim Öncesi Kalite Kapısı Kontrol Listesi

- [ ] `CG1_WORKSPACE_VALID` — `ri doctor` uyarısız geçti.
- [ ] `CG2_SOURCES_VERIFIED` — `ri verify catalog --json` ve `ri check living-watch --json`
  temiz.
- [ ] `CG3_EVIDENCE_LINKED` — Birincil kanıtlar `knowledge/evidence.jsonl` içinde çapalandı.
- [ ] `CG4_CLAIMS_AUDITED` — Layer B gerektirme (`ri audit prepare-entailment`),
  `ri check claim-drift --strict` ve `ri check consistency` geçti.
- [ ] `CG5_PACK_VALIDATED` — `ri pack check --strict --json`,
  `ri check all --strict --json` ve `ri export ai-disclosure --json` tamamlandı.
"""
    stage_checklist = (
        "\n".join(f"- [ ] Stage `{st}` completed" for st in stages)
        if stages
        else "- [ ] Active pack stages defined"
    )
    return f"""# Research Plan & Study Charter — {safe_title}

> Structured study charter aligned with FAIR4RS, TIER Protocol 4.0, OSF Preregistration,
> and The Turing Way. Update as study design matures and log protocol deviations
> transparently.

## 1. Project Identity

| Field | Value |
| :--- | :--- |
| Workspace ID | `{config.workspace_id}` |
| Title | {safe_title} |
| Active Domain Pack | {display_name} (`{pack.pack_id}` `v{pack.pack_version}`) |
| Rules File | `{pack.rules_file}` |
| Workflow Stages | {stages_str} |
| Locale / Project Type | `{config.locale}` / `{config.project_type}` |
| Created At (UTC) | `{config.created_at}` |

## 2. Research Questions, Hypotheses & Operational Variables

- **Primary Research Question (RQ1):** (State a clear, answerable research question)
- **Secondary Research Questions (RQ2..RQk):** (List any secondary questions)
- **Falsifiable Hypotheses (H1..Hk):** (Specify effect direction and thresholds)
- **Operational Variables & Success Criteria:** (Independent, dependent, control
  variables, and acceptance criteria)

## 3. Eligibility Criteria, Scope & Search Strategy

- **Inclusion Criteria:** (Population/domain, study design, date window, language)
- **Exclusion Criteria:** (Out-of-scope types, duplicates, retracted/unverified works)
- **Databases & Reproducible Queries:** (Log `ri discover search` / `ri tr-discover`
  queries with dates)
- **Screening & Tie-Break Protocol:** (Rubric via `ri screen init-rubric`, human
  tie-breaks via `ri screen resolve`)

## 4. Methodology, Critical Appraisal & Statistical Plan

- **Study Design:** (Experimental, observational, systematic review, or mixed methods)
- **Critical Appraisal & Certainty:** (Cochrane RoB 2 / ROBINS-I v2 / QUADAS-2 and
  GRADE SoF via `ri appraisal record|grade|plot`)
- **Statistical & Meta-Analysis Plan:** (`ri stats` / `ri stats meta` and forensic
  consistency audit via `ri check stats-integrity`)
- **Reproducibility (FAIR4RS / TIER 4.0):** (Executable scripts under `analysis/`,
  read-only raw data in `data/raw/`, fixed random seeds and pinned environments)

## 5. Risk, Ethics, Data Governance & Privacy Checklist

- [ ] Ethics/IRB review requirement assessed and approval/exemption status documented.
- [ ] Zero secrets, emails, or PII in canonical files (`ri check privacy --json`).
- [ ] Copyrighted PDFs (`sources/pdfs/`) and raw private data (`data/raw/`) isolated
  via `.gitignore`.
- [ ] Demo or test fixtures segregated from real analysis results and final `outputs/`.

## 6. Milestones & Protocol Deviations Log

### Workflow Stages

{stage_checklist}

### Protocol Deviations

| Date | Stage | Deviation Description | Rationale & Impact | Decision Reference |
| :--- | :--- | :--- | :--- | :--- |
| - | - | Initial charter created | Day-1 workspace setup | `logs/decisions.md` |

> Track unresolved methodological questions in `logs/open-questions.md` and finalized
> rationale in `logs/decisions.md`.

## 7. Pre-Submission Quality Gate Checklist

- [ ] `CG1_WORKSPACE_VALID` — `ri doctor` passes cleanly.
- [ ] `CG2_SOURCES_VERIFIED` — `ri verify catalog --json` and `ri check living-watch --json`
  clean.
- [ ] `CG3_EVIDENCE_LINKED` — Primary findings anchored in `knowledge/evidence.jsonl`.
- [ ] `CG4_CLAIMS_AUDITED` — Layer B entailment (`ri audit prepare-entailment`),
  `ri check claim-drift --strict`, and `ri check consistency` pass.
- [ ] `CG5_PACK_VALIDATED` — `ri pack check --strict --json`,
  `ri check all --strict --json`, and `ri export ai-disclosure --json` complete.
"""


class Workspace:
    """Typed handle to a Research Intelligence Kit user workspace."""

    def __init__(self, root: Path | str) -> None:
        self.root: Path = Path(root).resolve()

    # Canonical file and directory properties
    @property
    def config_path(self) -> Path:
        return self.root / "workspace.json"

    @property
    def state_dir(self) -> Path:
        return self.root / "state"

    @property
    def state_path(self) -> Path:
        return self.state_dir / "workflow.json"

    @property
    def sources_dir(self) -> Path:
        return self.root / "sources"

    @property
    def catalog_path(self) -> Path:
        return self.sources_dir / "catalog.json"

    @property
    def pdfs_dir(self) -> Path:
        return self.sources_dir / "pdfs"

    @property
    def library_bib_path(self) -> Path:
        return self.sources_dir / "library.bib"

    @property
    def knowledge_dir(self) -> Path:
        return self.root / "knowledge"

    @property
    def evidence_path(self) -> Path:
        return self.knowledge_dir / "evidence.jsonl"

    @property
    def claims_path(self) -> Path:
        return self.knowledge_dir / "claims.jsonl"

    @property
    def synthesis_dir(self) -> Path:
        return self.knowledge_dir / "synthesis"

    @property
    def analysis_dir(self) -> Path:
        return self.root / "analysis"

    @property
    def outputs_dir(self) -> Path:
        return self.root / "outputs"

    @property
    def logs_dir(self) -> Path:
        return self.root / "logs"

    @property
    def provenance_path(self) -> Path:
        return self.logs_dir / "provenance.jsonl"

    @property
    def decisions_path(self) -> Path:
        return self.logs_dir / "decisions.md"

    @property
    def open_questions_path(self) -> Path:
        return self.logs_dir / "open-questions.md"

    @property
    def research_dir(self) -> Path:
        return self.root / ".research"

    @property
    def cache_dir(self) -> Path:
        return self.research_dir / "cache"

    @property
    def entailment_dir(self) -> Path:
        return self.research_dir / "entailment"

    @property
    def screening_dir(self) -> Path:
        return self.research_dir / "screening"

    @property
    def citation_context_dir(self) -> Path:
        return self.research_dir / "citation_context"

    @property
    def drift_dir(self) -> Path:
        return self.research_dir / "drift"

    @property
    def traces_dir(self) -> Path:
        return self.research_dir / "traces"

    @property
    def tmp_dir(self) -> Path:
        return self.research_dir / "tmp"

    @property
    def parsed_dir(self) -> Path:
        return self.research_dir / "parsed"

    @staticmethod
    def find_root(start: Path | str | None = None) -> Path | None:
        """Walk upward from ``start`` (or cwd) to locate the nearest ``workspace.json``."""
        current = Path(start).resolve() if start is not None else Path.cwd().resolve()
        if current.is_file():
            current = current.parent
        for directory in (current, *current.parents):
            if (directory / "workspace.json").is_file():
                return directory
        return None

    @classmethod
    def open(cls, path: Path | str | None = None) -> Workspace:
        """Open an existing workspace from ``path`` or by searching upward from cwd."""
        if path is not None:
            candidate = Path(path).resolve()
            if (candidate / "workspace.json").is_file():
                return cls(candidate)
            found = cls.find_root(candidate)
            if found is not None:
                return cls(found)
            raise FileNotFoundError(f"No workspace.json found at or above {candidate}")
        found = cls.find_root()
        if found is None:
            raise FileNotFoundError(
                f"No workspace.json found at or above {Path.cwd().resolve()}"
            )
        return cls(found)

    @classmethod
    def init_workspace(
        cls,
        path: Path | str,
        *,
        pack_id: str = "tubitak-2209a",
        locale: Locale = "tr",
        title: str | None = None,
        workspace_id: str | None = None,
        project_type: ProjectType = "empirical_study",
        pack_version: str | None = None,
        rules_file: str | None = None,
        skill_distribution_mode: SkillDistributionMode = "global",
        pack_config: dict[str, Any] | None = None,
        force: bool = False,
        with_templates: bool = False,
    ) -> Workspace:
        """Initialize a clean Research Intelligence workspace (zero copied motor skills)."""
        from research_intel.core.pack_registry import get_pack, list_packs

        root = Path(path).resolve()
        ws = cls(root)
        if ws.config_path.exists() and not force:
            raise FileExistsError(
                f"Workspace already initialized at {ws.config_path}; pass force=True to overwrite."
            )

        # Validate Domain Pack strictly against installed packs/ manifests (V21-010 / UPG-03).
        try:
            manifest = get_pack(pack_id, workspace_root=ws.root)
        except (FileNotFoundError, ValueError) as exc:
            try:
                installed = [m.pack_id for m in list_packs(workspace_root=ws.root)]
            except Exception:  # noqa: BLE001
                installed = sorted(DEFAULT_PACK_RULES)
            avail = ", ".join(installed) if installed else "(none discovered)"
            raise ValueError(
                f"Unknown or invalid Domain Pack {pack_id!r}. Installed packs: {avail}."
            ) from exc

        now = utc_now_iso()
        resolved_title = (
            title.strip()
            if isinstance(title, str) and title.strip()
            else default_title_for_locale(locale)
        )
        resolved_id = workspace_id or slugify_workspace_id(root.name or resolved_title)
        resolved_rules = (
            rules_file
            or manifest.default_rules
            or DEFAULT_PACK_RULES.get(pack_id, f"rules/{pack_id}.json")
        )
        resolved_version = pack_version or manifest.version

        config = WorkspaceConfig(
            workspace_id=resolved_id,
            title=resolved_title,
            project_type=project_type,
            locale=locale,
            skill_distribution_mode=skill_distribution_mode,
            active_pack=ActivePackRef(
                pack_id=manifest.pack_id,
                pack_version=resolved_version,
                rules_file=resolved_rules,
            ),
            privacy_policy=PrivacyPolicy(),
            pack_config=dict(pack_config or {}),
            created_at=now,
            updated_at=now,
        )

        pack_stages = (
            [s.id for s in manifest.workflow_stages.stages]
            if manifest.workflow_stages and manifest.workflow_stages.stages
            else []
        )
        initial_pack_stage = (
            PackStageState(
                pack_id=manifest.pack_id,
                current_stage=pack_stages[0],
                completed_stages=[],
            )
            if pack_stages
            else None
        )

        state = WorkflowState(
            workspace_id=config.workspace_id,
            capability_gates=CapabilityGatesMap(
                CG1_WORKSPACE_VALID=GateCheckResult(
                    status=GateState.PASS,
                    blocking_issues_count=0,
                    checked_at=now,
                )
            ),
            pack_stage=initial_pack_stage,
            updated_at=now,
        )

        from research_intel.schemas.catalog import SourceCatalog

        catalog = SourceCatalog(updated_at=now, sources=[])

        for directory in (
            ws.root,
            ws.state_dir,
            ws.sources_dir,
            ws.pdfs_dir,
            ws.knowledge_dir,
            ws.synthesis_dir,
            ws.analysis_dir,
            ws.outputs_dir,
            ws.logs_dir,
            ws.cache_dir,
            ws.entailment_dir,
            ws.screening_dir,
            ws.citation_context_dir,
            ws.drift_dir,
            ws.parsed_dir,
            ws.traces_dir,
            ws.tmp_dir,
        ):
            directory.mkdir(parents=True, exist_ok=True)

        ws.save_config(config)
        ws.save_state(state)
        ws.save_catalog(catalog)

        for jsonl_file in (ws.evidence_path, ws.claims_path, ws.provenance_path):
            if not jsonl_file.exists() or force:
                write_text_utf8(jsonl_file, "")

        decisions_header = "# Karar Günlüğü\n\n" if config.locale == "tr" else "# Decisions Log\n\n"
        open_q_header = "# Açık Sorular\n\n" if config.locale == "tr" else "# Open Questions\n\n"
        if not ws.decisions_path.exists() or force:
            write_text_utf8(ws.decisions_path, decisions_header)
        if not ws.open_questions_path.exists() or force:
            write_text_utf8(ws.open_questions_path, open_q_header)

        write_text_utf8(ws.root / ".gitignore", _WORKSPACE_GITIGNORE)
        write_text_utf8(ws.root / ".gitattributes", _WORKSPACE_GITATTRIBUTES)
        write_text_utf8(
            ws.root / "AGENTS.md",
            _render_agents_md(config, stages=pack_stages),
        )
        write_text_utf8(ws.root / "CLAUDE.md", "@AGENTS.md\n")

        readme_path = ws.root / "README.md"
        if not readme_path.exists():
            write_text_utf8(
                readme_path,
                _render_workspace_readme_md(
                    config,
                    display_name=manifest.display_name,
                    stages=pack_stages,
                ),
            )
        research_plan_path = ws.root / "RESEARCH_PLAN.md"
        if not research_plan_path.exists():
            write_text_utf8(
                research_plan_path,
                _render_research_plan_md(
                    config,
                    display_name=manifest.display_name,
                    stages=pack_stages,
                ),
            )

        if with_templates:
            ws.copy_pack_templates(force=force)

        return ws

    def copy_pack_templates(self, *, force: bool = False) -> list[str]:
        """Copy starter templates declared by the active Domain Pack into ``outputs/``.

        Prefers localized ``<stem>.<locale>.md`` variants when ``locale != 'en'`` and
        a matching localized template file exists in the pack directory (R23-030).
        """
        from research_intel.core.pack_registry import get_pack, pack_root

        config = self.load_config()
        manifest = get_pack(config.active_pack.pack_id, workspace_root=self.root)
        p_root = pack_root(manifest.pack_id, workspace_root=self.root)
        copied: list[str] = []

        for tpl in manifest.templates:
            base_src = resolve_safe_path(p_root, tpl.path)
            src_path = base_src
            if config.locale != "en" and base_src.suffix.lower() == ".md":
                tpl_rel = Path(tpl.path)
                localized_rel = tpl_rel.with_name(
                    f"{base_src.stem}.{config.locale}{base_src.suffix}"
                )
                localized_cand = resolve_safe_path(p_root, localized_rel.as_posix())
                if localized_cand.is_file():
                    src_path = localized_cand
            if not src_path.is_file():
                continue
            target_subdir = "drafts" if tpl.format == "markdown" else "templates"
            dest_dir = self.outputs_dir / target_subdir
            dest_dir.mkdir(parents=True, exist_ok=True)
            dest_path = resolve_safe_path(dest_dir, base_src.name)
            if dest_path.exists() and not force:
                continue
            shutil.copy2(src_path, dest_path)
            copied.append(dest_path.relative_to(self.root).as_posix())

        return copied

    def safe_path(self, rel: Path | str) -> Path:
        """Resolve a path strictly inside this workspace root."""
        return resolve_safe_path(self.root, rel)

    def load_config(self) -> WorkspaceConfig:
        """Load and validate ``workspace.json``."""
        return WorkspaceConfig.model_validate_json(read_text_utf8(self.config_path))

    def save_config(self, config: WorkspaceConfig) -> Path:
        """Validate once and atomically write ``workspace.json`` under advisory lock."""
        raw_json = config.model_dump_json(by_alias=True, indent=2) + "\n"
        WorkspaceConfig.model_validate_json(raw_json)
        with workspace_file_lock(self.config_path):
            return write_text_utf8(self.config_path, raw_json, atomic=True)

    def load_state(self) -> WorkflowState:
        """Load and validate ``state/workflow.json``."""
        return WorkflowState.model_validate_json(read_text_utf8(self.state_path))

    def save_state(self, state: WorkflowState) -> Path:
        """Validate once and atomically write ``state/workflow.json`` under advisory lock."""
        raw_json = state.model_dump_json(by_alias=True, indent=2) + "\n"
        WorkflowState.model_validate_json(raw_json)
        with workspace_file_lock(self.state_path):
            return write_text_utf8(self.state_path, raw_json, atomic=True)

    @contextlib.contextmanager
    def update_state(self) -> Iterator[WorkflowState]:
        """Transactionally load, mutate, and save ``state/workflow.json`` under lock."""
        with workspace_file_lock(self.state_path):
            state = self.load_state()
            yield state
            self.save_state(state)

    def load_catalog(self) -> SourceCatalog:
        """Load and validate ``sources/catalog.json`` (returns empty catalog if missing)."""
        from research_intel.schemas.catalog import SourceCatalog

        if not self.catalog_path.exists():
            return SourceCatalog()
        return SourceCatalog.model_validate_json(read_text_utf8(self.catalog_path))

    def save_catalog(self, catalog: SourceCatalog) -> Path:
        """Validate once and atomically write ``sources/catalog.json`` under advisory lock."""
        from research_intel.schemas.catalog import SourceCatalog

        raw_json = catalog.model_dump_json(by_alias=True, indent=2) + "\n"
        SourceCatalog.model_validate_json(raw_json)
        with workspace_file_lock(self.catalog_path):
            return write_text_utf8(self.catalog_path, raw_json, atomic=True)

    @contextlib.contextmanager
    def update_catalog(self) -> Iterator[SourceCatalog]:
        """Transactionally load, mutate, and save ``sources/catalog.json`` under lock."""
        with workspace_file_lock(self.catalog_path):
            catalog = self.load_catalog()
            yield catalog
            self.save_catalog(catalog)

    @staticmethod
    def _count_jsonl_lines(path: Path) -> int:
        if not path.is_file():
            return 0
        count = 0
        with path.open("rb") as fh:
            for idx, raw_line in enumerate(fh):
                if idx == 0 and raw_line.startswith(b"\xef\xbb\xbf"):
                    raw_line = raw_line[3:]
                if raw_line.strip():
                    count += 1
        return count

    def count_evidence(self) -> int:
        return self._count_jsonl_lines(self.evidence_path)

    def count_claims(self) -> int:
        return self._count_jsonl_lines(self.claims_path)

    def count_provenance(self) -> int:
        return self._count_jsonl_lines(self.provenance_path)
