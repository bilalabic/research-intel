# Akademik Türkçe Yazım, Üslup ve Anlamsal Eleştiri Rehberi (`locale: "tr"`)

## 1. Üç Katmanlı Yazım ve Köken Denetimi (Katman 0 Mekanik Taban + Katman 1 Anlamsal Triyaj + Katman 2 Eleştiri)

Yazım kalitesi **üç katmanlı** denetlenir: **Katman 0** deterministik araçlar (`ri check writing <dosya.md> --lang tr --strict --json`, `ri check claim-drift`, `ri check stats-integrity`) yalnızca hızlı bir mekanik tabandır (`writing-tr.json` abartı, belirsizlik, uzun cümle ve yer tutucuları yakalar) — bu tabandan geçmek metnin bilimsel olarak kusursuz olduğu anlamına gelmez; **Katman 1** yalıtılmış `fast` katmanlı `semantic-auditor` iddia kayması ve 4 sınıflı atıf bağlamı triyajı yapar; **Katman 2** ise güçlü Host Agent ile aşağıdaki **5 Anlamsal Eleştiri** eksenini tek tek denetler:

| Anlamsal Risk | Türkçe Metinde Tipik Belirti | Doğru Akademik Düzeltme |
| :--- | :--- | :--- |
| **1. Korelasyon-Nedensellik Kayması** | Kesitsel/gözlemsel veride *"X, Y'ye neden olmaktadır"*, *"X, Y'yi artırdığını kanıtlamaktadır"* | *"X ile Y arasında istatistiksel olarak anlamlı bir ilişki gözlenmiştir"* (tasarıma uygun fiil) |
| **2. Abartı / Spin (Overclaim)** | Anlamsız birincil sonucu gizleyip alt gruptan sonuç çıkarmak; küçük `N` pilot çalışmayı genellemek; `L2`/`L3` kaynağı tam metin okumuş gibi aktarmak | Birincil sonucu güven aralığıyla açıkça verin; kapsamı örneklem ve kanıt katmanıyla (`L1`/`L2`/`L3`) sınırlayın |
| **3. Yöntem-Bulgu Kopukluğu** | Yöntemde tanımlanmayan test/metriğin Bulgular'da belirmesi veya Amaçlar'daki bir hedefin Bulgular/Tartışma'da unutulması | Her araştırma sorusunu Yöntem -> Bulgu -> Tartışma zincirinde birebir eşleştirin |
| **4. Eksik veya Gömülü Sınırlılıklar** | Tek merkezli örneklem, düşük güç, karıştırıcı değişken, ölçüm hatası veya `L2` özet kısıtının saklanması | Yöntem/Tartışma içinde ayrı ve görünür bir *Sınırlılıklar* paragrafı/alt başlığı koruyun |
| **5. Dergi / Jüri Tonu Uyumsuzluğu** | Pazarlama dili, savunmacı üslup veya öneri metninde bitmiş çalışma gibi geçmiş zaman kullanımı | Öneride gelecek/geniş zaman (*"değerlendirilecektir"*), sonuç raporunda geçmiş zaman (*"gözlenmiştir"*); nesnel, doğrulanabilir hakem dili |

## 2. Mekanik Tabanın Yakaladığı Kalıplar (`writing-tr.json`)

- **Abartı/pazarlama sıfatları:** *"devrim niteliğinde"*, *"eşsiz"*, *"kusursuz"*, *"dünyada ilk"*, *"çığır açan"*, *"son derece kritik"*.
- **Gerekçesiz belirsizlik:** *"yeterince çalışılmamıştır"*, *"çeşitli yöntemlerle"*, *"uygun analizler yapılacaktır"*, *"gerekli önlemler alınacaktır"*.
- **Çeviri kokan edilgen yığınlar ve aşırı uzun cümleler:** Tek nefeste 40+ kelimelik karmaşık cümleleri açık, etkin ve öznesi belli akademik cümlelere bölün.

## 3. Sayı, Yüzde, Ondalık ve Terminoloji Kuralları

- **Yüzde ve ondalık:** Türkçe metinde yüzde işareti sayının **önüne** yazılır (`%95 GA`, `%12,4`; boşluk yok). Ondalık ayırıcı **virgül** (`0,87`, `p = 0,012`), binlik ayırıcı noktadır (`12.000 TL`).
- **İngilizce özet (Abstract) tutarlılığı:** Tüm sayılar, birimler ve başarı eşikleri Türkçe metinle birebir aynı olmalıdır (`%90` <-> `90%`, `0,87` <-> `0.87`).
- **Terminoloji birliği:** Aynı kavram için belge boyunca tek Türkçe karşılık seçin (*kesinlik*, *duyarlılık*, *yapı geçerliği*, *güven aralığı*, *karıştırıcı değişken*); ilk geçişte gerekirse parantez içinde İngilizce karşılığını verin.
- **Kısaltmalar:** İlk geçişte açık yazın (ör. *Üretken Yapay Zekâ (ÜYZ)*); başlıkta gereksiz kısaltma kullanmayın.

## 4. Kaynakça ve Atıf Tutarlılığı (`ri export bib|csl`)

- Kurum/fon çağrısına göre TÜBİTAK *Bibliyografik Verilerin Düzenlenmesi* veya Türkçe APA 7 biçimini tutarlı uygulayın.
- Metindeki her atıf kaynakçada, kaynakçadaki her kayıt metinde yer almalı; DOI sahibi her kaynakta DOI bulunmalıdır.
