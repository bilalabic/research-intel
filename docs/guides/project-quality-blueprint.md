# Proje Kalite Mimari Planı (Master Project Quality Blueprint — `L0 → L4`)

> **TR / EN:** Bu rehber, yalnızca `research-intel` deposu için değil, **bundan sonra açacağınız her yeni araştırma veya yazılım projesini İlk Günden (Day 1) itibaren en üst %1 açık kaynak, yeniden üretilebilir bilim ve çoklu-ajan (AI-native) mühendislik kalitesine taşıyacak** kanıta dayalı, yeniden kullanılabilir ana kalite planıdır.
> Evidence-backed, reusable blueprint grounding every new research or software project in **Diátaxis**, **FAIR4RS**, **The Turing Way**, **TIER Protocol 4.0**, **OpenSSF OSPS Baseline (2026)**, **OSF Preregistration**, **ICMJE / GAIDeT**, and **2025–2026 AI-Native Repository Standards**.

---

## 1. Neden Bu Plan Var? (2025–2026 Ampirik Kanıtlar)

Kaliteli projeler sonradan temizlenerek değil, **ilk 15 dakikada doğru yapısal sınırlarla** kurulur. 2025–2026 dönemi hakemli denetimleri, disiplin kurulmayan projelerde şu 4 kronik arızanın kaçınılmaz olduğunu göstermektedir:

1. **Metadata Sapması (Metadata Drift):** *Shan (Ağustos 2026, arXiv:2608.17159)* tarafından incelenen 117 açık kaynak araştırma deposunun (≥2 metadata yüzeyi olan 62 deponun) **%83,9'unda (52/62)** `pyproject.toml`, `CITATION.cff`, `codemeta.json` ve `README.md` arasında çelişki tespit edilmiştir.
2. **Bağlam Vergisi (Context Tax):** *Gloaguen ve ark. (ETH Zurich, ICLR 2026, arXiv:2602.11988)* SWE-bench Lite ve CTXbench üzerinde otomatik `/init` ile şişirilen `AGENTS.md` dosyalarının başarı oranını artırmadan **+%20–23 maliyet** ve +2,45–3,92 ekstra adım eklediğini; yalnızca deterministik komutlar ve açık olmayan değişmezlerle sınırlandırılan yalın dosyaların değer ürettiğini kanıtlamıştır.
3. **Ajan Yapılandırma Kokuları (Six Agent-Config Smells):** *dos Santos ve ark. (IEEE SCAM 2026, arXiv:2606.15828)* 100 OSS deposunun **91'inde** en az bir koku saptamıştır: **Lint Leakage (%62)**, **Context Bloat (`>= 200` satır, %42)**, **Skill Leakage (%35 — görev iş akışlarının kök `AGENTS.md`'ye sızması)**, **Blind Reference**, **Init Fossilization** ve **Conflicting Instructions**.
4. **Felaket Hatırlama (Catastrophic Remembering):** *Chakrabarti (2026, arXiv:2608.11095)* 1.867 depoda 247.694 kuralı incelemiş; gerekçesiz (`ADR`/`CI` etiketsiz) kurallar silinmekten korkulduğu için `CLAUDE.md` boyutunun zamanla **+%226 büyüdüğünü**, kuralları gerekçe/ADR/CI etiketiyle işaretlemenin şişmeyi **%99,3 azalttığını** ve kural uyumunu **+%17,7 artırdığını** göstermiştir.

Bu plan, yukarıdaki 4 arızayı **mekanik, sıfır-LLM (Zero-LLM) kapılarla** kaynağında önler.

---

## 2. Çekirdek Standartlar Mimarisi

### 2.1 Diátaxis Dört-Kadrant Dokümantasyon Sözleşmesi ([diataxis.fr](https://diataxis.fr/))

Her belge **tek bir amaca** hizmet eder; farklı bir mod sızdığında ilgili belgeye çıkarılır ve bağlantı verilir (karışık-mod şişmesi yasaktır):

