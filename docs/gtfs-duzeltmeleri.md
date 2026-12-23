# GTFS düzeltme katmanı (`gtfsprep`)

İBB'nin yayımladığı GTFS dosyaları rota motorlarına doğrudan verilemiyor. `python3 -m gtfsprep --extend-expired-until 20271231` ham dosyaları (`data/gtfs_src/`) okuyup `data/gtfs/iett.gtfs.zip`, `data/gtfs/other.gtfs.zip` ve `report.json` üretir. Ham dosyalar toplayıcının `ckan_files` akışından gelir (`data/raw/ckan/<paket>/<tarih>/`).

## İETT GTFS (`iett-gtfs-verisi`, kaynak dosyalar 2026-03-16/17)

| Sorun | Düzeltme |
|---|---|
| CSV'ler noktalı virgüllü, BOM'lu, adsız boş sütun var | Virgüllü, BOM'suz `.txt`; boş sütun atılır |
| `stop_times.csv` **1 048 576 satırda kesik** (Excel sınırı) | Aynı paketteki `stop_times.zip` (6 155 691 satır) kullanılır |
| Hat adları ve `route_code` çift kodlanmış (`KADIKÃ–Y`, `11Ã‡B`) | Karakter karakter cp1252/latin-1 → UTF-8 geri çevirme; 11 867 alan onarıldı, kalan 0 |
| Durak koordinatları binlik ayırıcıyla bozulmuş (`410.191.700.005.564`) | Noktalar silinip 2 basamaktan sonra ondalık; durak GeoJSON'uyla karşılaştırma: 15 108 eşleşmede en büyük fark 5 m |
| 4 durakta sütunlar kaymış (`direction: GİDİŞ`, `4,12E+14`) | Koordinat `DURAK_KODU` ile durak GeoJSON'undan |
| 18 hatta `route_type` boş | 3 (otobüs) |
| 9 279 route'un sadece 2 880'inde sefer var | Sefersiz route'lar atılır |
| Takvim 2026-12-31'de bitiyor | Uyarı; yeni yayımı toplayıcı haftalık kontrol ediyor |

`route_code` arşivdeki `SGUZERGAHKODU` ile aynı biçimde: 12 Ekim arşivindeki 3 167 güzergah kodunun %79'u birebir var. Eşleşmeyenlerin çoğu `10F_D_D0( 1 - 23 )` gibi kısa seferler (ana kod + durak aralığı).

## Diğer modlar (`public-transport-gtfs-data`: metro, Marmaray, tramvay, füniküler, teleferik, vapur, minibüs, taksi-dolmuş)

| Sorun | Düzeltme |
|---|---|
| Dosyaların çoğu cp1254 kodlu | UTF-8'e çevrilir |
| **49 servisin hepsinin takvimi bitmiş** (çoğu 2024-12-31, bazıları 2019) | En son biten 38 servis `--extend-expired-until` tarihine uzatılır; eskiler (2019 özel dönemleri vb.) atılır. **Tarifeler doğrulanmadı — varsayım.** |
| `route_type` 9 (Minibüs, 317 hat), 10 (Taksi Dolmuş, 58 hat), 1 boş | 3 (otobüs) |
| **Eksik hatlar:** M11 (Gayrettepe–İstanbul Havalimanı), T5 (Eminönü–Alibeyköy) yok; 2024 sonrası değişiklikler yok | Henüz düzeltilmedi. Plan: raylı sistem tarifesini Metro İstanbul API'sinden (`GetTimeTable`, `GetStationBetweenTime`) üretmek; vapur ve Marmaray için ayrı kaynak |

Hatlar (raylı/füniküler/teleferik): F1, F2, F3, M1A, M1B, M2, M2A, M3, M3A, M4, M5, M6, M7, M8, M9, Marmaray (3 servis), T1, T3, T4, TF1, TF2.
