"""Offline bilingual (TR/EN) diagnostic explainer for ``ri explain <CODE>``.

Pure-stdlib reference database covering:
- Deterministic CLI exit codes (``0``..``4``)
- Five Core Capability Gates (``CG1``..``CG5``)
- Tiered Evidence levels (``L1_FULLTEXT_SPAN``..``RETRACTED_BLOCKED``)
- Forensic statistical integrity codes (``GRIM``, ``A-GRIMMER``, ``SPRITE``, ``CLOSURE``,
  ``PORT``, ``CARLISLE``, ``STATCHECK``, ``Z_CURVE``, plus supporting checks)

Zero network calls, zero LLM calls, zero third-party dependencies.
"""

from __future__ import annotations

import difflib
from dataclasses import dataclass
from typing import Any

VALID_EXPLAIN_LOCALES: tuple[str, str] = ("tr", "en")


@dataclass(frozen=True)
class ExplainEntry:
    """Single structured offline diagnostic explanation entry (TR + EN)."""

    code: str
    category: str
    aliases: tuple[str, ...]
    title_tr: str
    title_en: str
    summary_tr: str
    summary_en: str
    remediation_tr: str
    remediation_en: str
    fix_command: str
    related_skill: str | None = None
    reference: str | None = None

    def render(self, locale: str = "en") -> dict[str, Any]:
        """Serialize this entry for the requested locale (``tr`` or ``en``)."""
        loc = "tr" if locale == "tr" else "en"
        return {
            "code": self.code,
            "category": self.category,
            "locale": loc,
            "title": self.title_tr if loc == "tr" else self.title_en,
            "summary": self.summary_tr if loc == "tr" else self.summary_en,
            "remediation": self.remediation_tr if loc == "tr" else self.remediation_en,
            "fix_command": self.fix_command,
            "related_skill": self.related_skill,
            "reference": self.reference,
            "aliases": list(self.aliases),
        }


