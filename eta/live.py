"""ETA Seviye 2: canlı düzeltme.

Tahmin anında (t0) bilinen gözlemler kullanılır. Bir segmentin bitiş geçişi, ara değerin dayandığı sonraki
konum geldiğinde bilinir: en geç geçiş + aralık + SOURCE_LAG (kaynak ~40 sn gecikmeli).

- Şehir oranı: son CITY_WINDOW içinde bilinen segment sürelerinin tablodaki süreye oranının medyanı. Günün
  genel hızını yakalar (15 Ekim, 13–14 Ekim'den %10 hızlıydı).
- Segment gözlemi: o segmentten son SEG_WINDOW içinde geçen araçların süresi. Ağırlığı tahmin ufku
  uzadıkça azalır (o segmente varıldığında durum değişmiş olabilir).
Şehir oranı "oranların medyanı" değil "toplamların oranı" (budanmış): uzun yolda önemli olan toplam süre,
uzun segmentler daha çok ağırlık almalı. Bu, 40–60 dk ufkunda p90'ı 16,3'ten 14,2 dk'ya indirdi.
Aracın kendi son segmentlerinden oran (2026-10-16 denendi) bir şey katmadı; şehir oranı ve segment gözlemi
bunu zaten yakalıyor.

8 Kasım (tablo 14 gün, test 31 Ekim–5 Kasım): olgun tabloda şehir oranı normal hafta içinde de 1,02–1,04
("toplamların oranı" ortalama–medyan farkını taşır; ağırlıklı medyanı 1,00) ve bütün tahminleri geç gösteriyordu;
0–10 dk'da tek araçlık son gözlem de 14 günlük medyandan gürültülüydü. Seviye 2, 0–20 dk'da Seviye 1'den kötü ve
daha çok kaçırtıyordu. Oran artık ufukla rampalanır (RATIO_RAMP), son gözlemin ağırlığı araç sayısıyla
(n/(n+RECENT_K)): hafta içi ort. mutlak hata 0–5/5–10/10–20/20–40 dk'da 0,61/1,12/1,86/2,94 → 0,55/1,02/1,72/2,81,
40–60 dk aynı (4,41/4,42); kaçırtan %9/22/21/17/20 → %7/17/16/12/14.
"""
import bisect
import collections
import math
import statistics

from .segments import segments

SOURCE_LAG = 45  # sn
CITY_WINDOW = 1800
SEG_WINDOW = 1200
BUCKET = 300  # şehir oranı bu aralıkla güncellenir
TAU = 1200  # sn; segment gözleminin ağırlığı exp(-ufuk/TAU)
ZONE_WINDOW = 1800  # sn
ZONE_K = 5  # bölge oranının ağırlığı n/(n+K); n = farklı araç sayısı
STALE = 100  # sn; "araç hâlâ segmentte" bilgisi bu kadar geriden bilinir (konum ~60 sn'de bir, ~40 sn gecikmeli)
INSIDE_MAX = 3600  # sn; segmentte bundan uzun süredir duran araç (park, mola) sayılmaz
INSIDE_MIN_N = 2  # alt sınır için segmentte en az bu kadar araç
INSIDE_FACTOR = 1.5  # geçen sürelerin medyanı tahminin bu katını aşmıyorsa dokunulmaz
RATIO_RAMP = 3600  # sn; şehir/bölge oranının etkisi segmentin ufku bu kadar olana dek doğrusal artar
RECENT_K = 2  # son segment gözleminin ağırlığı exp(-ufuk/TAU)·n/(n+RECENT_K); n = penceredeki gözlem sayısı


def ramp(ratio, horizon):
    """Oranın ufka göre etkisi: yakında tabloya (oran 1), RATIO_RAMP'ta tam oran."""
    return 1 + (ratio - 1) * min(1.0, max(horizon, 0) / RATIO_RAMP)


def recent_weight(horizon, n):
    return math.exp(-max(horizon, 0) / TAU) * n / (n + RECENT_K)