| Kadrant | Kullanıcı İhtiyacı | Sözleşme | Kanonik Ev |
| :--- | :--- | :--- | :--- |
| **Tutorial** *(Yaparak öğren)* | 60 saniyede çalışan ilk sonuç | Mutlu yol; sıfır seçenek/teori dökümü | `README.md` Quickstart |
| **How-To** *(Somut görev çöz)* | Kurulum, entegrasyon, özel paket | Eyleme dönük tarif; temel bilgiyi varsayar | `SETUP.md`, `docs/guides/`, `SKILL.md` |
| **Reference** *(Kesin teknik bilgi)* | Komut, şema, sürüm, atıf bakışı | Kod/parser ile birebir uyumlu nötr tablolar | `AGENTS.md` §6, `specs/schemas/`, `CHANGELOG.md`, `CITATION.cff` |
| **Explanation** *(Nedenini anla)* | Mimari, ödünleşimler, güvenlik, kararlar | Tasarım gerekçeleri ve ADR kaydı | `docs/ARCHITECTURE.md`, `SECURITY.md`, `docs/research/` |

### 2.2 Tek Doğruluk Kaynağı (Single Source of Truth — SSOT)

- **Her gerçek için tek sahip:** Sürüm/lisans/bağımlılıklar `pyproject.toml`'da; CLI dilbilgisi canlı parser'da; paket kuralları JSON/YAML şemalarında; mimari kararlar `docs/ARCHITECTURE.md` ADR kaydında yaşar.
- **Ayna Sözleşmesi (Mirror Contract):** Türetilmiş dosyalar (`.claude/skills/`, derlenmiş ajan rolleri, `CLAUDE.md` `@AGENTS.md` köprüsü) asla elle düzenlenmez; deterministik CLI ile üretilir ve `CI-G1..CI-G9` ile mekanik olarak doğrulanır.

### 2.3 Yeniden Üretilebilir Bilim ve OpenSSF Güvenlik Tabanı

- **Değişmez Ham Veri (TIER Protocol 4.0 / CCDS v2):** `data/raw/` salt-okunur (özel/büyükse `.gitignore` içinde) → `data/interim/` → `data/processed/` + `data/CODEBOOK.md`.
- **Yaşayan Araştırma Sözleşmesi (`RESEARCH_PLAN.md`, OSF Preregistration 2026):** Analiz öncesi araştırma soruları (RQs), hipotezler, değişkenler, dışlama ölçütleri, **"eğer–öyleyse" (if–then) olasılık ağacı**, doğrulayıcı vs. keşifsel ayrımı ve yalnızca ekleme yapılan **Sapmalar Günlüğü (Deviations Log)**.
- **Tek-Komut Yeniden Üretim ve Doğrulama:** Göreli yollar, sabitlenmiş kilit dosyası (`uv.lock` / `renv.lock`) ve tek doğrulama komutu (`./scripts/verify-local.sh` / `.\scripts\verify-local.ps1`).
- **Yapılandırılmış Yapay Zekâ Beyanı (ICMJE Ocak 2026 Böl. V, COPE Mart 2026, GAIDeT 7 Alan, RAISE):** AI katkısı 7 boyutta (*kavramsallaştırma, literatür taraması, metodoloji, veri analizi, yazım, danışmanlık/denetim, etik inceleme*) kaydedilir ve `ri export ai-disclosure` ile çıktı alınır.
- **EVERSE RSQKit 3-Katmanlı Ölçekleme:** Kalite titizliği proje boyutuna göre ölçeklenir: *Tier 1* (analiz betikleri) → *Tier 2* (paylaşılan araç takımı) → *Tier 3* (üretim altyapısı / çoklu-ajan işletim sistemi).
- **OpenSSF OSPS Baseline (`v2026.08.28`):** En az ayrıcalıklı CI (`permissions: contents: read`), özel güvenlik bildirimi (`SECURITY.md`), katkıcı sözleşmesi (`CONTRIBUTING.md`), makine-okunur atıf (`CITATION.cff`), küratörlü `CHANGELOG.md` ve sır/PII sızdırmaz `.gitignore`.

---

## 3. Proje Kalite Olgunluk Rubriği (`L0 → L4`)

Her yeni projede hedefinizi başlangıçta belirleyin ve her seviye geçişini **ölçülebilir geçme ölçütleriyle** doğrulayın:

