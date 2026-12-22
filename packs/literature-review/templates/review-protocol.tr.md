# Sistematik Derleme Protokolü (PRISMA-P / PRISMA 2020)

<!--
Aşama 1 (protocol) başlangıç şablonu. Resmi taramaya başlamadan önce protokolü
(ör. PROSPERO / OSF) kaydedin ve `ri pack check` çalıştırmadan önce tüm yer tutucuları doldurun.
-->

## Protokol Künyesi

- **Derleme Başlığı:** TBD
- **Protokol Kaydı (PROSPERO / OSF):** TBD
- **Araştırma Ekibi ve Roller:** TBD
- **Hedef Dil:** `tr` / `en`

## 1. Araştırma Soruları ve Amaçlar

<!-- Yapılandırılmış araştırma sorusunu/sorularını PICO, SPIDER veya PCC çerçevesiyle tanımlayın. -->

TBD

| Bileşen | Tanım |
| :--- | :--- |
| Popülasyon / Problem (P) | TBD |
| Müdahale / Maruziyet (I) | TBD |
| Karşılaştırıcı (C) | TBD |
| Sonuç Ölçütleri (O) | TBD |
| Çalışma Tasarımı / Zaman Aralığı | TBD |

## 2. Uygunluk Ölçütleri (Dahil Etme ve Dışlama Ölçütleri)

<!-- Seçim yanlılığını önlemek için dahil etme ve dışlama ölçütlerini açıkça belirtin. -->

| Ölçüt | Dahil Etme | Dışlama |
| :--- | :--- | :--- |
| Yayın Türü | Hakemli ampirik çalışmalar, VoR kontrolü yapılmış doğrulanmış ön baskılar | Editoryal notlar, doğrulanmamış blog yazıları, geri çekilmiş çalışmalar |
| Dil | TBD | TBD |
| Tarih Aralığı | TBD | TBD |
| Yöntem | TBD | TBD |

## 3. Arama Stratejisi ve Bilgi Kaynakları

<!-- Taranan tüm veri tabanlarını, son tarama tarihini ve tekrarlanabilir Boolean sorgularını belgeleyin. -->

- **Veri Tabanları:** OpenAlex, Crossref, Europe PMC, arXiv, TR Dizin, DergiPark (uygun olduğu ölçüde)
- **Gri Literatür ve Kartopu Tarama:** Çekirdek çalışmalarda ileri/geri atıf taraması
- **Tekrarlanabilir Boolean Arama Sorgusu:**
  ```text
  ("kavram A" OR "eş anlamlı A") AND ("kavram B" OR "eş anlamlı B")
  ```

## 4. Tarama ve Seçim Süreci ile Veri Çıkarımı

<!-- Mükerrer kayıt ayıklama kurallarını, çift değerlendirici taramasını, insan hakem sürecini ve veri çıkarım şemasını belirtin. -->

- **Mükerrer Kayıt Ayıklama:** Kesin DOI eşleştirme ve ardından normalize edilmiş başlık + yazar + yıl eşleştirmesi.
- **Tarama Protokolü:** İki aşamalı bağımsız çift tarama (Başlık/Özet -> Tam Metin), 12 kodlu dışlama taksonomisi ve zorunlu insan hakem kararı.
- **Veri Çıkarım Alanları:** Çalışma kimliği, yazar/yıl, ülke/ortam, örneklem büyüklüğü, tasarım, müdahale, temel bulgular, etki büyüklükleri/güven aralıkları, kanıt düzeyi (`L1`/`L2`/`L3`), sınırlılıklar.
- **Yanlılık Riski / Kalite Değerlendirme Aracı:** TBD (ör. RoB 2, ROBINS-I, JBI, MMAT).

## 5. Planlanan Kanıt Sentezi

<!-- Nicel meta-analiz koşullarını (heterojenlik I^2, rastgele etkiler modeli) veya anlatısal/tematik sentez planını belirtin. -->

TBD
