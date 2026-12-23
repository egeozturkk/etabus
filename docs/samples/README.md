# Örnek yanıtlar ve doğrulanan bulgular (2026-10-13)

**Araç ve görev kayıtları uydurmadır.** `GetFiloAracKonum_json`, `GetHatOtoKonum_json` (`.json` ve `.response.xml`) ve `GetIettArsivGorev_json` gerçek yanıtların alan adlarını, veri türlerini ve tuhaflıklarını (boş alanlar, bayat saatler, `2001-01-01` başlangıcı, iptal kayıtları) taklit eder; işletmeci, garaj, kapı no, plaka, hat, konum ve saatlerin hiçbiri gerçek değildir (konumlar Karadeniz'in ortasındadır). Durum kodlarının oranı da gerçeği yansıtmaz. `GetHat_json.json` gerçektir: herkese açık hat listesinin ilk 300 kaydı.

Aşağıdaki sayılar ve bulgular bu dosyalardan değil, 13 Ekim 2026'da alınan gerçek yanıtlardan çıkarılmıştır; o yanıtlar yayımlanmaz.

Lisans ve atıf: [DATA_LICENSES.md](../../DATA_LICENSES.md).

Çağrılar: filo + 500T (10:24, `SeferGerceklesme` bütçesinden 2), `GetHat_json` (`HatKodu` boş → tüm hatlar), `GetIettArsivGorev_json` (`Tarih=20261012`).

## WSDL
- Dört serviste de `targetNamespace = http://tempuri.org/`, `soapAction = http://tempuri.org/<Metot>`.
- `GetHatOtoKonum_json` parametresi: **`HatKodu`** (`HatNo` değil). `GetHat_json(HatKodu)`, `GetDurak_json(DurakKodu)`, `GetIettArsivGorev_json(Tarih)`.

## Boyutlar (tek çağrı)
| Metot | Kayıt | Ham | gzip | Süre |
|---|---|---|---|---|
| `GetFiloAracKonum_json` | 6 922 araç | 1,1 MB | 142 KB | 1,5 sn |
| `GetHatOtoKonum_json` (500T) | 29 | 7,6 KB | – | 0,4 sn |
| `GetHat_json` | 783 hat | 106 KB | – | 0,2 sn |
| `GetIettArsivGorev_json` | 55 351 görev | 20 MB | 1,7 MB | 7,5 sn |

Filo 60 sn'de bir → günde ~1 440 çağrı × 142 KB ≈ **~200 MB/gün** (gzip). Tahminle uyumlu.

## Kapı no eşleşmesi (en kritik soru) — ✅ aynı biçim
- Filo `KapiNo` ve arşiv `SKAPINUMARA` aynı biçimleri kullanıyor: `A9999`, `A-999`, `A-9999`. Normalizasyon gerekmiyor.
- Filodaki 6 922 aracın 6 137'si dünkü arşivde var; arşivdeki 6 143 aracın 6 137'si filoda. Fark: o gün sefere çıkmayan araçlar ve `G5xxx` gibi birkaç kod.
- 500T'deki 29 aracın 29'u filoda var.
- Arşivde 390 görevde `SKAPINUMARA = null`.

## Tuzaklar (yeni)
- **Filo `Saat` sadece `HH:MM:SS`, tarih yok.** Anlık görüntüde ~760 aracın saati 10'dan farklı (00–23 arası dağılmış) → bayat konumlar, bir kısmı muhtemelen önceki günden. Tarih, çekim zamanına göre çıkarılmalı (`Saat` > çekim saati ise önceki gün) ve bayat kayıtlar işlemede elenmeli.
- Hat bazlı `son_konum_zamani` tam tarih-saat (`2026-10-13 10:24:57`, yerel).
- Arşiv zamanları `/Date(ms)/` biçiminde **gerçek UTC epoch** (ör. 05:05:29 UTC = 08:05 yerel; planlanan 08:05:00 ile tutarlı).
- Arşivde `DTBASLAMAZAMANI` 4 314, `DTBITISZAMANI` 6 724 kayıtta null; bazı kayıtlarda `2001-01-01 00:00` yerel (sentinel) değeri var.
- `SGOREVDURUM` (İBB dokümanında anlamı yok, veri desenine göre kararlaştırıldı 2026-10-13):
  | Kod | Anlam | Dayanak (12 Ekim, 55 351 görev) |
  |---|---|---|
  | `T` | Tamamlandı | 52 724; %96 başlama, %92 bitiş zamanı dolu, medyan süre 63 dk |
  | `I` | İptal | 2 198; %1'inde başlama zamanı var, hiç bitiş yok |
  | `YK` | Yolda kaldı (başladı, bitiremedi) | 339; %88 başlama var, bitiş yok |
  | `B` | Atanmamış / beklemede | 84; zaman yok, %83'ünde kapı no boş |
  | `A` | Yok sayılır | 6 kayıt |
- Filoda `Garaj` 3 070 araçta null; `Hiz` metin olarak geliyor.

## Araçlar hat değiştiriyor mu? (12 Ekim arşivi, `T`+`YK` görevler, 6 126 araç)
| | Değer |
|---|---|
| Gün boyu tek hatta çalışan araç | %81 |
| **Metrobüs hariç** tek hatta çalışan | **%89** (5 518 araçtan 596'sı değiştiriyor) |
| Metrobüs hariç, ardışık iki görevin farklı hatta olması | %2,7 |
| Özel halk otobüsü operatörleri (ÖZULAŞ, Mavi Marmara, Elit…) | %1–5 değiştiriyor |
| İETT'nin kendi otobüsleri (metrobüs hariç) | %20 değiştiriyor |
| Metrobüs araçları (608) | %96'sı gün içinde birden fazla metrobüs hattında (34G↔34AS↔34BZ↔34C…) |
| Hat değişimleri saat dağılımı | 07–09 ve 15–19 zirve |
| Tam 2 hatta çalışan 512 araç | 386'sı bir kez geçip kalıyor, 126'sı gidip geliyor |
| Aynı hatta ardışık görevlerde güzergah kodu değişimi | %79 — neredeyse hepsi yön değişimi (G↔D), 2 042'si aynı yönde farklı varyant |

### Günden güne (6–12 Ekim, 7 günlük arşiv, 6 ardışık gün çifti)
| Grup | Araç-gün | Görevin hattı = dünün ana hattı | Geçmiş günlerde çalıştığı hatlardan biri | Aday küme (medyan / p90) | Gün içinde ardışık görev aynı hatta |
|---|---|---|---|---|---|
| Özel halk otobüsü (ÖHO) | 17 610 | **%85,5** | %85,7 | 1 / 2 | **%99,7** |
| İETT'nin kendi otobüsleri | 12 679 | **%36,1** | %47,5 | 2 / 5 | **%95,1** |
| Metrobüs | 3 452 | %23,8 | %86,8 | 6 / 7 | %53,7 |

- **Düzeltme:** İlk tek günlük bakışta (500T'de 29 araçtan 26'sı) "dünkü hat" güçlü görünmüştü; İETT'nin kendi araçlarında bu **tutmuyor**. İETT araçları her gün farklı hatlara dağıtılıyor (%19,5'i önceki gün hiç çalışmamış).
- **Gün içinde ise hat neredeyse sabit** (İETT %95, ÖHO %99,7). Yani asıl iş: aracın **bugünkü** hattını gün içinde bir kez tespit etmek (iz eşleştirme veya hat çağrısı), sonra bu etiket gün boyu büyük ölçüde geçerli.
- Hafta sonu daha az araç: Cumartesi 4 958, Pazar 4 284 (hafta içi ~6 130).
- İETT araçları günde ~630 farklı hatta çalışıyor (Pazar 327).
- Arşivde 779 hat, `GetHat_json`'da 783 hat.

### Haftalık çeşitlilik ve sefer süresi (6–12 Ekim)
- 7 günde bir aracın çalıştığı farklı hat sayısı: ÖHO medyan 2 (p90 3); **İETT medyan 4 (p90 8, en fazla 15)**; metrobüs medyan 7.
- İETT araçlarında filo verisindeki `Garaj` alanı **her zaman dolu** (null olanlar ÖHO). Bir garajın haftada çalıştırdığı hat sayısı 14–159 → aday hat kümesini daraltan zayıf ama bedava bir kısıt.
- Hat bakış açısı: bugün X hattında çalışan İETT aracının, X'te geçmiş günlerde çalışmış araç havuzunda olma oranı %41 (ÖHO %86).
- Örnek: `132` haftada 29 farklı İETT aracıyla işletilmiş, ardışık günlerde ortak araç %0–50. `500T` (ÖZTAŞ) her gün ~40 araç, ardışık günlerde %85–90 aynı araçlar. "132" ile başlayan 23 ayrı hat kodu var (132A, 132D, 132YS…).
- **Sefer süresi saate göre çok değişiyor** (hafta içi, `T` görevler): aynı güzergahta p90−p10 farkı medyan 31 dk (%51). `132_G_D0`: 05'te 49 dk, 17'de 104 dk. `500T_G_D0`: 04'te 83 dk, 07'de 158 dk. Kalkış saati tarifeye uysa da (medyan +0,5 dk) varış saati tarifeden büyük sapıyor.