| Seviye | Etiket | Dokümantasyon & Yönetişim | Yeniden Üretilebilirlik & Mühendislik | AI-Native & Mekanik CI |
| :-: | :--- | :--- | :--- | :--- |
| **L0** | **Ad-Hoc** *(Kaçınılmalı)* | Eksik veya duvar-metin `README`; lisans yok; dağınık plan dosyaları | Ham veri üzerine yazılıyor; sabit (hardcoded) mutlak yollar; test yok | `AGENTS.md` yok veya otomatik `/init` şişmesi; gizli anahtar sızıntısı riski |
| **L1** | **Structured** *(İlk 15 Dakika / Day 1)* | Yalın `README.md` (`<= 8–12 KB`), `LICENSE`, sır-korumalı `.gitignore`, `RESEARCH_PLAN.md` (veya `ADR-001`) | Değişmez `data/raw/`, göreli yollar, `pyproject.toml` (veya eşdeğer manifest), `.research/` geçici sandbox sınırı | Gerekçeli `AGENTS.md` (`<= 150–200L`) + 1-satırlık `CLAUDE.md` (`@AGENTS.md`), 0 symlink, 0 sır (`OSPS-BR-07.01`) |
| **L2** | **Reproducible** *(Aktif Geliştirme)* | Diátaxis ayrımı (`README` + `SETUP` + `docs/README.md`), `CHANGELOG.md` (`[Unreleased]`), `data/CODEBOOK.md` | Sabitlenmiş kilit dosyası (`uv.lock`), tek-komut `./scripts/verify-local.{sh,ps1}`, çevrimdışı `pytest` + `ruff` | İsteğe-bağlı `SKILL.md` (`<= 500L`, 1-seviye `references/`), 0 Lint/Skill Leakage, PR CI aktif |
| **L3** | **Verified** *(OSPS L1–L2 / Teslime Hazır)* | `CONTRIBUTING.md`, `SECURITY.md`, `CITATION.cff`, `.github/` PR & Issue şablonları, `docs/ARCHITECTURE.md` (ADR kaydı), GAIDeT/ICMJE beyanı | Dal koruması (`OSPS-AC-03.01`), `permissions: contents: read` CI, 3-OS × Python matrisi, `mypy` `0` hata | Sıfır-LLM doc-drift CI (CLI-vs-Docs + metadata eşliği + bağlantı kontrolü), SHA-256 köken zinciri, katı `CG1..CG5` kapıları |
| **L4** | **SOTA Autonomous** *(OSPS L2–L3 / Referans Sınıfı)* | Tam Diátaxis haritası, çift dilli (TR/EN) şablonlar, destek/EOL politikası, temiz `sdist`/`wheel` paketleme | AMPİRİK kapsama (`>= %85` AST satır) + mutasyon denetimi (`%100` kritik mutant öldürme), adli metabilim & sapma izleme (`living-watch`, `claim-drift`) | ADR/CI etiketli kurallar, 3-host rol derleyici (`CI-G1..CI-G9` 9/9), yeniden kullanılabilir Day-1 Kickoff planı ve eval/kırmızı-takım paketi (`ADV-01..08`) |

---

## 4. 7 Maddelik Day-1 Proje Başlatma Protokolü (İlk 15 Dakika)

Her yeni proje açtığınızda — ister bilimsel bir araştırma çalışması ister bir yazılım reposu olsun — ilk kod/metin satırından önce şu **7 adımı** uygulayın:

### Adım 1 — Kök Vitrin (`README.md`) + Lisans (`LICENSE`)
- 15 saniyede değer önerisi, durum rozetleri, 60 saniyelik Quickstart (3–5 komut), kompakt mimari şema ve dokümantasyon haritası.
- Hedef boyut: **`~6–12 KB` (`~110–170` satır)**. Uzun kurulum tariflerini `SETUP.md`'ye, tüm bayrak dökümlerini referans tablolarına taşıyın.

### Adım 2 — Yaşayan Sözleşme (`RESEARCH_PLAN.md` veya `docs/ARCHITECTURE.md`)
- **Araştırma projeleri için (`ri init`):** `RESEARCH_PLAN.md` içinde araştırma soruları (RQs), hipotezler, başarı ölçütleri, veri yönetim planı (DMP), if-then olasılık kuralları ve append-only Sapmalar Günlüğü.
- **Yazılım/mühendislik projeleri için:** `docs/ARCHITECTURE.md` içinde katman sınırları, güven sınırları ve `ADR-001` başlangıç kararı.