_EXPLAIN_ENTRIES: tuple[ExplainEntry, ...] = (
    # ------------------------------------------------------------------
    # 1. Standard Exit Codes (0..4)
    # ------------------------------------------------------------------
    ExplainEntry(
        code="0",
        category="exit_code",
        aliases=("EXIT_0", "OK", "EXIT_OK", "SUCCESS"),
        title_tr="Çıkış Kodu 0 — Başarılı (OK)",
        title_en="Exit Code 0 — Success (OK)",
        summary_tr=(
            "Komut hatasız tamamlandı ve tüm aktif deterministik doğrulamalar "
            "veya denetim eşikleri geçti."
        ),
        summary_en=(
            "The command completed without error and all active deterministic checks "
            "or thresholds passed."
        ),
        remediation_tr=(
            "Ek düzeltme gerekmez; sonraki çalışma alanı adımını görmek için "
            "`ri status --next` çalıştırın."
        ),
        remediation_en=(
            "No fix required; run `ri status --next` to view the next deterministic "
            "workspace action."
        ),
        fix_command="ri status --next --json",
        related_skill="init-research-workspace",
        reference="AGENTS.md §1 Standard Exit Codes",
    ),
    ExplainEntry(
        code="1",
        category="exit_code",
        aliases=("EXIT_1", "ERROR", "UNEXPECTED_ERROR"),
        title_tr="Çıkış Kodu 1 — Beklenmeyen Hata (ERROR)",
        title_en="Exit Code 1 — Unexpected Error (ERROR)",
        summary_tr=(
            "İşlem sırasında beklenmeyen bir çalışma zamanı, dosya sistemi veya "
            "ortam hatası oluştu (şema ya da bilimsel bütünlük engeli değil)."
        ),
        summary_en=(
            "An unexpected runtime, filesystem, or environment failure occurred "
            "(distinct from schema usage errors or scientific integrity blocks)."
        ),
        remediation_tr=(
            "Tam izleme çıktısı için komutu `--verbose` ile yeniden çalıştırın ve "
            "ortam/çalışma alanı sağlığını `ri doctor` ile denetleyin."
        ),
        remediation_en=(
            "Re-run the failing command with `--verbose` for diagnostics and verify "
            "environment and workspace integrity with `ri doctor`."
        ),
        fix_command="ri doctor --json",
        related_skill="init-research-workspace",
        reference="AGENTS.md §1 Standard Exit Codes",
    ),
    ExplainEntry(
        code="2",
        category="exit_code",
        aliases=("EXIT_2", "USAGE_ERROR", "SCHEMA_ERROR", "ARGPARSE_ERROR"),
        title_tr="Çıkış Kodu 2 — Kullanım veya Şema Hatası (USAGE_ERROR)",
        title_en="Exit Code 2 — Usage or Schema Error (USAGE_ERROR)",
        summary_tr=(
            "Geçersiz CLI argümanı, eksik alt komut, bulunamayan dosya/çalışma alanı "
            "veya Pydantic v2 / Draft 2020-12 JSON şema doğrulama hatası."
        ),
        summary_en=(
            "Invalid CLI argument, missing subcommand, missing file/workspace, or "
            "Pydantic v2 / Draft 2020-12 JSON schema validation failure."
        ),
        remediation_tr=(
            "Yapılandırılmış verileri PowerShell/UTF-8 güvenliği için `--input <dosya.json>` "
            "veya `--stdin` ile verin; geçerli bayraklar için `--help` çıktısını inceleyin."
        ),
        remediation_en=(
            "Pass structured payloads via `--input <file.json>` or `--stdin` (never raw "
            "inline JSON) and inspect `--help` for required arguments."
        ),
        fix_command="ri doctor --fix --json",
        related_skill="init-research-workspace",
        reference="AGENTS.md §1 & §3",
    ),
    ExplainEntry(
        code="3",
        category="exit_code",
        aliases=("EXIT_3", "TRANSIENT_ERROR", "NETWORK_ERROR", "RATE_LIMIT", "429"),
        title_tr="Çıkış Kodu 3 — Geçici Ağ / Hız Sınırı Hatası (TRANSIENT_ERROR)",
        title_en="Exit Code 3 — Transient Network / HTTP 429 Error (TRANSIENT_ERROR)",
        summary_tr=(
            "Dış akademik API (Crossref, OpenAlex, Europe PMC, arXiv, TR Dizin vb.) "
            "zaman aşımı, bağlantı kopması veya HTTP 429/5xx hız sınırı döndürdü. "
            "Asla bibliyografik çelişki olarak sınıflandırılmaz."
        ),
        summary_en=(
            "An external academic provider (Crossref, OpenAlex, Europe PMC, arXiv, etc.) "
            "timed out, was unreachable, or returned HTTP 429/5xx. Never misclassified as "
            "a metadata conflict."
        ),
        remediation_tr=(
            "Kısa süre bekleyip komutu yeniden deneyin, HTTP önbelleğini denetleyin "
            "veya mevcut katalog için çevrimdışı doğrulama çalıştırın."
        ),
        remediation_en=(
            "Retry after backoff, inspect the HTTP cache, or run offline verification "
            "against already-cached catalog records."
        ),
        fix_command="ri verify catalog --offline --json",
        related_skill="verify-academic-sources",
        reference="AGENTS.md §1 Standard Exit Codes",
    ),
    ExplainEntry(
        code="4",
        category="exit_code",
        aliases=("EXIT_4", "GATE_BLOCKED", "INTEGRITY_BLOCK", "FAIL_CLOSED"),
        title_tr="Çıkış Kodu 4 — Fail-Closed Bilimsel Bütünlük veya Kapı Engeli (GATE_BLOCKED)",
        title_en="Exit Code 4 — Fail-Closed Scientific Integrity or Gate Block (GATE_BLOCKED)",
        summary_tr=(
            "Sistem fail-closed koruması tetiklendi: geri çekilmiş/doğrulanmamış kaynak, "
            "CG1..CG5 kalite kapısı başarısızlığı, adli istatistik tutarsızlığı, gizlilik/sır "
            "sızıntısı, claim-drift ihlali veya Domain Pack kural ihlali."
        ),
        summary_en=(
            "A fail-closed integrity safeguard triggered: retracted/unverified source, "
            "CG1..CG5 gate failure, forensic statistical error, privacy/secret leak, "
            "claim-drift violation, or Domain Pack rule failure."
        ),
        remediation_tr=(
            "Tam blokaj nedenlerini görmek için `ri check all --strict --json` ve "
            "öncelikli çözüm adımı için `ri status --next` çalıştırın."
        ),
        remediation_en=(
            "Run `ri check all --strict --json` to inspect every blocking finding and "
            "`ri status --next` for the highest-priority deterministic fix."
        ),
        fix_command="ri check all --strict --json",
        related_skill="audit-and-review-research",
        reference="AGENTS.md §1 & §2",
    ),
    # ------------------------------------------------------------------
    # 2. Five Core Capability Gates (CG1..CG5)
    # ------------------------------------------------------------------
    ExplainEntry(
        code="CG1_WORKSPACE_VALID",
        category="capability_gate",
        aliases=("CG1",),
        title_tr="CG1_WORKSPACE_VALID — Çalışma Alanı Şema ve Dizin Kapısı",
        title_en="CG1_WORKSPACE_VALID — Workspace Schema & Structure Gate",
        summary_tr=(
            "`workspace.json` (geçerli `locale: tr|en`, aktif Domain Pack ve kurallar) "
            "ile `state/workflow.json` dosyalarının şema uyumlu ve tutarlı olduğunu doğrular."
        ),
        summary_en=(
            "Verifies that `workspace.json` (valid `locale: tr|en`, active Domain Pack, "
            "and rules file) and `state/workflow.json` pass schema validation."
        ),
        remediation_tr=(
            "Eksik dizinleri, `.gitignore`/`.gitattributes` kurallarını ve `rules_file` "
            "bağlantısını otomatik onarmak için `ri doctor --fix` çalıştırın."
        ),
        remediation_en=(
            "Run `ri doctor --fix` to repair missing directories, `.gitignore`/"
            "`.gitattributes`, and rules_file references safely."
        ),
        fix_command="ri doctor --fix --json",
        related_skill="init-research-workspace",
        reference="AGENTS.md §2 CG1_WORKSPACE_VALID",
    ),
    ExplainEntry(
        code="CG2_SOURCES_VERIFIED",
        category="capability_gate",
        aliases=("CG2",),
        title_tr="CG2_SOURCES_VERIFIED — Layer A Kaynak Doğrulama Kapısı",
        title_en="CG2_SOURCES_VERIFIED — Layer A Source Verification Gate",
        summary_tr=(
            "`sources/catalog.json` içindeki tüm kaynakların çoklu otorite (Crossref, "
            "OpenAlex, Europe PMC, Retraction Watch) ile doğrulandığını, sıfır engelli "
            "(`UNVERIFIED_BLOCKED`/`RETRACTED_BLOCKED`) kaynak bulunduğunu ve açık "
            "`L1`/`L2`/`L3` katmanlarına sahip olduğunu garanti eder."
        ),
        summary_en=(
            "Ensures all entries in `sources/catalog.json` are Layer A verified with "
            "zero blocked (`UNVERIFIED_BLOCKED`/`RETRACTED_BLOCKED`) sources and explicit "
            "`L1`/`L2`/`L3` evidence tiers."
        ),
        remediation_tr=(
            "Katalog doğrulamasını çalıştırın, geri çekilmiş/doğrulanmamış kaynakları "
            "temizleyin veya meta-araştırma konusu ise açık insan onayı kaydedin."
        ),
        remediation_en=(
            "Run catalog verification, remove retracted/unverified sources, or record "
            "explicit `--allow-retracted-as-subject` approval only for meta-research."
        ),
        fix_command="ri verify catalog --strict --json",
        related_skill="verify-academic-sources",
        reference="AGENTS.md §2 CG2_SOURCES_VERIFIED",
    ),
    ExplainEntry(
        code="CG3_EVIDENCE_LINKED",
        category="capability_gate",
        aliases=("CG3",),
        title_tr="CG3_EVIDENCE_LINKED — Çapalı Kanıt Bağlantı Kapısı",
        title_en="CG3_EVIDENCE_LINKED — Anchored Evidence Linkage Gate",
        summary_tr=(
            "`knowledge/evidence.jsonl` kayıtlarının doğrulanmış `source_id` kayıtlarına "
            "bağlandığını ve tam metin alıntılarında `page_no`/`charspan` çapalarının "
            "deterministik olarak doğrulandığını denetler."
        ),
        summary_en=(
            "Checks that `knowledge/evidence.jsonl` units reference verified `source_id` "
            "entries with deterministic `page_no`/`charspan` anchors for full-text quotes."
        ),
        remediation_tr=(
            "Doğrulanmış PDF/JATS belgelerini `ri ingest pdf|jats` ile ayrıştırıp "
            "`ri evidence add --input <kanit.json> --doc <belge.doc.json>` ile kaydedin."
        ),
        remediation_en=(
            "Ingest verified PDF/JATS documents via `ri ingest pdf|jats` and register "
            "anchored evidence with `ri evidence add --input <ev.json> --doc <doc.json>`."
        ),
        fix_command="ri check gates --gate CG3_EVIDENCE_LINKED --json",
        related_skill="extract-paper-evidence",
        reference="AGENTS.md §2 CG3_EVIDENCE_LINKED",
    ),
    ExplainEntry(
        code="CG4_CLAIMS_AUDITED",
        category="capability_gate",
        aliases=("CG4",),
        title_tr="CG4_CLAIMS_AUDITED — İddia Gerektirme ve Tutarlılık Kapısı",
        title_en="CG4_CLAIMS_AUDITED — Claim Entailment & Consistency Gate",
        summary_tr=(
            "`knowledge/claims.jsonl` içindeki her iddianın yetimsiz olarak kanıtlara "
            "bağlandığını, izole Layer B gerektirme denetiminden geçtiğini, sentetik veri "
            "sızıntısı olmadığını ve çapraz belge tutarlılığının korunduğunu doğrular."
        ),
        summary_en=(
            "Verifies zero orphan claims in `knowledge/claims.jsonl`, passed isolated "
            "Layer B entailment audits, zero synthetic leaks, and cross-document consistency."
        ),
        remediation_tr=(
            "Layer B gerektirme paketi hazırlayıp `evidence-verifier` incelemesini "
            "kaydedin ve çapraz tutarlılığı denetleyin."
        ),
        remediation_en=(
            "Prepare the isolated Layer B entailment packet, record verified verdicts, "
            "and run cross-document consistency checks."
        ),
        fix_command="ri audit prepare-entailment --json",
        related_skill="audit-and-review-research",
        reference="AGENTS.md §2 CG4_CLAIMS_AUDITED",
    ),
    ExplainEntry(
        code="CG5_PACK_VALIDATED",
        category="capability_gate",
        aliases=("CG5",),
        title_tr="CG5_PACK_VALIDATED — Domain Pack, Gizlilik ve AI Beyanı Kapısı",
        title_en="CG5_PACK_VALIDATED — Domain Pack, Privacy & AI Disclosure Gate",
        summary_tr=(
            "Aktif Domain Pack doğrulayıcılarının (ör. TÜBİTAK 2209-A, IMRaD, PRISMA 2020, "
            "Tez, Hibe) geçtiğini, gizlilik/sır taramasının temiz olduğunu ve AI/ÜYZ "
            "kullanım beyanının üretildiğini doğrular."
        ),
        summary_en=(
            "Confirms active Domain Pack validators pass, workspace privacy/secret scans "
            "are clean, and the AI usage disclosure statement is ready."
        ),
        remediation_tr=(
            "Aktif paket doğrulamasını, gizlilik taramasını ve AI/ÜYZ beyanı dışa "
            "aktarımını `--strict` modda çalıştırın."
        ),
        remediation_en=(
            "Run strict Domain Pack validation, privacy checks, and export the AI usage "
            "disclosure artifact."
        ),
        fix_command="ri pack check --strict --json",
        related_skill="audit-and-review-research",
        reference="AGENTS.md §2 CG5_PACK_VALIDATED",
    ),
    # ------------------------------------------------------------------
    # 3. Tiered Evidence Levels (ADR-009)
    # ------------------------------------------------------------------
    ExplainEntry(
        code="L1_FULLTEXT_SPAN",
        category="evidence_tier",
        aliases=("L1",),
        title_tr="L1_FULLTEXT_SPAN — Tam Metin Çapalı Birincil Kanıt",
        title_en="L1_FULLTEXT_SPAN — Full-Text Anchored Primary Evidence",
        summary_tr=(
            "En yüksek kanıt katmanı: kaynak Layer A doğrulanmıştır, yerel PDF veya "
            "JATS XML tam metni ayrıştırılmış ve `anchor_verified=True` (`page_no` + "
            "`charspan`) ile kilitlenmiştir."
        ),
        summary_en=(
            "Highest evidence tier: source is Layer A verified, full-text PDF or JATS XML "
            "was ingested, and quotes are locked with `anchor_verified=True` (`page_no` + "
            "`charspan`)."
        ),
        remediation_tr=(
            "Doğrudan bulgu, yöntem karşılaştırması ve nicel sentez iddialarında "
            "güvenle kullanılabilir; tüm alıntıların çapalı kaldığını periyodik doğrulayın."
        ),
        remediation_en=(
            "Safe for primary quantitative claims and detailed methodology synthesis; "
            "keep quotes anchored via `ri evidence add --doc <doc.json>`."
        ),
        fix_command="ri evidence list --json",
        related_skill="extract-paper-evidence",
        reference="ADR-009 Tiered Evidence",
    ),
    ExplainEntry(
        code="L2_ABSTRACT_ONLY",
        category="evidence_tier",
        aliases=("L2",),
        title_tr="L2_ABSTRACT_ONLY — Yalnızca Özet Kapsamında Doğrulanmış Kaynak",
        title_en="L2_ABSTRACT_ONLY — Abstract-Only Verified Source",
        summary_tr=(
            "Kaynak bibliyografik olarak doğrulanmıştır ancak tam metin okunmamıştır "
            "(`full_text_read=False`). İddialar yalnızca özette açıkça geçen bulgularla "
            "sınırlı kalmalıdır."
        ),
        summary_en=(
            "Source metadata is verified, but full text has not been ingested "
            "(`full_text_read=False`). Claims must stay strictly within abstract scope."
        ),
        remediation_tr=(
            "Ayrıntılı yöntem veya tablo bulgusu kullanmak için tam metin PDF/JATS "
            "dosyasını ayrıştırarak kaynağı `L1_FULLTEXT_SPAN` katmanına yükseltin."
        ),
        remediation_en=(
            "To support detailed methods or table claims, ingest the full-text PDF or "
            "JATS XML to upgrade the source to `L1_FULLTEXT_SPAN`."
        ),
        fix_command="ri ingest pdf <file.pdf> --source-id <src-id> --out <doc.json> --json",
        related_skill="extract-paper-evidence",
        reference="ADR-009 Tiered Evidence",
    ),
    ExplainEntry(
        code="L3_METADATA_CITED",
        category="evidence_tier",
        aliases=("L3",),
        title_tr="L3_METADATA_CITED — Yalnızca Üst Veri Doğrulanmış Atıf",
        title_en="L3_METADATA_CITED — Metadata-Only Verified Citation",
        summary_tr=(
            "Yalnızca bibliyografik kimlik (DOI/başlık/yazar/yıl) doğrulanmıştır "
            "(`span_verified=False`). Asla tam metni okunmuş çalışma gibi sunulamaz."
        ),
        summary_en=(
            "Only bibliographic existence/metadata is verified (`span_verified=False`). "
            "Must NEVER be presented as a read full text or used for granular findings."
        ),
        remediation_tr=(
            "Yalnızca genel arka plan atfı için tutun ya da PDF/JATS tam metni "
            "ayrıştırıp `L1_FULLTEXT_SPAN` katmanına yükseltin."
        ),
        remediation_en=(
            "Restrict to high-level bibliographic citation only, or ingest full text "
            "to promote to `L1_FULLTEXT_SPAN`."
        ),
        fix_command="ri verify catalog --json",
        related_skill="verify-academic-sources",
        reference="ADR-009 Tiered Evidence",
    ),
    ExplainEntry(
        code="UNVERIFIED_BLOCKED",
        category="evidence_tier",
        aliases=("UNVERIFIED",),
        title_tr="UNVERIFIED_BLOCKED — Doğrulanmamış Kaynak (Fail-Closed Engel)",
        title_en="UNVERIFIED_BLOCKED — Unverified Source (Fail-Closed Block)",
        summary_tr=(
            "Kaynak hiçbir yetkili bibliyografik otoritede (Crossref, OpenAlex, "
            "Europe PMC, arXiv, TR Dizin) doğrulanamadı. Halüsinasyon atıfı önlemek "
            "için `exit_code=4` ile engellenir."
        ),
        summary_en=(
            "Source could not be verified against any authoritative bibliographic registry. "
            "Blocked fail-closed (`exit_code=4`) to prevent hallucinated references."
        ),
        remediation_tr=(
            "DOI veya başlığı doğrulayın (`ri verify source --doi <doi>`), geçerli "
            "değilse kaynağı katalogdan ve metinden çıkarın."
        ),
        remediation_en=(
            "Verify the exact DOI or title via `ri verify source --doi <doi>`, or remove "
            "the unverified record from the catalog and manuscript."
        ),
        fix_command="ri verify catalog --strict --json",
        related_skill="verify-academic-sources",
        reference="ADR-009 Fail-Closed Blocking",
    ),
    ExplainEntry(
        code="RETRACTED_BLOCKED",
        category="evidence_tier",
        aliases=("RETRACTED",),
        title_tr="RETRACTED_BLOCKED — Geri Çekilmiş Yayın (Fail-Closed Engel)",
        title_en="RETRACTED_BLOCKED — Retracted Publication (Fail-Closed Block)",
        summary_tr=(
            "Kaynak Retraction Watch veya yayıncı bildirimine göre geri çekilmiştir "
            "(retracted). Metin içi bulgu veya kanıt olarak kullanılamaz (`exit_code=4`)."
        ),
        summary_en=(
            "Source is flagged as retracted by Retraction Watch or publisher notices. "
            "Blocked fail-closed (`exit_code=4`) from evidence, claims, and exports."
        ),
        remediation_tr=(
            "Kaynağı destekleyici atıflardan çıkarın. Yalnızca geri çekme olgusunun "
            "kendisini inceleyen meta-araştırmada `--allow-retracted-as-subject` kullanın."
        ),
        remediation_en=(
            "Remove the retracted paper from supporting citations. Only for meta-research "
            "studying retractions explicitly approve with `--allow-retracted-as-subject`."
        ),
        fix_command="ri check living-watch --strict --json",
        related_skill="verify-academic-sources",
        reference="ADR-009 Fail-Closed Blocking",
    ),
    # ------------------------------------------------------------------
    # 4. Forensic Statistical Integrity Codes
    # ------------------------------------------------------------------
    ExplainEntry(
        code="GRIM",
        category="forensic_check",
        aliases=("GRIM_TEST",),
        title_tr="GRIM — Ortalamaların Granülarite Tutarsızlığı Testi",
        title_en="GRIM — Granularity-Related Inconsistency of Means",
        summary_tr=(
            "Tam sayılı (integer) ölçeklerde raporlanan bir ortalamanın (M) verilen "
            "örneklem büyüklüğü (N) ve madde sayısı (k) ile matematiksel olarak "
            "mümkün olup olmadığını denetler (Brown & Heathers 2017)."
        ),
        summary_en=(
            "Checks whether a reported mean (M) from integer-valued items is mathematically "
            "possible given sample size (N) and item count (k) (Brown & Heathers 2017)."
        ),
        remediation_tr=(
            "Bildirilen N, ortalama, ondalık yuvarlama ve olası kayıp gözlem (missingness) "
            "sayısını ham tablo/veriyle karşılaştırın."
        ),
        remediation_en=(
            "Cross-check reported N, mean rounding, item count, and any unreported missing "
            "observations against the primary data or table."
        ),
        fix_command="ri check stats-integrity --checks grim --strict --json",
        related_skill="analyze-and-visualize-data",
        reference="Brown & Heathers (2017), SPPS",
    ),
    ExplainEntry(
        code="A-GRIMMER",
        category="forensic_check",
        aliases=("A_GRIMMER", "AGRIMMER", "GRIMMER"),
        title_tr="A-GRIMMER — Standart Sapma Granülarite Tutarsızlığı Testi",
        title_en="A-GRIMMER — Analytic Granularity Test for Standard Deviations",
        summary_tr=(
            "GRIM tutarlılığı sağlanan tam sayılı verilerde, bildirilen standart sapma "
            "(SD) değerinin aynı N ve ortalama ile mümkün kareler toplamına uyup "
            "uymadığını analitik parite/alt-sınır kurallarıyla denetler (Allard 2018)."
        ),
        summary_en=(
            "Analytically tests whether a reported standard deviation (SD) is mathematically "
            "compatible with integer-scale observations of size N and mean M (Allard 2018)."
        ),
        remediation_tr=(
            "SD yerine SE (standart hata) raporlanıp raporlanmadığını, N-1 vs N bölenini "
            "ve yuvarlama basamaklarını kontrol edin."
        ),
        remediation_en=(
            "Verify whether SE was misreported as SD, check sample (N-1) vs population (N) "
            "denominator, and inspect rounding precision."
        ),
        fix_command="ri check stats-integrity --checks grimmer --strict --json",
        related_skill="analyze-and-visualize-data",
        reference="Anaya (2016) / Allard (2018)",
    ),
    ExplainEntry(
        code="SPRITE",
        category="forensic_check",
        aliases=("SPRITE_CHECK",),
        title_tr="SPRITE — Yinelemeli Dağılım Parametresi Yeniden Kurulumu",
        title_en="SPRITE — Sample Parameter Reconstruction via Iterative Techniques",
        summary_tr=(
            "Verilen [min, max] ölçek aralığında, bildirilen N, ortalama ve SD değerlerini "
            "eşzamanlı üreten en az bir geçerli ayrık gözlem dağılımının bulunup "
            "bulunmadığını arar (Heathers et al. 2018)."
        ),
        summary_en=(
            "Searches for at least one valid discrete distribution on [min, max] matching "
            "the reported N, mean, and SD simultaneously (Heathers et al. 2018)."
        ),
        remediation_tr=(
            "Ölçek alt/üst sınırlarını (`--scale-min`, `--scale-max`), olası ters kodlama "
            "veya tablo yazım hatalarını doğrulayın; kesin kanıt için `--exact-sprite` kullanın."
        ),
        remediation_en=(
            "Verify scale bounds (`--scale-min`, `--scale-max`) and table transcription "
            "accuracy; run with `--exact-sprite` for exhaustive verification on small N."
        ),
        fix_command="ri check stats-integrity --checks sprite --scale-min 1 --scale-max 5 --json",
        related_skill="analyze-and-visualize-data",
        reference="Heathers et al. (2018), PeerJ Preprints",
    ),
    ExplainEntry(
        code="CLOSURE",
        category="forensic_check",
        aliases=("CLOSURE-LITE", "CLOSURE_LITE", "HORNS", "HORNS_INDEX"),
        title_tr="CLOSURE / Horns İndeksi — Kapsamlı Ayrık Dağılım Kanıtı",
        title_en="CLOSURE / Horns Index — Exhaustive Discrete Distribution Reconstruction",
        summary_tr=(
            "Dal-ve-sınır (branch-and-bound) deterministik arama ile tüm geçerli ayrık "
            "frekans vektörlerini tarar; çözüm yoksa kesin imkânsızlık kanıtı "
            "(`impossible_exhaustive`), çözüm varsa Popoviciu Horns İndeksi "
            "h = s^2 / s_max^2 aralığını üretir."
        ),
        summary_en=(
            "Deterministic branch-and-bound search over all valid discrete frequency vectors; "
            "proves exhaustive impossibility (`impossible_exhaustive`) or bounds the "
            "Popoviciu Horns Index h = s^2 / s_max^2 across valid solutions."
        ),
        remediation_tr=(
            "Ölçek sınırları, N ve ortalama/SD değerlerini birincil kaynakla karşılaştırın; "
            "yüksek Horns indeksi (h -> 1) uç-değer kutuplaşmasına işaret eder."
        ),
        remediation_en=(
            "Re-verify scale bounds, N, mean, and SD against the primary record; high "
            "Horns index (h -> 1) indicates extreme boundary polarization."
        ),
        fix_command=(
            "ri check stats-integrity --checks sprite --exact-sprite "
            "--scale-min 1 --scale-max 5 --json"
        ),
        related_skill="analyze-and-visualize-data",
        reference="Jung et al. (2025) CLOSURE / Popoviciu (1935)",
    ),
    ExplainEntry(
        code="PORT",
        category="forensic_check",
        aliases=("PORT_CHECK",),
        title_tr="PORT — Raporlanan Yüzde ve Toplam Oran Tutarlılığı",
        title_en="PORT — Percentage of Reported Totals Consistency Check",
        summary_tr=(
            "Bildirilen yüzdelerin (ör. %37.4) verilen tam sayılı payda N ile mümkün "
            "bir k/N oranına karşılık gelip gelmediğini ve grup toplamlarının %100'e "
            "kapandığını denetler."
        ),
        summary_en=(
            "Checks whether reported percentages correspond to a valid integer count k/N "
            "for the reported denominator N and whether mutually exclusive shares sum properly."
        ),
        remediation_tr=(
            "Kayıp veri (missing N) nedeniyle paydanın değişip değişmediğini ve "
            "yüzdelerin tam sayı sayımlarla (n/N) tutarlılığını kontrol edin."
        ),
        remediation_en=(
            "Verify whether missing data changed the effective denominator N and reconcile "
            "percentages against raw cell counts n/N."
        ),
        fix_command="ri check stats-integrity --checks port --strict --json",
        related_skill="analyze-and-visualize-data",
        reference="research-intel Layer 0 Forensics",
    ),
    ExplainEntry(
        code="CARLISLE",
        category="forensic_check",
        aliases=("CARLISLE-STOUFFER", "CARLISLE_STOUFFER"),
        title_tr="CARLISLE — Randomizasyon Başlangıç Dengesi (Carlisle-Stouffer) Denetimi",
        title_en="CARLISLE — Baseline Randomization Balance (Carlisle-Stouffer) Audit",
        summary_tr=(
            "Randomize kontrollü çalışmalarda (RCT) Tablo 1 başlangıç değişkenlerinin "
            "p-değeri dağılımını Stouffer birleştirme testiyle değerlendirerek aşırı "
            "dengeli (şüpheli derecede benzer) veya dengesiz tabloları bayraklar."
        ),
        summary_en=(
            "Evaluates Table 1 baseline covariate p-values in randomized trials via "
            "Carlisle-Stouffer combination to flag implausibly similar or imbalanced arms."
        ),
        remediation_tr=(
            "Bulgular danışma amaçlıdır (ADVISORY): değişken korelasyonlarını, blok "
            "randomizasyonu ve SD/SE karışıklığını kontrol edin; INSPECT-SR ile değerlendirin."
        ),
        remediation_en=(
            "Advisory signal: check covariate correlation, stratified/block randomization, "
            "or SD-vs-SE confusion, and follow up with an INSPECT-SR appraisal."
        ),
        fix_command="ri check stats-integrity --checks carlisle_stouffer --json",
        related_skill="analyze-and-visualize-data",
        reference="Carlisle (2017), Anaesthesia",
    ),
    ExplainEntry(
        code="STATCHECK",
        category="forensic_check",
        aliases=("STAT_CHECK",),
        title_tr="STATCHECK — Raporlanan Test İstatistiği ve p-Değeri Yeniden Hesabı",
        title_en="STATCHECK — Reported Test Statistic & p-Value Recomputation",
        summary_tr=(
            "Metin içindeki APA biçimli t, F, r, chi2, z ve Q test istatistiklerinden "
            "kesin p-değerini deterministik olarak yeniden hesaplar; raporlanan p ile "
            "uyuşmazlıkları ve karar-değiştiren (p<0.05 vs p>=0.05) hataları yakalar."
        ),
        summary_en=(
            "Deterministically recomputes exact p-values from APA-style t, F, r, chi2, "
            "z, and Q test statistics, flagging mismatches and decision-changing errors."
        ),
        remediation_tr=(
            "Serbestlik derecesi (df), tek-yönlü/çift-yönlü test varsayımı ve "
            "istatistik yazılımı çıktısını metinle bire bir uzlaştırın."
        ),
        remediation_en=(
            "Reconcile degrees of freedom (df), one-tailed vs two-tailed assumptions, "
            "and statistical software output against the reported text."
        ),
        fix_command="ri check stats-integrity --checks statcheck --strict --json",
        related_skill="analyze-and-visualize-data",
        reference="Nuijten et al. (2016), Behavior Research Methods",
    ),
    ExplainEntry(
        code="Z_CURVE",
        category="forensic_check",
        aliases=("Z-CURVE", "ZCURVE", "Z_CURVE_2"),
        title_tr="Z_CURVE — Z-Curve 2.0 Tekrarlanabilirlik ve Seçici Yayın Denetimi",
        title_en="Z_CURVE — Z-Curve 2.0 Replicability & Publication Selection Audit",
        summary_tr=(
            "Anlamlı z-skorlarının (|z| >= 1.96) kesik-normal EM karışım modelini "
            "kurarak Gözlenen Keşif Oranı (ODR), Beklenen Keşif Oranı (EDR), Beklenen "
            "Tekrarlanabilirlik Oranı (ERR) ve Sorić üst-sınır FDR kestirimlerini üretir "
            "(Bartoš & Schimmack 2022)."
        ),
        summary_en=(
            "Fits a truncated-normal EM mixture to significant z-statistics (|z| >= 1.96) "
            "to estimate ODR, EDR, ERR, and Sorić upper-bound FDR (Bartoš & Schimmack 2022)."
        ),
        remediation_tr=(
            "ODR >> EDR farkı güçlü yayın yanlılığına/seçici raporlamaya işaret eder; "
            "K_sig < 20 ise kestirim yüksek varyanslıdır (ADVISORY). PET-PEESE ve S-value "
            "duyarlılık analizleriyle birlikte yorumlayın."
        ),
        remediation_en=(
            "Large ODR - EDR gaps suggest publication selection; K_sig < 20 carries high "
            "variance (ADVISORY). Interpret alongside PET-PEESE and S-value sensitivity."
        ),
        fix_command="ri check stats-integrity --checks z_curve --json",
        related_skill="analyze-and-visualize-data",
        reference="Bartoš & Schimmack (2022), Meta-Psychology",
    ),
    ExplainEntry(
        code="DEBIT",
        category="forensic_check",
        aliases=("DEBIT_CHECK",),
        title_tr="DEBIT — İkili (Binary) Değişken Ortalama/SD Tutarlılık Testi",
        title_en="DEBIT — Descriptive Binary Consistency Test",
        summary_tr=(
            "0/1 kodlu ikili değişkenlerde ortalama (p) ile standart sapma (SD) "
            "arasındaki kesin cebirsel bağıntıyı denetler (Heathers & Brown 2019)."
        ),
        summary_en=(
            "Tests exact algebraic consistency between the mean and SD of a 0/1 binary "
            "variable for sample size N (Heathers & Brown 2019)."
        ),
        remediation_tr=(
            "Değişkenin gerçekten 0/1 kodlu olup olmadığını, örneklem boyutunu (N) "
            "ve bildirilen SD yuvarlamasını doğrulayın."
        ),
        remediation_en=(
            "Confirm 0/1 coding, sample size N, and SD rounding precision in the table."
        ),
        fix_command="ri check stats-integrity --checks debit --binary --strict --json",
        related_skill="analyze-and-visualize-data",
        reference="Heathers & Brown (2019)",
    ),
    ExplainEntry(
        code="BHATIA_DAVIS",
        category="forensic_check",
        aliases=("BHATIA-DAVIS", "BHATIADAVIS"),
        title_tr="BHATIA_DAVIS — Sınırlı Aralık Varyans Üst Sınır Eşitsizliği",
        title_en="BHATIA_DAVIS — Bounded-Support Variance Upper-Bound Inequality",
        summary_tr=(
            "[m, M] aralığındaki herhangi bir veri kümesinde varyansın "
            "(M - mu)(mu - m) üst sınırını aşamayacağını denetler (Bhatia & Davis 2000)."
        ),
        summary_en=(
            "Verifies that variance on bounded interval [m, M] never exceeds the "
            "mathematical upper bound (M - mu)(mu - m) (Bhatia & Davis 2000)."
        ),
        remediation_tr=(
            "Ölçek sınırlarını, olası aykırı/hatalı kodlanmış değerleri ve SD hesaplamasını "
            "birincil veriden denetleyin."
        ),
        remediation_en=(
            "Check scale bounds, out-of-range coding errors, and SD calculation in source data."
        ),
        fix_command="ri check stats-integrity --checks bhatia_davis --strict --json",
        related_skill="analyze-and-visualize-data",
        reference="Bhatia & Davis (2000), AMM",
    ),
    ExplainEntry(
        code="ANCHOR",
        category="forensic_check",
        aliases=("ANCHOR_CHECK",),
        title_tr="ANCHOR — Tekrarlanan Yüzde ve Yuvarlama Çapa Anomalisi",
        title_en="ANCHOR — Repeated Percentage & Rounding Anchor Anomaly",
        summary_tr=(
            "Kategorik tablolarda bildirilen oran/yüzde ve örneklem tutarsızlıklarını "
            "tarayarak potansiyel kopyala-yapıştır veya yuvarlama hatalarını bildirir."
        ),
        summary_en=(
            "Scans categorical tables for repeated-proportion and denominator-anchoring "
            "anomalies indicative of copy-paste or transcription errors."
        ),
        remediation_tr=(
            "Tablo hücre sayımları ile satır/sütun toplamlarını birincil analiz çıktısıyla "
            "karşılaştırın."
        ),
        remediation_en=(
            "Reconcile table cell counts and row/column totals against primary analysis output."
        ),
        fix_command="ri check stats-integrity --checks anchor --json",
        related_skill="analyze-and-visualize-data",
        reference="research-intel Layer 0 Forensics",
    ),
    ExplainEntry(
        code="TORTURED_PHRASES",
        category="forensic_check",
        aliases=("TORTURED-PHRASES", "TORTURED"),
        title_tr="TORTURED_PHRASES — Makine-Parafraz / Paper-Mill İfade Tarayıcısı",
        title_en="TORTURED_PHRASES — Machine-Paraphrase / Paper-Mill Lexicon Detector",
        summary_tr=(
            "Bilimsel metinlerde bilinen 'tortured phrase' kalıplarını (ör. 'counterfeit "
            "consciousness', 'bosom peril') çevrimdışı sözlükle tespit eder "
            "(Cabanac et al. 2021)."
        ),
        summary_en=(
            "Detects known 'tortured phrases' (e.g. 'counterfeit consciousness', 'bosom peril') "
            "indicative of automated paraphrasing or paper-mill manuscripts (Cabanac et al. 2021)."
        ),
        remediation_tr=(
            "İşaretlenen kaynağın bütünlüğünü INSPECT-SR ile değerlendirin ve taslak "
            "metinde standart alan terminolojisini kullanın."
        ),
        remediation_en=(
            "Appraise flagged sources with INSPECT-SR and replace non-standard paraphrased "
            "terminology in your draft."
        ),
        fix_command="ri check stats-integrity --checks tortured_phrases --json",
        related_skill="audit-and-review-research",
        reference="Cabanac, Labbé & Magazinov (2021), PPS",
    ),
)


