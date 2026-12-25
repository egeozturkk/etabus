# ETA: durum, kısıtlar ve beyin fırtınası (2026-10-17)

Bu belge, beyin fırtınası için tek başına okunabilecek bir özettir. "§5d-…" biçimindeki atıflar yazarın yayımlanmamış ölçüm günlüğünedir.

---

## 1. Ürün ve hedef

- İstanbul'a özel, Moovit düzeyinde çok modlu yolculuk planlayıcı: seçenekler, yürüme, "kaçta çıkmalıyım", riskli aktarma uyarısı, son seferler.
- Fark yaratacak iki şey: daha doğru **varış süresi (ETA)** ve daha az reklam.
- Tek geliştirici. Rota motoru açık kaynak MOTIS. ETA'yı biz üretip MOTIS'e GTFS-RT olarak veriyoruz.
- Kullanıcıya gösterilecek cevaplar:
  - "Otobüs durağa kaçta gelir?" (yolculuk başlamadan önce)
  - "Bu bacak ne kadar sürer?" (yolculuk sırasında)
  - Tahminin güvenilirliği ("canlı GPS" mi "tarife" mi, ne kadar emin).

## 2. Kısıtlar (değiştiremeyeceğimiz şeyler)

| Kısıt | Ayrıntı | Sonucu |
|---|---|---|
| **İstek limiti** | İETT konum servisi saatte 100 istek, IP başına. Biz 90'da duruyoruz. Aşınca saatlerce engel. | Filoyu dakikada 1 çekiyoruz (60/saat); kalan ~30 istek Pendik pilot hatlarının hat bazlı konumuna. |
| **Filo verisinde hat yok** | Tüm filo çağrısı: kapı no, konum, saat, hız, garaj, operatör. Hangi hatta olduğu yok. | Araç → hat etiketini kendimiz çıkarıyoruz (iz eşleştirme + geçmiş + model). |
| **Konum sıklığı ve gecikmesi** | Her aracın konumu kaynakta ~60 sn'de bir güncelleniyor, bize ~40 sn gecikmeli geliyor. | Daha sık çekmek bilgi katmaz. Bir durak geçişi en erken ~1–2 dk sonra biliniyor. |
| **Görev arşivi ertesi gün** | Hangi aracın hangi saatler arasında hangi güzergahta çalıştığı (planlı/gerçek başlama, bitiş) ertesi sabah 04:30'da geliyor. 3 yıl geriye var. | Geçmiş için kesin etiket ve eğitim verisi var; canlıda yok. |
| **Tam filo konumu sadece 13 Ekim'den beri** | Arşiv 1 yıl geriye var ama dakikalık konum yok. | Durak geçişleri ve segment süreleri ancak 13 Ekim 2026'dan itibaren birikiyor (şu an 4–5 gün). |
| **GTFS zayıf** | İBB İETT GTFS'inde sadece ilk ve son durak saati var, ara duraklar boş. Nisan 2026 tarihli, bugünkü planlı kalkışlarla %68 tutuyor. `shapes.txt` yok. | Ara durak süreleri ölçülmek zorunda. Tarifeyi her gün planlı kalkış servisinden yeniden üretiyoruz (%94 tutuyor). |
| **Güzergah geometrisi** | İBB "Hat Güzergahları" GeoJSON'u: 7.401 varyant, 801 hat. Bazı hatların geometrisi yok (görevlerin ~%5'i). | Bu hatlarda iz eşleştirme ve durak geçişi çıkmıyor. |
| **Lisans** | İBB Açık Veri: ticari kullanım serbest, kaynak atfı zorunlu, İBB onaylı gibi sunulamaz. ERA5 CC BY 4.0. | |
| **Kaynaklar** | Küçük bir bulut sunucusu (2 çekirdek, 8 GB). Kod saf Python standart kütüphanesi (canlı tarafta numpy yok). | Bellek ve CPU bütçesi sınırlı; model basit kalmalı ya da önceden hesaplanmalı. |
| **Kural** | Sahte/özel API'ler (Mobiett, durak.iett.gov.tr CAPTCHA), yetki istenen TCDD API'si, limiti aşmak için çoklu IP kullanılmıyor. | |

## 3. Elimizdeki veri

- **Canlı (sunucuda 7/24):** tüm filo konumu (dakikada 1), pilot hat konumları, planlı kalkışlar (her gece 783 hat), duyurular, İBB trafik indeksi, trafik olayları, metro durum.
- **Geçmiş:** 1 yıllık görev arşivi (16,7 milyon sefer), 3 yıla kadar geriye çekilebilir. ERA5 saatlik hava (5 nokta, 2023–2026). Saatlik trafik indeksi (2025-09 → bugün). Takvim (`ref/takvim.csv`: tatiller, bayramlar, okul dönemleri, Ramazan).
- **Türetilmiş (her gece):** durak geçiş zamanları (günde ~1,9 milyon), segment tablosu, güncel İETT tarifesi.
- **Diğer modlar:** metro/tramvay/füniküler (Metro İstanbul API'sinden tam tarife, hafta içi/Cmt/Paz), Marmaray ve M11 (sefer aralığı tabanlı), Şehir Hatları vapurları (tarife PDF'inden). Bunlarda canlı veri yok.