### Adım 3 — Sır, PII ve Geçici Sandbox Sınırı (`.gitignore`)
- İlk commit'ten önce `.env`, `.env.*` (`!.env.example`), `*.pem`, `*.key`, `.venv/`, `.research/`, `.vscode/`, `.idea/`, `.claude/settings.local.json`, `data/raw/` (özel/büyük veriler için) ve `sources/pdfs/` yollarını `.gitignore`'a ekleyin.
- API anahtarları asla URL sorgu parametresine, önbelleğe, loglara veya test fikstürlerine yazılmaz.

### Adım 4 — Tek Doğruluk Kaynağı Dokümantasyon İskeleti (`docs/README.md`)
- Kök belgeleri ilk günden ayırın: `README.md` (Tutorial/Vitrin), `SETUP.md` (How-To Kurulum), `CONTRIBUTING.md` (Geliştirici & AI PR Beyanı), `SECURITY.md` (Tehdit Modeli), `CHANGELOG.md` (`[Unreleased]`), `CITATION.cff` (v1.2.0).
- Kişisel bilgisayar yolları (`C:/Users/...`), eski oturum UUID'leri veya geçici scratch notları asla Git deposuna konmaz.

### Adım 5 — Yalın, Gerekçe-Etiketli Kök Ajan Anayasası (`AGENTS.md` + `CLAUDE.md`)
- `AGENTS.md` dosyasını **`<= 200` satır / `<= 16 KB`** sınırında tutun.
- Yalnızca deterministik komutları, fail-closed değişmezleri ve kritik mimari sınırları yazın; her kritik kuralın yanına `(ADR-xxx)` veya `(CI-Gx)` etiketi koyun (Catastrophic Remembering koruması).
- Claude Code için fiziksel 1–3 satırlık `CLAUDE.md` (`@AGENTS.md`) köprüsü kurun; asla symlink kullanmayın.
- Tekrarlayan görev iş akışlarını `AGENTS.md` içine değil, isteğe-bağlı `.agents/skills/<kebab-name>/SKILL.md` (`<= 500L`) altına yerleştirin.

### Adım 6 — Tek-Komut Deterministik Kalite Betiği (`scripts/verify-local.{sh,ps1}`)
- Linux/macOS için saf LF `scripts/verify-local.sh` ve Windows için saf CRLF `scripts/verify-local.ps1` oluşturun.
- `uv run --frozen` (veya kilitli eşdeğeri) kullanarak yerel doğrulamanın kilit dosyasını sessizce değiştirmesini engelleyin; CI (`.github/workflows/ci.yml`) `permissions: contents: read` ve `--frozen` / `--no-sync` ile çalışsın.

### Adım 7 — Yeniden Üretilebilir Veri / Kaynak / Çıktı Ayrımı
- **Araştırma çalışma alanı (`ri init ./my-study --pack <id> --locale tr|en --with-templates --json`):**
  - `README.md` & `RESEARCH_PLAN.md` *(sürümlenir)*
  - `data/raw/` *(değişmez; özel/büyükse git-ignored)* → `data/interim/` → `data/processed/` + `data/CODEBOOK.md`
  - `sources/catalog.json`, `sources/appraisal.jsonl`, `knowledge/{evidence,claims}.jsonl` *(sürümlenir)*; `sources/pdfs/` *(git-ignored)*
  - `analysis/` (betikler/istatistik) → `outputs/` (taslaklar, tablolar, şekiller, `ai_disclosure.md`)
  - `state/workflow.json` & `logs/provenance.jsonl` (SHA-256 zincirli) *(sürümlenir)*
  - `.research/` (önbellek, FTS5 indeksi, SHA-256 inceleme paketleri, toplu iş kayıtları) *(git-ignored)*
- **Yazılım deposu:** `src/` (çekirdek kod), `tests/` (%100 çevrimdışı deterministik testler), `specs/` (şema/rol sözleşmeleri), `docs/` (Diátaxis belgeler), `scripts/` (doğrulama otomasyonu).

---

## 5. Sapma Önleme ve Bağlam Hijyeni Oyun Kitabı (Anti-Drift & Context-Hygiene Playbook)

Proje büyüdükçe kalitenin sessizce erimesini engelleyen 6 operasyonel disiplin:

