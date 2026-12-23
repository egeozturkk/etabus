"""ETA Seviye 1: durak arası segment süreleri, segment × gün tipi × zaman dilimi medyanı.

Segment hatta değil fiziksel durak çiftine bağlı (aynı iki durak arasından geçen bütün hatlar birleşir).
Süre, durak geçiş zamanları arasındaki fark (passing/ çıktısı; durakta bekleme dahil, çünkü geçiş zamanı
ayrılış anı). Sadece ardışık sıradaki duraklar kullanılır.

Tahmin: hiyerarşik küçültme (empirik Bayes). Her düzeyin medyanı bir üst düzeyin tahminine gözlem sayısıyla
çekilir: e = (n·medyan + EB_K·üst)/(n + EB_K). Zincir: tepe → gün (× gün içi profil) → saat → 15 dk dilim.
Tepe: hattın o saatteki ortalama hızıyla mesafe (yoksa şehir hızı); hafta sonu/tatilde segmentin hafta içi verisi
varsa hafta içi tahmini × arşivden gün tipi oranı. Gün içi profil: segmentin gün medyanı saatten bağımsız; o saate
hattın (yoksa şehrin) o saatteki hızının gün tipi ortalamasına oranıyla taşınır.

9 Kasım ölçümü (31 Ekim – 8 Kasım, tablo testten önceki 3/7/14 gün; eski yöntem: n ≥ 3 ilk dolu düzey): hafta
içinde 14 günle fark yok; hafta sonu/tatilde Seviye 2 ort. mutlak hata 10–20/20–40/40–60 dk 14 günle
1,62/2,70/4,39 → 1,58/2,63/4,26, 7 günle 1,74/2,96/4,91 → 1,69/2,84/4,67, kaçırtma 1–2 puan az. k=8–16 hafta
sonunda biraz daha iyi ama hafta içi 40–60 dk'yı bozuyor; k=4.
"""
import collections
import csv
import gzip
import statistics
from array import array
from datetime import date, datetime

from matching.fleet import IST

MAX_SEG_S = 1800  # sn; daha uzun segment süresi hatalı/kesintili sayılır
MAX_SPEED = 25.0  # m/sn
# Geçiş, iki konum noktası arasından ara değerle bulunur; aralık uzunsa geçiş saati uydurmadır. İBB engeli (01–09,
# 18–20) yüzünden 3 Kasım'da 18–19 geçişlerinin %97–100'ü 15+ dk'lık boşluktan üretilmişti ve segment tablosuna
# giriyordu (akşam zirvesi dilimlerinde gerçek gözlem yokken). Normal geçişlerin %97'sinin aralığı ≤3 dk.
MAX_GAP = 300  # sn
MIN_N = 3  # eski tablo biçimi (n'siz) yüklenirken her dilimin varsayılan gözlem sayısı; counts() eşiği
EB_K = 4  # küçültme gücü: n gözlemli dilim bir üst düzeye EB_K gözlem ağırlığıyla çekilir
N_CAP = 1023  # dilim değeri tek tamsayıda: (2·medyan) << 10 | min(n, N_CAP)


from .priors import day_type  # noqa: E402 — tatiller pazar sayılır


def local(t):
    return datetime.fromtimestamp(t, IST)


def load_trips(path):
    """görev → [(sıra, durak, ölçü, geçiş, aralık)] sıralı; hat ve güzergah ile. Aralık: geçişin dayandığı
    iki konum arası süre (geçiş en geç bu kadar sonra bilinir)."""
    trips = {}
    with gzip.open(path, "rt", newline="") as f:
        for r in csv.DictReader(f):
            key = r["task"]
            if key not in trips:
                trips[key] = {"line": r["line"], "route": r["route"], "vehicle": r["vehicle"], "p": []}
            trips[key]["p"].append((int(r["seq"]), r["stop"], float(r["m"]), int(r["t"]), int(r["gap"])))
    for tr in trips.values():
        tr["p"].sort()
    return trips


def segments(trip):
    """Ardışık durak çiftleri: (a, b, mesafe, başlangıç zamanı, süre, bitiş geçişinin aralığı)."""
    p = trip["p"]
    for (s1, a, m1, t1, g1), (s2, b, m2, t2, g2) in zip(p, p[1:]):
        dt, dm = t2 - t1, m2 - m1
        if s2 != s1 + 1 or dt <= 0 or dt > MAX_SEG_S or dm <= 0 or dm / dt > MAX_SPEED or max(g1, g2) > MAX_GAP:
            continue
        yield a, b, dm, t1, dt, g2


DTP = {"H": 0, "C": 1, "P": 2}
SLOTS = 96 + 24 + 1  # 15 dk dilimler, saatler, gün geneli
SPEED_EVERY = 5  # hız medyanları için her 5. gözlem yeter (bellek)


