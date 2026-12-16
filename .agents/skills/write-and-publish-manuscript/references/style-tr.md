# Akademik Türkçe Yazım ve Üslup Rehberi (`locale: "tr"`)

## Temel Akademik Türkçe İlkeleri

1. **Kesinlik ve Kanıt Kalibrasyonu:**
   - Gözlemsel/korelasyonel bulgularda *"ilişkilidir"*, *"birlikte gözlenmektedir"* kullanın; *"kanıtlamaktadır"*, *"kesin olarak neden olmaktadır"* ifadelerinden kaçının.
   - Planlanan hedeflerde gelecek/geniş zaman (*"değerlendirilecektir"*, *"ölçülür"*), tamamlanmış bulgularda geçmiş zaman (*"gözlenmiştir"*, *"elde edilmiştir"*) kullanarak hedef-sonuç sınırını net tutun.
2. **Hakemlerin Olumsuz Karşıladığı Kalıpları Temizleyin (`writing-tr.json`):**
   - Abartı/pazarlama sıfatları: *"devrim niteliğinde"*, *"eşsiz"*, *"kusursuz"*, *"dünyada ilk"*, *"çığır açan"*, *"son derece kritik"*.
   - Gerekçesiz belirsizlik: *"yeterince çalışılmamıştır"*, *"çeşitli yöntemlerle"*, *"uygun analizler yapılacaktır"*, *"gerekli önlemler alınacaktır"*.
   - Çeviri kokan edilgen yığınlar ve gereksiz uzun cümleler (cümle uzunluğu eşiğini `ri check writing --lang tr` ile denetleyin).
3. **Sayı, Yüzde ve Ondalık Biçimi:**
   - Türkçe metinde yüzde işareti sayının **önüne** yazılır (`%95 GA`, `%12,4`); boşluk bırakılmaz.
   - Türkçe tablo ve metinlerde ondalık ayırıcı **virgüldür** (`0,87`, `p = 0,012`); binlik ayırıcı noktadır (`12.000 TL`).
   - İngilizce özet (Abstract) varsa tüm sayılar, birimler ve eşikler Türkçe metinle birebir aynı olmalıdır (`%90` <-> `90%`).
4. **Terminoloji Tutarlılığı:**
   - Aynı kavram için belge boyunca tek Türkçe karşılık seçin (ör. *doğruluk*, *kesinlik*, *duyarlılık*, *yapı geçerliği*, *güven aralığı*) ve ilk geçtiği yerde gerekirse parantez içinde İngilizce karşılığını verin.
   - Kısaltmaları ilk geçişte açık yazın (ör. *Üretken Yapay Zekâ (ÜYZ)*); başlıkta gereksiz kısaltma kullanmayın.
5. **Kaynakça ve Atıf Biçimi (`ri export bib|csl`):**
   - Kurum/fon çağrısına göre TÜBİTAK *Bibliyografik Verilerin Düzenlenmesi* veya Türkçe APA 7 biçimini tutarlı uygulayın.
   - Metindeki her atıf kaynakçada, kaynakçadaki her kayıt metinde yer almalı; DOI sahibi her kaynakta DOI bulunmalıdır.
