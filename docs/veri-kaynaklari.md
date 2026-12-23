# Veri kaynakları taraması (2026-10-13)

İBB Açık Veri Portalı'ndaki 558 veri setinin hepsi tarandı (CKAN `package_search`). Tarihler kaynak dosyalarının `last_modified` değeri. Bu taramada canlı API'lere istek atılmadı; yalnızca katalog okundu ve iki dosyanın ilk/son birkaç KB'ına bakıldı.

## Hemen işe yarayanlar

| Veri | Biçim / tarih | Ne işe yarar |
|---|---|---|
| **İETT Hat Güzergahları** (`iett-hat-guzergahlari`) | GeoJSON, 257 MB, 2026-03-18 | **Güzergah geometrisi.** Her güzergah için LineString + `GUZERGAH_KODU` (arşivdeki `SGUZERGAHKODU` ile aynı biçim, ör. `133P_D_D1854`), `HAT_KODU`, `YON`, `UZUNLUK` (m), `SURE`, `RING_MI`, `DURUM`. GTFS'teki `shapes.txt` eksikliğini kapatır; iz eşleştirme ve güzergaha izdüşüm bununla yapılır. |
| **İETT Otobüs Durakları** (`iett-otobus-duraklari-verisi`) | GeoJSON, 7 MB, 2026-03-18 | Durak konumları (GTFS `stops` ile çapraz kontrol). |
| **UYM Trafik Duyuruları** (`ulasim-yonetim-merkezi-trafik-duyurulari-verisi`) | CSV, 64 MB, **her gün güncelleniyor** (son satır 2026-10-12), 2013'ten beri | Kaza, arıza, yol çalışması: başlangıç/bitiş zamanı, tür, kapanan şerit sayısı, koordinat. ETA modeli için olay özelliği; kesinti modu için kaynak. Günlük toplanmalı. |
| **Trafik İndeksi Web Servisi** (`trafik-indeks-degeri-web-servisi`) | REST, `api.ibb.gov.tr/tkmservices/...TrafficIndexHistory/{gün}/{5M\|H\|D}` | Şehir geneli trafik indeksi, 5 dk çözünürlük. Canlı ETA düzeltmesi için ucuz bir genel sinyal. **Denendi (2026-10-13): çalışıyor**, JSON dönüyor (`Content-Type` yanlışlıkla xml), `{TrafficIndex, TrafficIndexDate}` listesi, 5 dk adımlı, en yeni kayıt ~5 dk gecikmeli. `/1/5M` tek istekte son günü veriyor → saatte bir çekmek yeterli. |
| **Metro İstanbul API** (`api.ibb.gov.tr/MetroIstanbul/...`) | REST | `GetServiceStatuses` (hat hizmet durumu), `GetTimeTable` (tarife), `GetStationBetweenTime` (istasyonlar arası süre), duyurular, arızalı ekipman (asansör/yürüyen merdiven). Raylı sistemde kesinti modu ve erişilebilirlik için. **`GetServiceStatuses` denendi (2026-10-13): çalışıyor**, `{Success, Data:[{LineId, LineName, Description, IsActive, UpdateDate, ...}]}`; örn. M7'de Temmuz'dan beri süren onarım kesintisi metni var. 10 dk'da bir çekilebilir. |
| **İETT Planlanan Sefer Saati** | SOAP, `PlanlananSeferSaati.asmx` | Ana duraktan planlı kalkışlar. |

## Arka plan / eğitim verisi (canlı değil)

| Veri | Kapsam | Not |
|---|---|---|
| Saatlik Trafik Yoğunluğu (`hourly-traffic-density-data-set`) | 2020-01 → 2024-06, aylık ~120 MB CSV | Geohash bazlı hız. Eski; yol segmenti için ön bilgi (prior) olabilir. |
| Saatlik Toplu Ulaşım (`hourly-public-transport-data-set`) | 2020-01 → 2024-10, aylık ~1–1,7 GB CSV | Hat/saat bazlı yolcu sayısı → **doluluk tahmini**. Kasım 2024 sonrası dosyalar boş (187 bayt). |
| Raylı Sistemler İstasyon Bazlı Yolcu Sayıları | 2021–2023+ | Raylı sistem doluluğu. |
| İstanbul Trafik İndeksi (CSV) | 2015 → 2025-09, günlük min/max/ort | Gün tipi / tatil etkisi analizi. |
| Günlük Araç Sayımı | 2016 → | Sensör bazlı. |
| Sinyalize Kavşak Web Servisi | REST | Kavşak konumları; segment süresi modeli için özellik. |

## Diğer modlar

| Veri | Tarih | Not |
|---|---|---|
| Public Transport GTFS (`public-transport-gtfs-data`): minibüs, taksi-dolmuş, Şehir Hatları, İDO, Turyol, Dentur, Marmaray, metro | `stop_times`/`trips` 2024-03-13, `routes`/`stops`/**`shapes`** 2023-03-01 | `shapes.txt` ve `frequencies.txt` var. Güncelliği hat hat kontrol edilmeli (yeni metro hatları eksik olabilir). |
| Raylı Sistem Hatları / İstasyonları | GeoJSON, 2025-06 | Geometri. Yeni hatlar için ayrıca hat bazlı KML'ler (2026-04) var. |
| Minibüs Hatları/Durakları, Taksi-Dolmuş Hatları/Durakları | GeoJSON, 2025-06 | Dolmuş geometrisi. |
| Deniz Ulaşım İstasyonları, Şehir Hatları İskeleleri | GeoJSON / KML, 2025 | İskele konumları. |
| İETT GTFS (`iett-gtfs-verisi`) | Kaynak dosyaları 2026-03-17 | ~7 aylık; GeoJSON güzergahlarla aynı dönem. |

## İşe yaramayanlar / kapalı
- İsbike istasyon durumu servisi: **geçici olarak kapalı**.
- İETT Araç Özellikleri servisi: yakıt tüketimi; kapasite bilgisi içermiyor gibi (doğrulanmadı).
