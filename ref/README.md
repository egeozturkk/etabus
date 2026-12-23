# Referans tablolar

- `takvim.csv`: Resmî tatiller, dinî bayramlar, arifeler, okul dönemleri, yarıyıl ve ara tatiller, Ramazan. ETA modeli için takvim girdisi.
  - `dogrulama = bilgi`: Tarihler genel bilgiden girildi. Görev arşiviyle doğrulanacak: tatil günlerinde görev sayısı düşer, okul döneminde hafta içi görev ve araç sayısı artar.
  - `dogrulama = arsiv`: Arşivde görüldü.
  - `dogrulama = MEB 2026-2027 çalışma takvimi`: 2026-27 ara ve yarıyıl tatilleri MEB takviminden.
  - Okuyanlar: `eta.priors` (resmî tatil, dinî bayram → Pazar), `eta.asym.school_calendar` (kaçırtma tablosu: okul dönemi ile `ara_tatil`, `yariyil_tatili`, `resmi_tatil`, `dini_bayram`, `kopru` hafta içi günleri okul tatili; `baslangic`, `bitis`, `tur` başlıkları zorunlu, kapsam ilk okul döneminin başından son okul döneminin sonuna kadar — kapsam dışı ya da bozuk takvimde ayrım yapılmaz, yeni okul yılının `okul_donemi` satırı dönem bitmeden eklenmeli).
  - Ramazan başlangıç tarihleri ve 2026-27 okul yılının bitişi kesin değil.
- `tarife_gunleri.csv`: Tatil ve arife günlerinde İETT'nin çalıştırdığı tarife (I hafta içi, C cumartesi, P pazar). `arsiv`: o günün planlı kalkışları en yakın hafta içi / cumartesi / pazar günüyle karşılaştırıldı (eşleşme yüzdesi `not` sütununda); `kural`: geçmişe göre tahmin (hafta içi resmî tatil ve bayram → cumartesi, Yılbaşı ve Kurban 1. gün → pazar, arife → hafta içi). Tabloda olmayan gün gün tipine göre. `gtfsprep.service_day` okur: tarife takvimi (`gtfsprep.planned`), etiketleyicinin kalkış ipucu, kalkış tahmincisinin blok referans günü ve tarife ölçümü.
