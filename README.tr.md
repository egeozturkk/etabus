# etabus

[English](README.md)

İstanbul'da otobüsün durağa kaç dakikada geleceğini tahmin eden bir proje.

İşin zor tarafı şu: İBB bütün otobüslerin konumunu herkese açık bir servisten veriyor ama hangi otobüsün hangi hatta
çalıştığını yazmıyor. etabus önce bunu buluyor. Otobüsün izlediği yola ve önceki günlerde çalıştığı hatlara bakıp hattını çıkarıyor,
sonra da duraklara ne zaman varacağını hesaplıyor.

Bu kişisel bir proje, telefona indirip kullanabileceğin bir uygulama değil. Veri toplama ve tahmin kısmı Ekim 2026'dan beri
küçük bir sunucuda çalışıyor.

## Hemen dene

Python 3.10 ya da üstü yeterli. Başka bir şey kurmana veya indirmene gerek yok:

```bash
python3 -m demo
```

Bu komut birkaç saniyede hayali bir şehir kuruyor: aynı caddeden geçen 4 hat, 24 otobüs ve 4 sabahlık GPS kaydı. Sonra
tahminleri yapıp bir durakta gerçekten ne olduğuyla yan yana gösteriyor (çıktı İngilizce):

```
   Stop 59 at 08:30
   line  bus    predicted       actually came
   D3    X303   08:38 ( 8 min)  08:39
   D4    X403   08:39 ( 8 min)  08:39
   D1    X103   08:45 (14 min)  08:44
```

Buradaki veri uydurma, son sabahın trafiği de bilerek daha yavaş. Yani deneme sistemin nasıl çalıştığını gösterir, ne kadar
isabetli olduğunu göstermez. LightGBM ve GTFS-RT çıktısı da denemede yok.

## Nasıl çalışıyor?

1. Yaklaşık 6.900 aracın konumunu dakikada bir kaydediyor.
2. Her otobüsün izini hat güzergahlarıyla karşılaştırıp hangi hatta olduğunu buluyor.
3. Otobüslerin duraklardan kaçta geçtiğini hesaplıyor ve iki durak arasının günün o saatinde normalde kaç dakika sürdüğünü
   öğreniyor.
4. Tahmin yaparken o anki trafiğe bakıyor: şehir bugün ne kadar yavaş, aynı yoldan az önce geçen otobüsler ne kadar sürdü?
5. LightGBM adlı makine öğrenmesi modeli, kalan hatayı biraz daha azaltıyor.
6. Sonucu JSON ve GTFS-Realtime olarak yayınlıyor. GTFS-Realtime'ı MOTIS gibi rota planlama yazılımları okuyabiliyor.

Her gece de bir önceki günün tahminlerini gerçekte olanla karşılaştırıp tablolarını yeniliyor.

## Ne kadar iyi?

Tahminin ortalama kaç dakika şaştığı, 15 Ekim 2026'da İstanbul'daki gerçek otobüslerle, yaklaşık 9,3 milyon tahmin
üzerinden:

| Otobüsün gelmesine | Yalnız hattın ortalama hızıyla | etabus (LightGBM olmadan) |
|---|---|---|
| 0-5 dk varken | 1,1 dk | **0,6 dk** |
| 5-10 dk varken | 2,4 dk | **1,2 dk** |
| 10-20 dk varken | 4,1 dk | **1,9 dk** |
| 20-40 dk varken | 7,1 dk | **3,7 dk** |
| 40-60 dk varken | 11,3 dk | **6,6 dk** |

Rakamları okurken bilmen gerekenler:

- Bu testte otobüslerin hattı görev kayıtlarından alındı, yani hattı yanlış bulmanın etkisi bu tabloda yok. Aynı gün sistem,
  seferdeki otobüslerin %57'sinin hattını bulabildi; bulduklarının %98,3'ü doğruydu.
- Otobüsün durağa varış saati de GPS noktalarından hesaplanıyor, durakta kimse saat tutmadı.
- Başka uygulamalarla karşılaştırma yapmadım.
- Yalnız otobüsler var. Metrobüs hatları aynı yolu kullandığı için birbirinden ayırt edilemiyor, bu yüzden metrobüs tahmini
  yok.

LightGBM, modelin hiç görmediği iki haftada toplam hatayı %7 azalttı; 10 dakikadan kısa beklemelerde ise çok az kötüleştirdi.
Tablosu [İngilizce README'de](README.md), bütün ölçümler [docs/eta-durum.md](docs/eta-durum.md) dosyasında.

## Gerçek veriyle çalıştırmak istersen

Gerçek veri depoda yok, kendin toplaman gerekiyor:

```bash
python3 -m unittest discover -s tests -t .   # testler; İBB'ye bağlanmaz
python3 -m collector probe                   # erişimin var mı? (limitli servise 2 istek atar)
python3 -m collector run                     # data/ klasörüne sürekli kayıt
```

Sonraki komutlar [İngilizce README'de](README.md) sırayla yazıyor.

Bir ricam var: İETT'nin konum servisi saatte en fazla 100 isteğe izin veriyor, aşarsan seni saatlerce engelleyebiliyor.
Program 90'da duruyor, lütfen bu sayıyı yükseltme.

## Lisans

Kod [MIT](LICENSE) lisanslı, istediğin gibi kullanabilirsin; telif notunu silmemen yeterli. Açık ulaşım verisi İBB Açık Veri
Lisansı'na tabi, ayrıntısı [DATA_LICENSES.md](DATA_LICENSES.md) dosyasında. Projenin İBB, İETT ya da başka bir işletmeciyle
bağı yok, onlar tarafından onaylanmış da değil.