### 5.1 Mekanik Sıfır-LLM Dokümantasyon Sapma Kapıları
1. **Metadata Eşliği:** `pyproject.toml` (`version`) == `src/<pkg>/__init__.py` (`__version__`) == `CITATION.cff` (`version`) == `CHANGELOG.md` en üst sürüm başlığı.
2. **CLI-vs-Docs Dilbilgisi Denetimi (`CI-G9`):** Canlı `argparse`/`click` ayrıştırıcısına karşı `README.md`, `SETUP.md`, `AGENTS.md`, tüm `SKILL.md` / `references/*.md` ve rol istemlerindeki komutları mekanik olarak doğrula.
3. **Bağlantı ve Dosya Yolu Bütünlüğü:** Göreli Markdown bağlantılarının Git ağacında mevcut olduğunu ve kişisel yol / geçici UUID sızmadığını kontrol et.
4. **Bayat Sürüm & Rakam Bekçisi:** Sürüm yükseltmelerinde eski sürüm dizgilerini (`v2.1`, `v2.2`), test sayılarını ve LOC tablolarını `CHANGELOG.md` dışındaki güncel belgelerde güncelle.
5. **Ajan Yapılandırma Bütçe ve Koku Denetimi (`CI-G1..CI-G8`):**
   - `AGENTS.md <= 200L / 16 KB`, `CLAUDE.md <= 15L`, `SKILL.md <= 500L / 24 KB`, 0 symlink, 0 boş/hayalet ayna.
   - **Lint Leakage yasak:** Biçimlendirme kurallarını LLM istemine yazmak yerine `ruff`/`mypy` çalıştır.
   - **Skill Leakage yasak:** Göreve özgü adım dizilerini kök `AGENTS.md` yerine ilgili `SKILL.md` içine taşı.
   - **Blind Reference yasak:** Her dış belge bağlantısının yanına hangi soruyu yanıtladığını 1 cümleyle yaz.
6. **Ölü Kod ve Döngü Bekçisi:** Yeni alt paket ithalat döngülerini AST testiyle engelle (`test_master_07_arch_cycles_contracts.py`); şişen modülleri %100 geriye uyumlu cephe (facade) deseniyle modülerleştir.

### 5.2 Uzun Soluklu Ajan Oturumlarında Bağlam Çürümesi (Context-Rot) Koruması
- **Durumu Dışsallaştır:** Kanonik proje durumunu kısa (`< 4 KB`) yapısal dosyalarda (`state/workflow.json`, `RESEARCH_PLAN.md`, `decisions.md`) tut; uzun sohbet geçmişine güvenme.
- **Geniş Okuma İzolasyonu:** Çok dosyalı taramaları, ikili PRISMA elemelerini (`prisma-screener`), PDF kanıt çıkarımını (`paper-reader`), iddia doğrulamayı (`evidence-verifier`) ve alıntı bağlamı denetimini (`semantic-auditor`) kısa ömürlü, yalıtılmış alt ajanlara ver.
- **Çift-Kapılı Kalite Hattı (Author ≠ Judge ≠ Verifier):** Hiçbir kritik üretim kodu, analiz veya makale bölümü yalnızca yazarı tarafından onaylanmaz; salt-okunur hakem incelemesi + mekanik doğrulayıcı çalıştırılır.
- **2-Tur Devre Kesici:** Bir inceleme/düzeltme döngüsü 2 turda kapanmıyorsa körü körüne 3. tura girme; kök neden ve mimari sapma analizi yap.

---

## 6. Yayın / Teslim Öncesi 7-Kapılı Denetim Kontrol Listesi (Pre-Release / Pre-Submission Audit)

Her sürüm etiketi (`vX.Y.Z`), tez teslimi, makale gönderimi veya TÜBİTAK/hibe başvurusu öncesinde aşağıdaki **7 kapının tamamı çıkış kodu `0`** ile geçmelidir:

| # | Kapı | Komut / Mekanik Doğrulama | Geçiş Ölçütü |
| :-: | :--- | :--- | :--- |
| **1** | **Kod, Tip, Test & Adaptör Kapısı** | `./scripts/verify-local.sh` *(veya Windows: `.\scripts\verify-local.ps1`)* | `ruff = 0`, `mypy = 0`, `pytest` %100 geçiş (`0` failed/skipped), `compile-roles --check` fresh, `CI-G1..CI-G9` 9/9 PASS |
| **2** | **Bilimsel Bütünlük & Çalışma Alanı Süpürmesi** | `ri check all --strict --workspace <ws> --json` | `exit_code = 0`: `CG1..CG5`, gizlilik, çapraz-belge tutarlılık, yazım, 15 adli `stats-integrity`, `claim-drift`, çevrimdışı `living-watch`, SHA-256 `provenance-chain` |
| **3** | **Aktif Domain Pack Doğrulaması** | `ri pack check --strict --workspace <ws> --json` | `exit_code = 0`: tüm paket kuralları (bölüm, kelime, tablo toplamı, DOI, yasak kalıplar) temiz |
| **4** | **Metadata, Kilit & Dağıtım Eşliği** | `uv build --wheel --sdist` & `git diff uv.lock` | `pyproject.toml == __init__.__version__ == CITATION.cff == CHANGELOG.md`; `uv.lock` istemsiz fark = `0` B; `sdist`/`wheel` temiz |
| **5** | **Diátaxis & Ajan Hijyen Denetimi** | `ri sync-adapters --check --json` + bağlantı/boyut kontrolü | `README.md` yalın (`<= 12 KB`), `AGENTS.md <= 200L/16KB`, 0 symlink, 0 kırık bağlantı, 0 kişisel yol/UUID |
| **6** | **Kapsama & Mutasyon Güvencesi** *(yazılım sürümleri)* | Çevrimdışı kapsama + güvenlik/matematik mutasyon testi | Kritik çekirdek modüllerde yüksek satır kapsamı ve güvenlik/bütünlük mutantlarında `0` sağ kalan mutant |
| **7** | **Gizlilik & Yapay Zekâ Beyanı (ICMJE / GAIDeT)** | `ri check privacy --strict --workspace <ws> --json` & `ri export ai-disclosure --workspace <ws> --json` | 0 PII/sır sızıntısı; güncel ICMJE 2026 / GAIDeT / TÜBİTAK ÜYZ beyanı dışa aktarılmış ve insan tarafından onaylanmış |

---

## 7. Birincil Kaynaklar (2024–2026)

1. **Diátaxis Documentation Framework:** https://diataxis.fr/
2. **OpenSSF OSPS Baseline (`v2026.08.28`):** https://baseline.openssf.org/versions/2026-08-28.html
3. **CNCF TechDocs Mirroring Analysis (2026):** https://contribute.cncf.io/techdocs/analyses/2026/hivecommons/analysis/
4. **Keep a Changelog (`1.1.0`):** https://keepachangelog.com/en/1.1.0/
5. **The Turing Way — Research Compendia:** https://book.the-turing-way.org/reproducible-research/compendia/
6. **EVERSE RSQKit (Research Software Quality Kit):** https://github.com/EVERSE-ResearchSoftware/RSQKit
7. **TIER Protocol 4.0:** https://www.projecttier.org/tier-protocol/protocol-4-0/
8. **Cookiecutter Data Science (CCDS v2):** https://cookiecutter-data-science.drivendata.org/
9. **OSF Preregistration Guidelines:** https://help.osf.io/article/330-welcome-to-registrations
10. **ICMJE Artificial Intelligence Recommendations (Jan 2026, Sec. V):** https://www.icmje.org/recommendations/browse/artificial-intelligence/
11. **GAIDeT — Generative AI Delegation Taxonomy (*Suchikova et al., 2025/2026*):** https://www.tandfonline.com/doi/full/10.1080/08989621.2025.2544331
12. **Agent Skills Open Specification:** https://agentskills.io/specification
13. **Gloaguen et al. (ETH Zurich, ICLR 2026) — Context Tax of `AGENTS.md`:** https://arxiv.org/abs/2602.11988
14. **dos Santos et al. (IEEE SCAM 2026) — Six Agent-Config Smells:** https://arxiv.org/abs/2606.15828
15. **Chakrabarti (2026) — Catastrophic Remembering & Rationale Tagging:** https://arxiv.org/abs/2608.11095
16. **Shan (Aug 2026) — Metadata Drift Across OSS Research Repos:** https://arxiv.org/abs/2608.17159
