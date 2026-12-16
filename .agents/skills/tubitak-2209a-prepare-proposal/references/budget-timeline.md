# TÜBİTAK 2209-A Budget and Work Plan (Çalışma Takvimi) Reference

## Allowed vs. Excluded Budget Items (`T02 §2.1.1`, `§2.1.2`, `T01`)

- **Ceiling:** Read from `rules.budget.max_tl` (`12.000 TL` for 2026). Leave a small buffer for VAT/price fluctuations rather than maxing out to the exact lira without valid proformas.
- **Permitted 4 Categories (Entered ONLY in TYBS Budget Screen; immutable after call closes):**
  1. `Makine Teçhizat` (Equipment/Hardware — note: durable inventory items require university inventory registration in the Final Report!)
  2. `Hizmet Alımı` (External services, lab tests, transcription, hosting/API usage if eligible and invoiced)
  3. `Sarf Malzemesi` (Consumables, reagents, sensors, testing kits)
  4. `Ulaşım` (Project fieldwork travel only)
- **Strictly Excluded Items (Never Request):**
  - Conference registration / katılım ücreti
  - Publication / APC / yayın ücretleri
  - Patent filing costs
  - Accommodation / konaklama
  - Daily per diem / food / gündelik (yeme-içme)
  - Student stipends or salaries (PTİ)
- **Financial Compliance:**
  - Bank IBAN entered in TYBS MUST belong to the student project coordinator (`proje yürütücüsü`).
  - Every expenditure requires an official invoice (`fatura`) issued in the name of the coordinator or a project partner; unnamed receipts (`isimsiz fiş`) are invalid and require refund (`T02 §6.2`).
  - Zero-budget projects are valid ("Destek İstemiyorum").

## Work Plan (`3.1 Çalışma Takvimi`) Validation Rules (`T03`)

1. **Four Required Columns:** `Proje Süresi (Ay)` | `Faaliyetler` | `Kim(ler) Tarafından Gerçekleştirileceği` | `Başarı Ölçütü ve Katkısı`.
2. **Contribution Total:** Sum of percentage weights across all work packages MUST equal exactly **`100%`**.
3. **Forbidden Standalone Work Packages (`rules.work_plan.forbidden_steps`):**
   - `Literatür taraması` (embed inside problem framing/protocol design, not a standalone WP)
   - `Sonuç raporu yazımı`
   - `Sonuçların paylaşımı / yayın hazırlanması`
   - `Malzeme / ekipman alımı`
4. **Duration & Workload Realism:**
   - Total span `<= rules.duration.max_months` (2026: `12` months; shorter 6–9 month scopes are often stronger for undergraduate teams).
   - Every WP must state a concrete deliverable, explicit dependency on prior WP outputs, non-overlapping personal workload, and a quantitative or observable success threshold.
   - Link every requested budget line explicitly to the exact WP that requires it.