class Live:
    def __init__(self, table, trips, city_mode="sum", stop_xy=None, incomplete=False):
        """stop_xy verilirse yönlü bölge düzeltmesi açılır (eta/zones.py). incomplete: henüz bitmemiş
        segmentlerden alt sınır (segmente girip çıkmamış araçların geçen süresi)."""
        self.incomplete = incomplete
        self.entries = collections.defaultdict(list)  # (a, b) → [(girişin bilinmesi, giriş, çıkış)]
        self._inside_cache = {}
        self.table = table
        self.city_mode = city_mode
        self.stop_xy = stop_xy
        self.seg = collections.defaultdict(list)  # (a, b) → [(bilinme zamanı, süre)]
        self.zone_obs = collections.defaultdict(list)  # bölge → [(bilinme, gerçek, tablo, araç)]
        self._zone_of, self._zone_cache = {}, {}
        ratios = []
        for tr in trips.values():
            for a, b, dm, t1, dt, gap in segments(tr):
                known = t1 + dt + gap + SOURCE_LAG
                self.seg[(a, b)].append((known, dt))
                exp, _ = table.seg_time(a, b, dm, tr["line"], t1)
                if exp > 0:
                    ratios.append((known, dt, exp))
                    z = self.zone(a, b)
                    if z is not None:
                        self.zone_obs[z].append((known, dt, exp, tr.get("vehicle")))
        if incomplete:
            for tr in trips.values():
                p = tr["p"]
                for (s1, a, _, t1, g1), (s2, b, _, t2, _) in zip(p, p[1:]):
                    if s2 == s1 + 1 and t2 > t1:
                        self.entries[(a, b)].append((t1 + g1 + SOURCE_LAG, t1, t2))
            for v in self.entries.values():
                v.sort()
        for v in self.seg.values():
            v.sort()
        for v in self.zone_obs.values():
            v.sort()
        self._zone_times = {z: [o[0] for o in v] for z, v in self.zone_obs.items()}
        ratios.sort()
        self.city = {}
        times = [r[0] for r in ratios]
        if times:
            for bk in range(int(times[0] // BUCKET), int(times[-1] // BUCKET) + 2):
                t = bk * BUCKET
                lo, hi = bisect.bisect_left(times, t - CITY_WINDOW), bisect.bisect_right(times, t)
                if hi - lo >= 50:
                    self.city[bk] = ratio_of(ratios[lo:hi], city_mode)

    def city_ratio(self, t0):
        return self.city.get(int(t0 // BUCKET), 1.0)

    def zone(self, a, b):
        if self.stop_xy is None:
            return None
        if (a, b) not in self._zone_of:
            from .zones import zone_of
            self._zone_of[(a, b)] = zone_of(self.stop_xy, a, b)
        return self._zone_of[(a, b)]

    def zone_ratio(self, z, t0):
        """(oran, farklı araç sayısı): bölgede son ZONE_WINDOW içinde bilinen segmentlerden (5 dk'lık dilimle)."""
        bk = int(t0 // BUCKET)
        key = (z, bk)
        if key not in self._zone_cache:
            times = self._zone_times.get(z)
            r = (1.0, 0)
            if times:
                t = bk * BUCKET
                lo, hi = bisect.bisect_left(times, t - ZONE_WINDOW), bisect.bisect_right(times, t)
                if hi > lo:
                    obs = self.zone_obs[z][lo:hi]
                    r = (ratio_of([(o[0], o[1], o[2]) for o in obs], self.city_mode), len({o[3] for o in obs}))
            self._zone_cache[key] = r
        return self._zone_cache[key]

    def inside_lower_bound(self, a, b, t0):
        """t0'da bilinen: segmente girmiş, en son bilinen konumda (t0 − STALE) hâlâ çıkmamış araçların en uzun
        geçen süresi (segment süresi için alt sınır); yoksa None."""
        key = (a, b, int(t0 // 60))
        if key in self._inside_cache:
            return self._inside_cache[key]
        lst = self.entries.get((a, b))
        best = None
        if lst:
            asof = t0 - STALE
            lo = bisect.bisect_left(lst, (t0 - INSIDE_MAX, -math.inf, -math.inf))
            hi = bisect.bisect_right(lst, (t0, math.inf, math.inf))
            el = [asof - ta for known, ta, tb in lst[lo:hi] if ta < asof < tb]
            if len(el) >= INSIDE_MIN_N:  # tek araç (durakta bekleyen, arızalı) bütün tahmini çekmesin
                best = statistics.median(el)
        self._inside_cache[key] = best
        return best

    def seg_time(self, a, b, dm, line, t, t0, ratio):
        """Segmentin t anında başlayacağı tahmin edilen süre; t0 tahmin anı, ratio şehir oranı. Bölge açıksa
        şehir oranı, aynı yönlü bölgenin oranıyla farklı araç sayısına göre karıştırılır."""
        base, _ = self.table.seg_time(a, b, dm, line, t)
        z = self.zone(a, b)
        if z is not None:
            zr, n = self.zone_ratio(z, t0)
            w = n / (n + ZONE_K)
            ratio = w * zr + (1 - w) * ratio
        est = base * ramp(ratio, t - t0)
        obs = self.seg.get((a, b))
        if obs:
            hi = bisect.bisect_right(obs, (t0, math.inf))
            lo = bisect.bisect_left(obs, (t0 - SEG_WINDOW, -math.inf))
            if hi > lo:
                recent = statistics.median(o[1] for o in obs[lo:hi])
                w = recent_weight(t - t0, hi - lo)
                est = w * recent + (1 - w) * est
        if self.incomplete:
            lb = self.inside_lower_bound(a, b, t0)
            if lb is not None and lb > INSIDE_FACTOR * est:
                w = math.exp(-max(t - t0, 0) / TAU)
                est = w * lb + (1 - w) * est
        return est


CITY_MODES = ("sum", "wmedian", "logmean")


def ratio_of(items, mode="sum"):
    """[(bilinme, gerçek, tablo)] → şehir oranı. Oranı en uçtaki %5'lik dilimler atılır.

    - sum: toplam gerçek / toplam tablo (uzun segmentler daha ağır; ortalama–medyan farkını da taşır).
    - wmedian: segment oranlarının tablo süresiyle ağırlıklı medyanı.
    - logmean: log-oranların ortalaması, üstel (geometrik ortalama).
    """
    import math
    rs = sorted(items, key=lambda x: x[1] / x[2])
    k = len(rs) // 20
    rs = rs[k:len(rs) - k] or rs
    if mode == "wmedian":
        total, acc = sum(x[2] for x in rs), 0.0
        for x in rs:
            acc += x[2]
            if acc >= total / 2:
                return x[1] / x[2]
    if mode == "logmean":
        return math.exp(sum(math.log(x[1] / x[2]) for x in rs) / len(rs))
    return sum(x[1] for x in rs) / sum(x[2] for x in rs)