def _build_lookup_tables() -> tuple[dict[str, ExplainEntry], tuple[str, ...]]:
    by_key: dict[str, ExplainEntry] = {}
    canonical_codes: list[str] = []
    for entry in _EXPLAIN_ENTRIES:
        canonical_codes.append(entry.code)
        for token in (entry.code, *entry.aliases):
            upper = token.upper()
            by_key[upper] = entry
            by_key[upper.replace("-", "_")] = entry
            by_key[upper.replace("_", "-")] = entry
    return by_key, tuple(canonical_codes)


_EXPLAIN_LOOKUP, _CANONICAL_CODES = _build_lookup_tables()


def list_explain_codes(*, category: str | None = None) -> list[str]:
    """Return canonical ``ri explain`` codes, optionally filtered by category."""
    if category is None:
        return list(_CANONICAL_CODES)
    cat = category.strip().lower()
    return [entry.code for entry in _EXPLAIN_ENTRIES if entry.category == cat]


def list_explain_entries(
    *,
    locale: str = "en",
    category: str | None = None,
) -> list[dict[str, Any]]:
    """Return localized summary dicts for all registered explain codes."""
    cat = category.strip().lower() if category is not None else None
    out: list[dict[str, Any]] = []
    for entry in _EXPLAIN_ENTRIES:
        if cat is not None and entry.category != cat:
            continue
        out.append(entry.render(locale=locale))
    return out