class Table:
    """Segment × gün tipi × dilim medyanları. Kompakt: segmentler sayı kimliğiyle, süreler 2 baytlık dizilerde
    (4 haftalık veride kurulum belleği ~1 GB; ham listelerle ~9 GB olurdu). `save`/`load` ile bitmiş tablo
    dosyaya yazılır; canlı süreç sadece onu yükler."""

    def __init__(self):
        self.seg_id = {}  # (a, b) → kimlik
        self.obs = collections.defaultdict(lambda: array("H"))  # anahtar → süreler (sn)
        self.speed = collections.defaultdict(lambda: array("f"))  # (hat, gün tipi, saat) → hızlar
        self.city = collections.defaultdict(lambda: array("f"))  # (gün tipi, saat) → hızlar
        self.cell = {}  # anahtar → (2·medyan) << 10 | min(n, N_CAP); bkz. cell_get
        self.line_speed, self.city_speed = {}, {}
        self.line_avg, self.city_avg = {}, {}  # (hat, gün tipi) / gün tipi → gözlem ağırlıklı ortalama saatlik hız
        self.ratio, self.city_ratio = {}, {}  # arşiv önbilgisi: (hat, gün tipi, saat) → hafta içine oran
        self._n = 0

    @staticmethod
    def key(sid, dtp, res, slot):
        code = slot if res == 15 else 96 + slot if res == 60 else 120
        return (sid * 3 + DTP[dtp]) * SLOTS + code

    def add_segment(self, line, a, b, dm, t1, dt):
        lt = local(t1)
        dtp, slot15, hour = day_type(lt.date()), (lt.hour * 60 + lt.minute) // 15, lt.hour
        sid = self.seg_id.setdefault((a, b), len(self.seg_id))
        for res, slot in ((15, slot15), (60, hour), (0, 0)):
            self.obs[self.key(sid, dtp, res, slot)].append(min(int(dt), 65535))
        self._n += 1
        if self._n % SPEED_EVERY == 0:
            self.speed[(line, dtp, hour)].append(dm / dt)
            self.city[(dtp, hour)].append(dm / dt)

    def add_trips(self, trips):
        for tr in trips.values():
            for a, b, dm, t1, dt, _ in segments(tr):
                self.add_segment(tr["line"], a, b, dm, t1, dt)

    def add_file(self, path):
        """passing/ çıktısını görev görev akıtarak ekler (günün tamamını belleğe almadan)."""
        cur, trip = None, None
        with gzip.open(path, "rt", newline="") as f:
            for r in csv.DictReader(f):
                if r["task"] != cur:
                    if trip:
                        trip["p"].sort()
                        self.add_trips({cur: trip})
                    cur, trip = r["task"], {"line": r["line"], "p": []}
                trip["p"].append((int(r["seq"]), r["stop"], float(r["m"]), int(r["t"]), int(r["gap"])))
        if trip:
            trip["p"].sort()
            self.add_trips({cur: trip})

    def finalize(self):
        self.cell = {k: round(2 * statistics.median(v)) << 10 | min(len(v), N_CAP) for k, v in self.obs.items()}
        self.line_speed = {k: statistics.median(v) for k, v in self.speed.items() if len(v) >= 20 // SPEED_EVERY}
        self.city_speed = {k: statistics.median(v) for k, v in self.city.items()}
        la, ca = collections.defaultdict(lambda: [0.0, 0]), collections.defaultdict(lambda: [0.0, 0])
        for (line, d, h), v in self.speed.items():
            if (line, d, h) in self.line_speed:
                la[(line, d)][0] += self.line_speed[(line, d, h)] * len(v)
                la[(line, d)][1] += len(v)
        for (d, h), v in self.city.items():
            ca[d][0] += self.city_speed[(d, h)] * len(v)
            ca[d][1] += len(v)
        self.line_avg = {k: s / n for k, (s, n) in la.items()}
        self.city_avg = {k: s / n for k, (s, n) in ca.items()}
        self.obs = self.speed = self.city = None

    def cell_get(self, key):
        """(medyan sn, n) ya da None"""
        c = self.cell.get(key)
        return None if c is None else ((c >> 10) / 2, c & N_CAP)

    def counts(self):
        """(gün geneli segment sayısı, segment × 15 dk dilim sayısı), en az MIN_N gözlemli"""
        ok = [k for k, c in self.cell.items() if c & N_CAP >= MIN_N]
        return sum(1 for k in ok if k % SLOTS == 120), sum(1 for k in ok if k % SLOTS < 96)

    def set_priors(self, priors):
        self.ratio, self.city_ratio = priors["ratio"], priors["city_ratio"]

    def save(self, path):
        import pickle
        with open(path, "wb") as f:
            pickle.dump({"seg_id": self.seg_id, "cell": self.cell, "line_speed": self.line_speed,
                         "city_speed": self.city_speed, "line_avg": self.line_avg, "city_avg": self.city_avg,
                         "ratio": self.ratio, "city_ratio": self.city_ratio},
                        f, pickle.HIGHEST_PROTOCOL)

    @classmethod
    def load(cls, path):
        import pickle
        t = cls()
        with open(path, "rb") as f:
            d = pickle.load(f)
        t.seg_id, t.line_speed, t.city_speed = d["seg_id"], d["line_speed"], d["city_speed"]
        if "cell" in d:
            t.cell = d["cell"]
        else:  # eski biçim: sadece n ≥ MIN_N medyanlar, n bilinmiyor; gün içi profil yok (oran 1)
            t.cell = {k: round(2 * v) << 10 | MIN_N for k, v in d["med"].items()}
        t.line_avg, t.city_avg = d.get("line_avg", {}), d.get("city_avg", {})
        t.ratio, t.city_ratio = d.get("ratio", {}), d.get("city_ratio", {})
        t.obs = t.speed = t.city = None
        return t

    def day_ratio(self, line, dtp, hour):
        """Arşivden: bu hattın bu gün tipi ve saatteki sefer süresinin hafta içine oranı (yoksa şehir, yoksa 1)."""
        return self.ratio.get((line, dtp, hour)) or self.city_ratio.get((dtp, hour)) or 1.0

    def profile(self, line, dtp, hour):
        """Segmentin gün medyanını o saate taşıyan çarpan: gün tipi ortalama hızı / o saatin hızı (hat, yoksa şehir)."""
        v, avg = self.line_speed.get((line, dtp, hour)), self.line_avg.get((line, dtp))
        if v and avg:
            return avg / v
        v, avg = self.city_speed.get((dtp, hour)), self.city_avg.get(dtp)
        if v and avg:
            return avg / v
        return 1.0

    def speed_time(self, dm, line, dtp, hour):
        """Segment verisi olmadan: hattın o saatteki hızı, yoksa şehir hızı; gün tipinde hiç yoksa hafta içi × oran."""
        for d in (dtp, "H") if dtp != "H" else (dtp,):
            k = 1.0 if d == dtp else self.day_ratio(line, dtp, hour)
            tag = "" if d == dtp else " (hafta içi × oran)"
            v = self.line_speed.get((line, d, hour))
            if v:
                return dm / v * k, "hat hızı" + tag
            v = self.city_speed.get((d, hour))
            if v:
                return dm / v * k, "şehir hızı" + tag
        return dm / 5.0, "şehir hızı"

    def estimate(self, sid, dtp, s15, hour, line, dm):
        """(süre, kaynak, segmentin bu gün tipindeki en büyük gözlem sayısı)"""
        est = src = None
        if dtp != "H" and sid is not None:
            w, wsrc, wn = self.estimate(sid, "H", s15, hour, line, dm)
            if wn:
                est, src = w * self.day_ratio(line, dtp, hour), wsrc + " (hafta içi × oran)"
        if est is None:
            est, src = self.speed_time(dm, line, dtp, hour)
        n_max = 0
        if sid is not None:
            for res, slot, name in ((0, 0, "gün"), (60, hour, "saat"), (15, s15, "15dk")):
                c = self.cell_get(self.key(sid, dtp, res, slot))
                if c:
                    m, n = c
                    if res == 0:
                        m *= self.profile(line, dtp, hour)
                    est = (n * m + EB_K * est) / (n + EB_K)
                    src, n_max = name, max(n_max, n)
        return est, src, n_max

    def seg_time(self, a, b, dm, line, t):
        """(süre, kaynak). Kaynak: segment verisinin en ince düzeyi (15dk/saat/gün), yoksa hız; gün tipinde segment
        verisi yoksa hafta içi tahmini arşivden öğrenilen gün tipi oranıyla ölçeklenir."""
        lt = local(t)
        v, src, _ = self.estimate(self.seg_id.get((a, b)), day_type(lt.date()), (lt.hour * 60 + lt.minute) // 15,
                                  lt.hour, line, dm)
        return v, src


def line_speed_only(table, line, t, dm):
    """Karşılaştırma: segment bilgisi olmadan hattın o saatteki ortalama hızı (statik tarifenin muadili)."""
    lt = local(t)
    dtp = day_type(lt.date())
    v = table.line_speed.get((line, dtp, lt.hour)) or table.city_speed.get((dtp, lt.hour), 5.0)
    return dm / v