## 4. Kurduğumuz zincir (sunucuda çalışan hali)

```
filo konumu (dk'da 1)
  → araç → hat etiketi (iz eşleştirme + araç geçmişi + garaj havuzu + model vetosu)
  → güzergah varyantı (eşit uyanlar arasında: aracın geçmişi, planlı kalkışa uyum)
  → güzergah üzerindeki konum (ölçü) → durak geçişleri (ara değer)
  → ETA Seviye 2: segment tablosu × şehir oranı, yakın zamanda geçen otobüslerin süresi
  → sefer eşleştirme (tahmini kalkış ↔ planlı kalkış) → GTFS-RT TripUpdates → MOTIS
gece: dünün arşivi → durak geçişleri → öz-ölçüm → segment tablosu (son 28 gün) → güncel tarife
```

### 4.1 Etiketleme (araç hangi hatta?)
- Son 60 dk'lık iz, güzergah geometrilerine oturtulur. Hattın puanı, izin ne kadarını açıkladığı.
- Birden çok hat uyuyorsa: araç son 7 günde yalnız birinde ≥2 gün çalıştıysa o.
- Basit bir lojistik model kararı veto eder (olasılık < 0,4 ise etiket yok). Model girdileri: geometri oranı, geçmiş, bugünkü etiket, kalkış ipucu, garaj.
- Art arda 2 aynı karar gerekiyor.
- Sonuç (15 Ekim, model başka günde eğitildi): seferdeki anların %57'si etiketli, **isabet %98,3**. Seferde olmayan araca yanlış hat etiketi %3.
- Zayıf yerler: seferin ilk 10 dakikası (%37 etiket), sabah 05–06 (%25–42). Metrobüste koridor ortak, hat etiketi çıkmıyor.

### 4.2 Durak geçiş zamanları
- Görev arşivi (geçmiş) ya da etiket (canlı) + GPS izi → güzergaha izdüşüm → durağın ölçüsünü aşan iki konum arasında doğrusal ara değer. Durakta bekleyen araçta ayrılış anı.
- Doğrulama (gerçek durak kaydı yok): konumların yarısı atılınca hata medyan 4 sn, p90 17 sn. İlk/son durak, arşivdeki görev başlangıç/bitişiyle medyan 1 dk içinde.