def explain_code(code: str, *, locale: str = "en") -> dict[str, Any] | None:
    """Resolve an exit code, capability gate, evidence tier, or forensic code offline.

    Returns a localized dictionary or ``None`` when ``code`` is not recognized.
    """
    if not isinstance(code, str):
        return None
    cleaned = code.strip()
    if not cleaned:
        return None
    upper = cleaned.upper()
    entry = (
        _EXPLAIN_LOOKUP.get(upper)
        or _EXPLAIN_LOOKUP.get(upper.replace("-", "_"))
        or _EXPLAIN_LOOKUP.get(upper.replace("_", "-"))
    )
    if entry is None:
        return None
    return entry.render(locale=locale)


def suggest_explain_codes(raw_code: str, *, limit: int = 3) -> list[str]:
    """Suggest close canonical explain codes using stdlib ``difflib.get_close_matches``."""
    cleaned = str(raw_code or "").strip().upper()
    if not cleaned:
        return []
    matches = difflib.get_close_matches(
        cleaned,
        list(_EXPLAIN_LOOKUP.keys()),
        n=max(limit * 2, 6),
        cutoff=0.5,
    )
    seen: set[str] = set()
    canonical: list[str] = []
    for key in matches:
        entry = _EXPLAIN_LOOKUP[key]
        if entry.code not in seen:
            seen.add(entry.code)
            canonical.append(entry.code)
        if len(canonical) >= limit:
            break
    return canonical


__all__ = [
    "VALID_EXPLAIN_LOCALES",
    "ExplainEntry",
    "explain_code",
    "list_explain_codes",
    "list_explain_entries",
    "suggest_explain_codes",
]