### 4.3 ETA Seviye 1 — segment tablosu
- Segment = ardışık iki **fiziksel durak**; aynı iki duraktan geçen bütün hatlar birleşir.
- Medyan süre: segment × gün tipi (hafta içi/Cmt/Paz) × 15 dk dilim. Az veride saat → gün → hattın hızı → şehir hızı. Gün tipinde veri yoksa hafta içi.
- Tek başına zayıf. Günden güne şehir geneli ~%10 hız farkı var (15 Ekim, 13–14 Ekim'den %10 hızlıydı).

### 4.4 ETA Seviye 2 — canlı düzeltme
- **Şehir oranı:** son 30 dk'da biten bütün segmentlerin gerçek süre toplamı / tablo süre toplamı.
- **Segment gözlemi:** önümüzdeki segmentten son 20 dk'da geçen otobüslerin medyan süresi. Ağırlığı exp(−ufuk/20 dk).
- Bir gözlem ancak bilinebildiği andan sonra kullanılıyor (sonraki konum + 45 sn).
- Aracın kendi son 15 dk'lık hızı denendi, katkı yok.

- Yönlü bölge düzeltmesi (2 km kare × 8 yön, farklı araç sayısına göre karışım) eklendi; gün tablodan saptığında uzun ufuk hatası ~%17 azalıyor. Henüz bitmemiş segmentlerden alt sınır denendi, katkı yok (§5d-11).

### 4.5 Sefer eşleştirme ve yayın
- Araç, tahmini kalkışına en yakın planlı sefere atanır (bir sefere bir araç).
- Planlı–tahmini kalkış farkı ≤3 dk ise yayınlanır; yanlış sefere tahmin yazmak MOTIS'te başka seferi kaydırdığı için yazmamaktan kötü.
- Doğru sefer: fark <1 dk %87, 1–3 dk %65, 3+ dk %36.

## 5. Ölçülen sonuçlar

**ETA, geçmiş veri üzerinde (13–14 Ekim tablo, 15 Ekim test, arşiv etiketleriyle, ~9,3 milyon tahmin):**

| Ufuk | Hat hızıyla (statik tarife muadili): ort. hata / p90 | Seviye 2: ort. hata / p90 |
|---|---|---|
| 0–5 dk | 1,1 / 2,4 dk | 0,6 / 1,0 dk |
| 5–10 dk | 2,4 / 5,2 dk | 1,2 / 2,1 dk |
| 10–20 dk | 4,1 / 8,9 dk | 1,9 / 3,8 dk |
| 20–40 dk | 7,1 / 15,6 dk | 3,7 / 7,7 dk |
| 40–60 dk | 11,3 / 25,4 dk | 6,6 / 14,2 dk |

Hatanın medyanı her ufukta ~0; ortalamadaki küçük geç sapma birkaç çok geç tahminden.

**Canlı tekrar oynatma (motor arşivi görmez; 15 Ekim 08–09, bütün araçlar):** 0–5 dk 0,6; 5–10 dk 1,4; 10–20 dk 2,8; 20–40 dk 6,0; 40–60 dk 10,4 dk. Aynı saatlerde arşiv etiketiyle 0,6 / 1,4 / 2,6 / 5,6 / 9,1. O sabah tablodan %28 hızlıydı, şehir oranı geride kaldı → uzun ufukta geç sapma.

**Öğrenilmiş tarife (1 yıllık arşiv, sefer sonuna varış):** tipik sefer ±%7–9; ama seferlerin %10'unda hata 15–20 dk'yı aşıyor, yoğun saatte kalkış p90 6–12 dk kayıyor. Kalkış gecikmesi medyan 0,4–0,7 dk.

**Dış etkenler (1 yıl, hafta içi zirve):** okul dönemi +%4,3 / yaz −%4,7; resmî tatil −%16, bayram −%21; trafik indeksi sapması ile süre sapması korelasyonu **0,70** (+10 puan → +%4); yağmur zayıf (yalnız çok yoğun yağışta +%4–5); kar ölçülemedi.

**Canlı (sunucu, 17 Ekim):** ~1.200 araç tahminli, ~1.060 sefere eşleşiyor, ~620 yayınlanıyor; MOTIS %98,6'sını tanıyor. Rota sonuçlarında otobüs bacaklarının ~%15'i canlı (ısınma, henüz kalkmamış seferler ve minibüsler hariç).

**Seviye 3 (22 Ekim; canlı öz-ölçüm kaydı 17–21 Ekim, ~3,5 milyon tahmin; her test günü öbür 4 günle eğitildi):**

| Gerçek ufuk | Seviye 2 (canlı) | Basit düzeltme (canlıda, 22 Ekim'den) | LightGBM (ölçüm) |
|---|---|---|---|
| 0–5 dk | 0,77 / 0,73 / 0,81 | 0,77 / 0,73 / 0,81 | 0,72 / 0,69 / 0,77 |
| 5–10 dk | 1,40 / 1,34 / 1,40 | 1,38 / 1,32 / 1,39 | 1,29 / 1,26 / 1,48 |
| 10–20 dk | 2,25 / 2,18 / 2,22 | 2,13 / 2,09 / 2,13 | 1,96 / 1,92 / 2,18 |
| 20–40 dk | 3,88 / 3,78 / 3,73 | 3,54 / 3,51 / 3,49 | 3,18 / 3,19 / 3,33 |
| 40–60 dk | 6,03 / 5,97 / 5,86 | 5,36 / 5,42 / 5,43 | 4,83 / 4,89 / 4,98 |

(19 / 20 / 21 Ekim test.) Basit düzeltme: ufuk × saat × gün tipi oranı (`eta/correction.py`). LightGBM: Seviye 2 hatasına
l1, girdiler o günün durak geçişlerinden sızıntısız kurulur (`eta/gbm_features.py`: kalan durak/metre, aracın bilinen son
geçişi 60 sn gecikmeli, kendi hızı, kalan yolun son 30 dk'daki diğer araç süreleri 45 sn gecikmeli, saat, gün tipi). En
önemli girdiler saat (%33) ve kalan yolun son 30 dk'lık hızı (%22). Gecikme konmadan ölçülen ilk sürüm biraz daha iyiydi
(40–60 dk 4,71/4,75/4,92), fark sızıntıdandı. 21 Ekim 5–10 dk'da LightGBM Seviye 2'den kötü: daha çok günle yeniden
bakılacak. Eğitim sunucuda ML ortamında (`~/ml-venv`, `eta gbm-train`); girdi tablosunu gece işi her gün kurar.

İBB trafik indeksi girdi olarak (23 Ekim): 5 dk erişimle (değer, 30 dk değişim, olağandan sapma) ya da bugünkü
saatlik çekimle, üç test gününde de kazanç yok (40–60 dk 4,83/4,89/4,98 → 4,84/4,92/5,02 ve 4,83/4,88/5,00). Kalan
yolun son 30 dk'lık hızı anlık trafiği zaten taşıyor; günler arası "olağandan yoğun" bilgisi 4 eğitim günüyle
öğrenilemiyor. Girdiler tabloda kalıyor, 2–3 haftalık veriyle yeniden bakılacak; toplama sıklığı değişmedi.

**LightGBM canlıda (24 Ekim, gölge):** diğer araç süreleri sadece canlıda etiketli araçlardan alınınca (gece
girdileri, `gbm-features --live-only`) kazanç neredeyse aynı (40–60 dk 4,90/5,01/5,10; bütün araçlarla 4,87/4,98/5,08).
Ama girdiler motorun kendi durumundan hesaplanınca (`eta/gbm_live.py`; 20 Ekim 13–14 tekrar oynatması, model 20 Ekim'i
görmeden) kazancın yarısı gidiyor: 40–60 dk Seviye 2 4,80 → gece girdileriyle 4,43, canlı girdilerle 4,63; 20–40 dk
2,87 → 2,77 / 2,86. Kaybın neredeyse tamamı "kalan yolun son hızla süresi / gösterilen" girdisinden; canlı ve gece
değerleri arasında sistematik fark yok (oran medyanı 1,00, %80'i ±%10), küçük farklar bile kaybettiriyor — gece
girdilerinde kalan bir zaman sızıntısı (başka aracın geçişinin canlıda daha geç öğrenilmesi) olası. Bu yüzden model
gölgede: öz-ölçüm örneğindeki araçlar için LightGBM tahmini ve canlı girdileri `live_log/<gün>_gbm.csv.gz`'e yazılıyor,
sabah raporu Seviye 2 / yayındaki / LightGBM / karma (10+ dk) olarak ölçüyor, gece işi `eta gbm-label` ile canlı
girdili eğitim verisi üretiyor (`gbm_live_features/`). Birkaç gün birikince model bu verilerle eğitilip yayın kararı
verilecek. Ağaçlar Python fonksiyonuna derleniyor (`eta.trees.Model.compile`, tahmin başına ~0,05 ms).

**Canlı gözlemlerde bayatlık hatası (24 Ekim, düzeltildi):** canlı motor geç etiketlenen aracın izini geriye
işleyince eski geçişlerini "şimdi" kaydediyordu (20 Ekim 13–14: gözlemlerin %30'u geçişten 7+ dk, %10'u 30+ dk sonra).
Pencereler kayıt anına göre olduğu için bunlar taze sayılıyor, segmentin son gözlemi daha yeni geçişin üzerine
yazılıyordu; gece ölçümünde (`eta/live.py`) ise her gözlem geçişten ~1–2 dk sonra bilinir. Gözlemler artık geçiş
anına göre. 20 Ekim 07–10 tekrar oynatması: Seviye 2 10–20 / 20–40 / 40–60 dk 2,51 / 4,67 / 7,68 → 2,32 / 4,29 /
6,78; basit düzeltme eklenince (yayındaki) 2,39 / 4,16 / 6,55 → 2,39 / 4,14 / 6,14. Gölge LightGBM'de canlı–gece girdi
farkı 40–60 dk'da 0,64 → 0,16 dk; aynı tekrar oynatmada LightGBM (20 Ekim'i görmeden) 40–60 dk 5,39, 20–40 dk 3,64.
Gecikme hipotezi (`gbm-features --known-lag` 120/240 sn) farkı açıklamamıştı. Canlıda 24 Ekim 13:30'dan beri.

**Kararlılık ve gecikmeli kalkış (3 Kasım):** kaçırtma düzeltmesi uzak tahminleri yakınlardan çok kısalttığı için
gösterilen saat otobüs yaklaştıkça sistematik ileri kayıyor (2 Kasım, 10 dk arayla iki tahmin: 40–60 dk'da medyan
+1,3 dk, %37'sinde 2 dk'dan fazla geç; düzeltmeden önce medyan 0, iki yöne ~%20). Kaçırtma açısından güvenli yön ama
güven sarsar; öneri uygulamada: 15 dk üstünde yaklaşık süre ("≈45 dk"), altında saat, 1 dk altı değişimi bastırmak.
Öz-ölçümde "Kararlılık" satırı. Gecikmeli kalkış yayınlarında kaçırtan %18 / %30 (1 / 2 Kasım): araç değişimi değil;
(1) terminalde bekleyen otobüsü motor "varmadı" sayıp varışı ileri itiyordu (sefer güzergah sonuna çok yaklaşınca
biter) — düzeltildi, beklenen varış geçince ileri itilmiyor; (2) izlenen otobüs önceki seferi gerçekte yapan değil
(sefer eşleştirmenin kalan %7 hatası; kaynak kapısı ayıklamıyor, güvenlik payı da yardım etmiyor: 3 → 9 dk %24 → %28).

**Kapsam (2 Kasım):** öz-ölçüm artık arşive göre seferdeki otobüslerin kaçına durak ekranında tahmin ürettiğimizi
(arrivals.json; yayın kuralına takılmaz) ve kaçını rota motoruna yayınladığımızı saat saat ölçüyor. 30 Ekim / 1 Kasım,
veri olan saatlerde: durak ekranı %57 / %57, rota motoru %32 / %33; 01–08 ve 18–19 kaynağa erişilemediği için veri yok;
erişimin döndüğü 09 ve 20'de kapsam düşük (%44–52 / %12–16: otobüsler yolun ortasında yakalanıyor, kalkış geriye
hesaplanıyor). Yayın kurallarını gevşetmek ölçüldü ve yapılmadı: 30 Ekim–1 Kasım'da yayınlanmayan eşleşme
gruplarının hiçbiri güvenilir değil ("fark > 3 dk" %7–71, geriye hesap %31–68, varyant değişti %41–74 doğru sefer;
yayınlananlar %89–94). Bloktaki önceki seferin aracı izlenen ve geç kalkması beklenmeyen seferler artık "zamanında"
yayınlanıyor (rota motorunda canlı; her an ~75 sefer, önceden 0–2).

**Kaçırtma düzeltmesi (1 Kasım):** ölçüt −1/+3 dk (otobüs söylenenden en fazla 1 dk erken, 3 dk geç gelirse doğru;
1 dk'dan fazla erken = kaçırttı). Seviye 2 yayınlanan tahminlerde kaçırttı %28. `eta.asym`: gösterilen süre, kova
başına kaçırttı en fazla %10 olacak kadar kısaltılıyor (bunu sağlayanlar içinde −1/+3 isabeti en yüksek olan);
30–31 Ekim çapraz test: kaçırttı %28 → %7, −1/+3 içinde %59 → %61, 3 dk'dan geç %13 → %31, ort. mutlak 2,4 → 3,2 dk.
Kısaltma ~1 dk'da 18 sn, 12 dk'da 90 sn, 25 dk'da 3 dk, 52 dk'da ~7 dk. Gece işi tabloyu son 14 günden yeniden kuruyor
(`eta build-asym`, Seviye 2 tahmininden); MOTIS de kısaltılmış süreyi alıyor. 1 Kasım 12:11'den beri canlıda.

**Ara tatilde kaçırtma artışı (16–17 Kasım 2026; A1 analizi):** yayınlanan tahminlerde kaçırttı 11–12 Kasım %5,4 /
%6,3 iken 16 / 17 Kasım %13,9 / %9,8 (düzeltmesiz LightGBM çıktısı %19,9 / %15,7). Neden büyük olasılıkla okulların
1. dönem ara tatili (16–20 Kasım, MEB 2026-27 takvimi): okul saatlerinde başlayan seferler hafta içi tabanından %5–10
kısa sürdü (görev arşivi; 15–16'da başlayanlar oran 0,915–0,947, 9–12 Kasım ~1,00). 17 Kasım fazlasının %84'ü
15:00–17:00'de (o saatlerde kaçırtma %24–26, normal günde %9–11). Seviye 1'de, LightGBM'de ve kaçırtma tablosunda
okul/tatil girdisi yok; Seviye 2'nin şehir oranı kısa ufukta rampa yüzünden hızlanmayı az düzeltiyor. Yayın
(`66392b8`), EB küçültmesi ve kaçırtma tablosunun bozulması çürütüldü (düzeltmenin etkisi hafta içi −4,5 / −6 puan,
değişmedi). Önlem (E1, kod 18 Kasım; yayınlanmadı): kaçırtma tablosu okul günü / okul tatili günlerini karıştırmadan
kurulur, öz-ölçüm günlük %8 / saatlik %15 kaçırtmada uyarır. Gün tipine tam ayrım
ve Seviye 2 rampası ayrı iş (E2).

**Sektör ölçütü ve kalkışta araç değişimi (31 Ekim):** öz-ölçüme Transit + Swiftly "ETA Accuracy Benchmark" eklendi
(gerçek kalan süreye göre kovalar 0–3 / 3–6 / 6–10 / 10–15 dk; doğru = otobüs 30/60/60/90 sn erken ile 90/150/210/270
sn geç arasında; puan kovaların ortalaması; 15–30 dk −4/+6 bizim uzantımız). 26–27 Ekim yayınlanan: puan %75 / %74;
yanlışların neredeyse hepsi otobüsün söylenenden erken gelmesi (kovalarda %20–29). Tahmini 30 sn öne çekmek puanı
%83 / %82'ye çıkarıyor (ort. mutlak 2,50 → 2,54); ×0,93 − 20 sn %87 / %86 (2,89 / 2,75) — kullanıcıya gösterilen
sayının seçimi ayrı karar. Kalkış: 6–27 Ekim arşivinde geç biten A'dan sonra B'yi aynı araç %74–87 yapıyor; aynı araç
yapınca gecikme tamamen taşınıyor (kısmi emilim kötü), kaçırtmanın kaynağı araç değişimi ve bu hatta bağlı (Metrobüs
%3–4, hatların yarısı %99+). Blok kuralı artık kaydırmayı geçmiş 14 günde geç çiftlerde aynı araç oranı ≥%90 olan
hatlarda yapıyor (`live hold-rates`, gece işi): 21–27 Ekim testinde kaçırtan %17 → %4, hata 16,4 → 7,7 dk (A'nın
bitişi bilinirken). Kaynaklar: `reports/Otobüs ETA ve kalkış tahmini literatürü.md`.

**Tatil tarifeleri (30 Ekim):** İETT hafta içine denk gelen resmî tatil ve bayramların çoğunda cumartesi tarifesi
çalıştırıyor (1 yıllık arşivde %87–93 eşleşme); Yılbaşı ve Kurban 1. günü pazar, arifeler hafta içi
(`ref/tarife_gunleri.csv`). Önceden bütün tatiller pazar sayılıyordu: 29 Ekim'de yayındaki tarife gerçek görevlerin
%38'ini içeriyordu (cumartesi tarifesi %90), yayınlanan seferlerin doğru sefer oranı %79, yayın oranı %34'e düştü.
Tarife takvimi, etiketleyicinin kalkış ipucu, kalkış bloğu referans günü ve tarife ölçümü artık
`gtfsprep.service_day`'den okuyor. ETA'nın trafik gün tipi (tatil = pazar trafiği) değişmedi.

**Basit düzeltme kapatıldı (29 Ekim):** bayatlık düzeltmesinden sonra Seviye 2 erken söyleme eğilimini bıraktı;
basit düzeltme (canlıdaki tablo da, sadece düzeltme sonrası günlerle öğrenilen de) 20 dk üstünde zarar veriyordu:
26 / 27 / 28 Ekim 40–60 dk Seviye 2 4,98 / 4,69 / 6,12, düzeltmeyle 5,37 / 4,79 / 6,16; 20 dk altında katkısı
≤0,03 dk. Yayıncı `--correction=` ile çalışıyor, tablo gece işinde kurulmaya devam ediyor. Aynı gün canlı girdilerle
eğitilen LightGBM (25–28 Ekim, her gün öbür 3 günle): 5–20 dk'da üç günde de %3–5 iyi, 20 dk üstünde kararsız (27 Ekim
40–60 dk 4,69 → 5,47). Kalkış modeli canlı girdilerle %20 dilim: yayınlayacaklarında kaçırtan 26 Ekim %2, 27 Ekim %9,
28 Ekim (bayram arifesi) %53. İkisi için ~5 Kasım'da olağan hafta içi günlerle yeniden bakılacak.

**Kalkış gecikmesi modeli (eta.depgbm, 23 Ekim):** görev arşivinden kurulan girdilerle (geçmiş gecikme dağılımı,
güzergahın son kalkışları, blokta önceki seferin durumu) %30 dilim LightGBM. Arşiv girdileriyle 20 Ekim, kalkışa 5 dk
kala planlı 2,87/1,73/5,99 → 2,14/1,50/4,27 dk (07–10 / 13–15 / 17–20). Ama canlıda (13–15 tekrar oynatması) kazanç
2,58 → 2,49: önceki seferin aracı çoğunlukla izlenemediği için "bitti mi, ne zaman bitti" bilgisi canlıda tahmini;
model gerçek bilgiyle eğitildiği için canlıda "geç kalkacak" dediklerinin %30'unda otobüs 3+ dk erken kalktı.
Bu yüzden **gölge modunda**: blok kuralı yayınlamaya devam ediyor, model 5 dk'da bir planlı kalkışı 20 dk içindeki
her sefer için tahmin edip girdileriyle kaydediyor (`live_log/<gün>_depshadow.csv.gz`). Gece işi bunu sabah
raporunda planlı / blok kuralı / model olarak ölçüyor ve gerçek kalkışlarla eğitim verisine çeviriyor
(`eta dep-label` → `dep_live_features/`). 1–2 hafta sonra model canlı girdilerle yeniden eğitilecek
(`eta dep-train --features data/derived/dep_live_features`); gölge ölçümünde planlıdan ve blok kuralından iyiyse
`--dep-model-mode publish` ile yayına geçer.

**LightGBM iki haftalık sınav ve daha uzun eğitim (25 Aralık 2026):** canlı girdili kayıt (`gbm_live_features`, 25 Ekim –
21 Aralık, ~25 milyon satır). Seçim 24 Kasım – 7 Aralık'ta yapıldı; sınav 8–14 ve 15–21 Aralık, her hafta yalnız ondan
önceki günlerle eğitilen modelle (haftalık yeniden eğitim gibi). ~4,0 milyon satırlık örnek (satırların yarısı), dk:

| Gerçek ufuk | Seviye 2 | Eski eğitim (10 gün, temel girdiler) | Yeni eğitim (28 gün + aracın kendi temposu) |
|---|---|---|---|
| 0–5 dk | 0,534 | 0,546 | 0,544 |
| 5–10 dk | 1,003 | 1,038 | 1,027 |
| 10–20 dk | 1,644 | 1,621 | 1,592 |
| 20–40 dk | 2,996 | 2,824 | 2,770 |
| 40–60 dk | 5,407 | 4,785 | 4,698 |
| 0–60 dk | 2,241 | 2,112 | 2,076 |

- Yeni eğitim eskisinden %1,7, Seviye 2'den %7,4 iyi (ikisi de 14 günün 14'ünde); 0–10 dk'da Seviye 2'den biraz kötü.
- Gösterilenden 1 dk'dan fazla erken gelen otobüs payı artıyor (5–60 dk: %19,8 → %29,2); yayında bunu `eta.asym` karşılıyor,
  tabloda o adım yok.
- Alınmayanlar: okul tatili bayrağı, 255 yaprak, 1000 tur, hattın geçmiş sapması, oran hedefi, son bir saatin tahmin hatası.
- 01–09 ve 18–20 arasında veri yok; sabah zirvesi ne eğitimde ne sınavda.
- Gece işi: `gbm-train --days 28 --sample 0.36` (bellek 10 günlük eğitimle aynı kalsın diye).

## 6. Bilinen zayıflıklar

1. **Veri kısa:** segment tablosu 4–5 günlük; hafta sonu ve tatil hiç yok. Bütün ETA ölçümleri tek test gününe (15 Ekim) dayanıyor.
2. **Uzun ufuk:** 40–60 dk'da p90 14 dk. Şehir oranı geçmiş 30 dk'ya bakıyor, gün içindeki eğilimi (zirvenin dağılması/başlaması) öngörmüyor.
3. **Henüz kalkmamış seferler:** canlı tahmin yok, MOTIS planlı saati gösteriyor. 17 Ekim'den beri planlı ara durak saatleri segment tablosundan dolduruluyor; 16 Ekim testinde 30–60 dk'da ort. hata 12,9 → 5,9 dk. Ama 15 Ekim testinde daha kötüydü, tablo çok kısaydı.
4. **Kalkış belirsizliği:** terminalde bekleyen aracın ne zaman çıkacağı bilinmiyor; yoğun saatte kalkış kayması p90 6–12 dk.
5. **Yayın oranı:** eşleşen seferlerin ~%40'ı güvensiz sayılıp yayınlanmıyor.
6. **Durakta bekleme ayrı modellenmiyor:** segment süresi = sürüş + bekleme (ayrılıştan ayrılışa).
7. ~~**Belirsizlik gösterilmiyor**~~: 18 Ekim'den beri p10–p90 aralığı var (`/arrivals.json`); 17 Ekim canlıda %80–82 kapsama.
8. **Metrobüs, minibüs, raylı sistem, vapur:** canlı ETA yok (metrobüste hat etiketi çıkmıyor; diğerlerinde veri yok).
9. **Gerçek doğrulama yok:** durak geçişleri GPS ara değerinden; yolcunun gördüğü "otobüs geldi" anıyla karşılaştırılmadı.

## 7. Yol haritasındaki sonraki adımlar (planlı)

- Günlük öz-ölçüm (kuruluyor): her gün canlı tahminleri ertesi sabah gerçek geçişlerle karşılaştır, `reports/daily.csv`.
- Segment tablosu biriktikçe haftalık yeniden ölçüm.
- ~~Planlı tarifenin ara durak saatlerini Seviye 1 sürelerle doldurmak~~ (17 Ekim, §5d-9). 1 yıllık arşivden gün tipi oranları ve kalkış gecikmesi dağılımı da eklendi.
- ETA Seviye 3: ilk sürüm (basit düzeltme) 22 Ekim'de canlıda; LightGBM eğitim hattı kurulu (§5). Canlıya almak için
  motorun aynı girdileri çalışırken üretmesi ve modelin standart kütüphaneyle değerlendirilmesi (ağaç dökümü) gerekiyor.
- Etiketleme: modeli haftalarca veriyle yeniden eğitmek, geometrisi olmayan hatların güzergahını GPS'ten öğrenmek, sefer başı/sabah.

## 8. Beyin fırtınası — açık sorular ve fikirler

### 8.1 Hedef ve ölçüm
- Asıl metrik ne olmalı? Ufuk kovalarında ortalama mutlak hata mı, p90 mı, "±2 dk içinde doğru" oranı mı? Kullanıcı için **geç kalmak** (otobüsü kaçırmak) **erken söylemekten** daha kötü: asimetrik kayıp (ör. erken tarafa hafif kaydırma) kullanılmalı mı?
- "Otobüs 3 dk sonra" deyip 1 dk sonra gelmesi ile 5 dk sonra gelmesi aynı kötülükte değil. Durakta bekleyen yolcu için doğru metrik "kaçırma olasılığı" olabilir.
- Moovit/İETT'nin kendi tahminiyle karşılaştırma nasıl yapılır (dürüst ve kurallara uygun)?

### 8.2 Kısa ufuk (0–20 dk)
- Seviye 2 burada zaten iyi (10–20 dk ort. 1,9 dk). Kalan hata nerede: trafik ışıkları, durakta bekleme, yolcu yoğunluğu, sürücü?
- Önündeki otobüs (aynı segmentte birkaç dk önce geçen) en güçlü sinyal. Bunu "otobüs kümelenmesi" (bunching) ile birlikte modellemek: önündeki otobüse çok yakın gelen otobüs daha az yolcu alır, daha hızlı gider.
- Durakta bekleme ayrı modellenirse (sürüş süresi + bekleme), bekleme hattın sıklığına ve saate bağlanabilir.

### 8.3 Uzun ufuk (20–60 dk) ve "kaçta çıkmalıyım"
- Şehir oranı geçmişe bakıyor; gün içi eğilimi öngörmek için: aynı haftagünü geçmişinde 30 dk sonraki oranın şimdiki orana göre nasıl değiştiği ("oran trendi"). Trafik indeksinin son 30–60 dk'daki eğimi.
- Uzak segmentlerde canlı gözlemin ağırlığı ufukla azalıyor (exp, τ=20 dk). τ segment ve saate göre öğrenilmeli mi?
- Yolculuk başlamadan önceki tahminde takvim (okul, tatil, Ramazan), trafik indeksi tahmini ve hava daha önemli.

### 8.4 Henüz kalkmamış seferler (en büyük boşluk)
- Kalkış zamanını tahmin etmek: terminaldeki araç sayısı, önceki seferin varış zamanı (araç dönüşü), sürücü molası, planlı kalkış ve geçmişteki kalkış sapması.
- Bir aracın bir sonraki seferi genelde dönüş yönü: geldiği seferin varışı + terminal bekleme ≈ sonraki kalkış. Görev arşivinden araç bloklarını öğrenmek.
- Planlı ara durak saatlerini segment tablosuyla doldurmak (statik ama gerçekçi tarife).

### 8.5 Model (Seviye 3)
- Girdiler: segment, saat, gün tipi, takvim bayrakları, şehir oranı, segmentin son gözlemleri ve yaşları, önceki segmentlerdeki gecikme, trafik indeksi ve eğimi, hava, hat sıklığı, araçlar arası mesafe.
- Hedef: segment süresi mi, varış süresi mi, yoksa tablo süresine **oran** mı? Oran tahmini segmentler arası genelleşmeyi kolaylaştırabilir.
- Kuantil tahmin (p10/p50/p90) ile güven aralığı göstermek.
- Sunucu kısıtı: canlı tarafta numpy yok. Seçenekler: modeli önceden tablo/ağaç kurallarına dökmek, ya da canlı süreç için hafif bir bağımlılık kabul etmek.
- Ne kadar veri gerekir? Haftalık ve okul/tatil etkisi için en az birkaç hafta; mevsim için bir yıl (görev arşivinden sefer düzeyinde var, durak düzeyinde yok).

### 8.6 Veri kalitesi ve kapsama
- Geometrisi olmayan hatlar (~%5): arşivle etiketlenmiş GPS izlerinden güzergah ve durak sırası öğrenmek.
- Metrobüs: hat etiketi yerine koridor ETA'sı (durak→durak süre, hattan bağımsız).
- Yayın oranını artırmak: kalkış belirsiz araçlar için sefer yerine "o güzergahta X durağına Y dk sonra bir otobüs" demek (GTFS-RT'de karşılığı zayıf; MOTIS ne kabul eder?).
- Pilot hat çağrıları (saatte ~30): etiketi belirsiz araçlara hedefli kullanmak.

### 8.7 Kullanıcıya gösterim
- "Canlı GPS" / "tarife" etiketi ve güven göstergesi.
- Aralık göstermek ("7–10 dk") mı, tek sayı mı?
- Riskli aktarma uyarısı: iki bacağın varış dağılımlarından kaçırma olasılığı.
- Hayalet otobüs: etiketli ama ilerlemeyen araç; kesinti modu.
