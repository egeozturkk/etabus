"""Henüz kalkmamış seferlerin kalkış tahmini (araç blokları).

Bir sefere çıkacak otobüs çoğunlukla aynı aracın bloğundaki önceki seferi bitirip gelen otobüstür; önceki sefer
geç biterse kalkış gecikir. Araç kimliği günden güne değişir (aynı sefere aynı araç %13) ama blok yapısı sabittir:
dün "A'dan sonra aynı araç B'ye çıktı" ise bugün de %85 öyle. İlk gelen-ilk çıkar eşlemesi bunu bilmediği için
planlıdan çok kötüydü (16 Ekim: eşlenen seferlerde 1,0 → 7,8 dk).

Model: B'nin kalkışı = max(planlı + hattın medyan gecikmesi, A'daki aracın son durağa varışı + mola)
- Blok: referans günün arşivinde aynı aracın ardışık seferleri (dün; pazartesi için cuma, hafta sonu için geçen
  haftanın aynı günü). Anahtar (güzergah kodu, planlı SS:DD).
- A'daki araç: canlı sefer eşleşmesi; varış motorun son durak tahmini, sefer bittiyse gerçek bitiş.
- Mola: hattın, önceki seferi geç bitmiş görevlerdeki "kalkış − önceki bitiş" alt çeyreği (yoksa şehir geneli).
- Sadece güvenilir (yayınlanabilir) sefer eşleşmeleri blok kurar; yanlış A eşleşmesi B'yi boşuna kaydırır.
- Sakin günde geç kalan aracın seferine çoğu zaman yedek araç çıkar. Kaydırma, hattın bugünkü "geç bağ tuttu"
  oranı (B'ye gerçekten bloktaki araç çıktı mı; şehir geneli öncül) MIN_HELD'i geçince ve B'nin ilk durağında
  boşta bekleyen başka araç yoksa uygulanır.
Arşivde (5–16 Ekim, gerçek bitiş saatiyle) önceki seferi geç biten seferlerde hata 18,0 → 7,1 dk (sakin 15–16
Ekim: 7,2/10,7 → 5,8/5,4); oran koşulu olmadan sakin günlerde planlıdan kötüydü.

Hat alışkanlığı (31 Ekim): geç biten A'dan sonra B'yi aynı aracın yapması hatta bağlı (6–27 Ekim, 57 bin geç çift:
hatların yarısında %99+, bazılarında sık yedek). Aynı araç yaparsa gecikme molada emilmiyor, tamamen taşınıyor
(α=1: kaçırtan %4; kısmi emilim kötü); kaçırtmanın kaynağı araç değişimi. Kaydırma, hattın son HOLD_DAYS gündeki
geç çiftlerinde aynı araç oranı HOLD_MIN'i geçiyorsa (en az HOLD_MIN_N çift; hold_rates, gece işi): 21–27 Ekim
testinde, A'nın bitişi bilinirken, geç çiftlerin %72'si kaydırıldı, hata 16,4 → 7,7 dk, kaçırtan %17 → %4 (hep
taşımak %17). Hattın yeterli geçmişi yoksa bugünkü canlı orana (MIN_HELD) düşülür.
"""
import collections
import logging
import math
import re
import statistics
from datetime import datetime, timedelta

from eta.depgbm import FEATURES
from matching.fleet import IST
from matching.history import load_archive_day

from .trips import norm_code

log = logging.getLogger("live")

DEFAULT_LAYOVER = 180  # sn
LOOKAHEAD = 3600  # sn; bu kadar sonrasına kadarki planlı kalkışlar
MEMORY = 3600  # sn; seferini bitiren aracın sıradaki seferi bu kadar planlı saatini geçene kadar hatırlanır
LATE = 180  # sn; bloktaki araç yüzünden planlı+medyandan bu kadar geç: "geç bağ"
MIN_HELD = 0.6  # geç bağ tutma oranı (hat; şehir öncüllü) bunun altındaysa kaydırma yok
PRIOR_N = 3  # hat oranında şehir öncülünün ağırlığı (bağ sayısı)
CITY_LINKS = 400  # şehir oranı için son bu kadar geç bağ
SPARE_M = 300.0  # m; B'nin ilk durağına bu kadar yakın, seferde olmayan araç yedek sayılır
SPARE_SEEN = 300  # sn; yedek son bu kadar süre içinde görülmüş olmalı
HOLD_DAYS = 14  # hold_rates: son bu kadar gün
HOLD_EXCESS = 180  # sn; A'nın bitişi + mola B'nin planlısını bu kadar aşan çiftler "geç"
HOLD_MIN = 0.9  # hattın geç çiftlerinde aynı araç oranı (Laplace) bunun altındaysa kaydırma yok
HOLD_MIN_N = 10

_MS = re.compile(r"/Date\((-?\d+)\)/")


def _ts(v):
    m = _MS.match(v or "")
    return int(m.group(1)) / 1000 if m else None


def reference_day(d):
    """Blok yapısı için referans gün: aynı tarifenin çalıştığı bir önceki gün (hafta içi için dün, pazartesi için
    cuma, hafta sonu için geçen haftanın aynı günü; tatillerde o gün çalışan tarifeye göre: gtfsprep.service_day)."""
    from gtfsprep.service_day import previous_same
    return previous_same(d, 1)[0]


def reference_days(d, n=8):
    """reference_day ve arşivde yoksa yerine geçecek eskiler (yeniden eskiye)."""
    from gtfsprep.service_day import previous_same
    return previous_same(d, n)


def _log_skipped(path, bad, example):
    """Arşiv dosyası başına tek özet satırı (kayıt başına log yok); örnek kayıt 300 karakterle kırpılır."""
    ex = repr(example)
    log.warning("%s: %d bozuk görev arşivi kaydı atlandı; örnek: %s", path, bad,
                ex if len(ex) <= 300 else ex[:300] + "…")


# Bozuk arşiv kaydının verebileceği hatalar: kayıt sözlük değil, alan eksik/tipi yanlış, zaman damgası taşar.
BAD_RECORD = (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError)


def blocks(archive_file):
    """(güzergah, planlı SS:DD) → aynı aracın sıradaki seferi (güzergah, planlı SS:DD)."""
    veh = collections.defaultdict(list)
    bad, example = 0, None
    for r in load_archive_day(archive_file):
        # Bozuk kayıt yalnız kendisi atlanır; günün kalanından blok kurulur.
        try:
            if r.get("SGOREVDURUM") in ("I", "B"):
                continue
            p = _ts(r.get("DTPLANLANANBASLANGICZAMANI"))
            if p is None:
                continue
            k = r["SKAPINUMARA"]
            hash(k)  # liste/sözlük kapı no araç sözlüğüne anahtar olamaz (TypeError)
            if not k:
                continue  # kapı nosu boş görevler tek "araç" değil, birbirine bağlanmasın (40 günde 312 sahte bağ)
            item = (p, (norm_code(r["SGUZERGAHKODU"]), datetime.fromtimestamp(p, IST).strftime("%H:%M")))
        except BAD_RECORD:
            bad += 1
            if bad == 1:
                example = r
            continue
        veh[k].append(item)
    if bad:
        _log_skipped(archive_file, bad, example)
    nxt = {}
    for lst in veh.values():
        lst.sort()
        for (_, a), (_, b) in zip(lst, lst[1:]):
            nxt[a] = b
    return nxt


def learn(archive_files):
    """Hat → (medyan gecikme sn, mola sn) arşivden."""
    ts = _ts
    dly, lay = collections.defaultdict(list), collections.defaultdict(list)
    for f in archive_files:
        veh = collections.defaultdict(list)
        bad, example = 0, None
        for r in load_archive_day(f):
            # Bozuk kayıt yalnız kendisi atlanır; günün kalanı öğrenilir.
            try:
                if r.get("SGOREVDURUM") in ("I", "B"):
                    continue
                a, b, p = ts(r.get("DTBASLAMAZAMANI")), ts(r.get("DTBITISZAMANI")), \
                    ts(r.get("DTPLANLANANBASLANGICZAMANI"))
                if None in (a, b, p) or abs(a - p) > 3600:
                    continue
                k, line = r["SKAPINUMARA"], r["SHATKODU"]
                hash(k)  # liste/sözlük kapı no araç sözlüğüne anahtar olamaz (TypeError)
                if not k:
                    continue  # kapı nosu boş görevler tek "araç" değil (blocks ile aynı)
                if not isinstance(line, str):
                    raise TypeError("SHATKODU metin değil")  # sıralamada metinle karşılaştırılamaz, sözlük anahtarı
            except BAD_RECORD:
                bad += 1
                if bad == 1:
                    example = r
                continue
            veh[k].append((p, a, b, line))
        if bad:
            _log_skipped(f, bad, example)
        for lst in veh.values():
            lst.sort()
            for i, (p, a, b, line) in enumerate(lst):
                dly[line].append(a - p)
                if i and lst[i - 1][2] > p:
                    lay[line].append(a - lst[i - 1][2])
    allv = [x for v in lay.values() for x in v]
    city = statistics.quantiles(allv, n=4)[0] if len(allv) > 20 else DEFAULT_LAYOVER
    out = {}
    for line, v in dly.items():
        if len(v) >= 20:
            lv = lay.get(line, [])
            out[line] = (statistics.median(v), statistics.quantiles(lv, n=4)[0] if len(lv) >= 20 else city)
    return out, city


def next_of(nxt, code, planned):
    """A seferinin (güzergah, planlı epoch) bloktaki sıradakinin (güzergah, planlı epoch); nxt: blocks() sonucu."""
    lt = datetime.fromtimestamp(planned, IST)
    b = nxt.get((norm_code(code), lt.strftime("%H:%M")))
    if not b:
        return None
    h, m = map(int, b[1].split(":"))
    t = lt.replace(hour=h, minute=m, second=0)
    if t.timestamp() < planned:
        t += timedelta(days=1)  # gece yarısını geçen blok
    return b[0], t.timestamp()


def hold_rates(archive_dirs, day, days=HOLD_DAYS, layover=DEFAULT_LAYOVER):
    """Hat → [geç çift, aynı araç yaptı] `day`'den önceki `days` günün arşivinden (her gün kendi referans gününün
    bloğuyla; sadece tamamlanmış ve zamanı sağlam görevler)."""
    from eta.depgbm import _tasks
    from matching.history import archive_path
    out = collections.defaultdict(lambda: [0, 0])
    for k in range(1, days + 1):
        d = day - timedelta(days=k)
        path = archive_path(archive_dirs, d.strftime("%Y%m%d"))
        ref = archive_path(archive_dirs, reference_day(d).strftime("%Y%m%d"))
        if not path or not ref:
            continue
        nxt = blocks(ref)
        by_key = {(code, datetime.fromtimestamp(p, IST).strftime("%H:%M")): (p, b, v)
                  for p, a, b, code, v in _tasks(path)}
        for ka, kb in nxt.items():
            A, B = by_key.get(ka), by_key.get(kb)
            if A and B and A[1] is not None and B[0] >= A[0] and A[1] + layover - B[0] > HOLD_EXCESS:
                c = out[kb[0].split("_")[0]]
                c[0] += 1
                c[1] += A[2] == B[2]
    return dict(out)


class DeparturePredictor:
    STATE = ("mem", "pending", "held", "city_held")  # yeniden başlatmada saklanır (live.serve.save_state)

    def __init__(self, schedule, route_stops, next_trip, line_stats, city_layover, stop_xy=None, hold=None):
        """schedule: live.trips.Schedule; route_stops: güzergah → durak dizisi; next_trip: blocks() sonucu;
        stop_xy: durak kodu → (x, y) (yedek araç denetimi için; yoksa denetim yok); hold: hold_rates() sonucu."""
        self.schedule, self.rs, self.next, self.xy = schedule, route_stops, next_trip, stop_xy or {}
        self.hold = hold or {}
        self.stats, self.city_layover = line_stats, city_layover
        self.mem = {}  # araç → (B anahtarı, A'nın son durağa varışı, A'nın trip_id'si)
        self.pending = {}  # geç tahmin edilen B → (bloktaki araç, hat, planlı)
        self.held = collections.defaultdict(list)  # hat → [tuttu mu]
        self.city_held = collections.deque(maxlen=CITY_LINKS)
        self.line_codes = collections.defaultdict(list)
        for code, v in route_stops.items():
            if v["stops"]:
                self.line_codes[v["line"]].append(code)

    def _next_of(self, code, planned):
        return next_of(self.next, code, planned)

    def _spare_near(self, code, vehicles, matched, now, exclude):
        """B'nin ilk durağında boşta (eşleşmiş seferi olmayan, sefer ortasında olmayan) başka araç var mı?"""
        st = self.rs.get(code, {}).get("stops")
        xy = self.xy.get(st[0][0]) if st else None
        if xy is None:
            return False
        for k, veh in vehicles.items():
            if k == exclude or k in matched or not veh.pts or veh.pts[-1][0] < now - SPARE_SEEN:
                continue
            if veh.trip is not None and not veh.trip.done:
                continue
            _, x, y = veh.pts[-1]
            if abs(x - xy[0]) <= SPARE_M and abs(y - xy[1]) <= SPARE_M and \
                    (x - xy[0]) ** 2 + (y - xy[1]) ** 2 <= SPARE_M ** 2:
                return True
        return False

    def keeps_vehicle(self, line):
        """Geç biten seferden sonra bloktaki araç sıradaki seferi yapar mı: hattın arşivdeki alışkanlığı, yoksa bugünkü
        canlı oran."""
        h = self.hold.get(line)
        if h and h[0] >= HOLD_MIN_N:
            return (h[1] + 1) / (h[0] + 2) >= HOLD_MIN
        return self.held_rate(line) >= MIN_HELD

    def held_rate(self, line):
        c = self.city_held
        city = (sum(c) + 1) / (len(c) + 2)
        h = self.held.get(line, [])
        return (sum(h) + PRIOR_N * city) / (len(h) + PRIOR_N)

    def predict(self, out, matched, now, vehicles=None, trusted=None):
        """out: motor çıktısı; matched: assign() sonucu (zaten yolda olan seferler hariç tutulur); vehicles:
        motorun araç durumları (seferini bitirenlerin gerçek varışı için); trusted: blok kurabilecek (eşleşmesi
        yayınlanabilir) araçlar, None ise hepsi.
        → {trip_id: (planlı kalkış, tahmini kalkış, araç ya da None, servis tarihi, güzergah, oran koşulsuz kalkış)}"""
        running = {m[0]: k for k, m in matched.items()}
        for tid, (k, line, p, a_tid) in list(self.pending.items()):
            # Geç bağ tuttu mu? Bloktaki aracın kendisinden bakılır: B'ye çıktıysa tuttu, başka sefere çıktıysa ya
            # da B'ye başka araç çıktıysa tutmadı. (Sadece "B kalktı mı"ya bakmak yanlı: yedek araç çoğu zaman
            # eşleşmez, tutmayan bağlar hiç sayılmaz ve oran sakin günde de yükselir; 16 Ekim yayıncı denemesi.)
            cur = matched.get(k)
            if tid in running:
                ok = running[tid] == k
            elif cur is not None and cur[0] not in (a_tid, tid):
                ok = False
            elif p < now - MEMORY:
                del self.pending[tid]
                continue
            else:
                continue
            self.held[line].append(ok)
            self.city_held.append(ok)
            del self.pending[tid]
        for k, m in matched.items():
            if trusted is not None and k not in trusted:
                continue
            v = out.get(k)
            nb = self._next_of(m[3], m[2])
            if v is None or nb is None:
                continue
            stops = self.rs.get(v[1], {}).get("stops")
            pred = v[2]
            if stops and pred and pred[-1][0] == len(stops) - 1:
                arrive = pred[-1][2]
                old = self.mem.get(k)
                if old and old[0] == nb and old[1] <= now and arrive > old[1]:
                    # Beklenen varış geçti ama motor seferi bitirmedi: otobüs terminalde bekliyor (sefer ancak
                    # güzergah sonuna çok yaklaşınca biter). Varış ileri itilmez; yoksa B her dakika kayıyordu
                    # (1–2 Kasım: 6_D 12:28'de bitti, B 12:30'da çıktı, "12:54" yayınlandı; kaçırtmaların ~yarısı).
                    arrive = old[1]
                self.mem[k] = (nb, arrive, m[0])
        for k, (nb, arrive, a_tid) in list(self.mem.items()):
            veh = (vehicles or {}).get(k)
            tr = veh.trip if veh else None
            if k not in matched and tr is not None and tr.done and tr.track:
                self.mem[k] = (nb, tr.track[-1][0], a_tid)  # sefer bitti: gerçek varış
            if nb[1] < now - MEMORY:
                del self.mem[k]
        paired = {}
        for k, ((code, p), arrive, a_tid) in self.mem.items():
            for pp, tid, sd in self.schedule.between(code, p - 60, p + 60):
                if tid not in running:
                    paired[tid] = (arrive, k, a_tid)
        res = {}
        for line, codes in self.line_codes.items():
            med_delay, layover = self.stats.get(line, (30, self.city_layover))
            for code in codes:
                for p, tid, sd in self.schedule.between(code, now - 900, now + LOOKAHEAD):
                    if tid in running:
                        continue
                    if tid in paired:
                        arrive, k, a_tid = paired[tid]
                        dep = raw = max(p + med_delay, arrive + layover, now)
                        if dep > p + med_delay + LATE:
                            self.pending[tid] = (k, line, p, a_tid)
                            if not self.keeps_vehicle(line) or \
                                    (self.xy and self._spare_near(code, vehicles or {}, matched, now, k)):
                                dep = max(p + med_delay, now)
                        res[tid] = (p, dep, k, sd, code, raw)
                    elif p >= now:  # saati geçmiş ve bloktaki aracı bilinmeyen sefer büyük ihtimalle kalkmıştır
                        res[tid] = (p, p + med_delay, None, sd, code, p + med_delay)
        return res


# --------------------------------------------------------------------------- model tabanlı (eta.depgbm)

MODEL_LEAD = 1200  # sn; planlı kalkışı bu kadar içindeki seferler (model 0–20 dk ile eğitildi)
REFRESH = 300  # sn; bir seferin tahmini en geç bu aralıkla (ya da blok durumu değişince) yeniden hesaplanır
KNOWN_LAG = 60  # sn; eta.depgbm ile aynı
LAYOVER = 180  # sn; eta.depgbm ile aynı
DTYPE = {"H": 0, "C": 1, "P": 2}


class ModelDeparturePredictor:
    """Henüz kalkmamış seferlerin kalkışı, görev arşivinden öğrenilmiş %30 dilim LightGBM modeliyle (eta.depgbm;
    canlıda eta.trees ile, lightgbm'siz). 19–22 Ekim arşiv testinde kalkışa 5 dk kala hata 2,74 → 2,09 dk,
    kaçırtan (söylenenden 3+ dk erken kalkış) %1 → %2; 10+ dk geç kalkanlarda 22,4 → 15,9 dk.

    Girdiler eğitimdekiyle aynı anlamda canlıdan kurulur: geçmiş gecikme dağılımı ve tipik süre (gece işi,
    dep_hist.pkl), aynı güzergahın bugün güvenilir eşleşmeyle kalkmış son 3 seferi, blokta önceki seferin (A)
    durumu — bitti (aracının seferi bitti: gerçek varış), sürüyor (kalkışı + tipik süre), başlamadı."""
    STATE = ("departed", "seen", "dep_of", "end_of", "mem")  # yeniden başlatmada saklanır (live.serve.save_state)
    publish_margin = 0  # model zaten temkinli (alt dilim); eski kuraldaki 3 dk payı yok
    publish_lead = MODEL_LEAD
    needs_vehicle = False

    def __init__(self, schedule, route_stops, next_trip, model, hist):
        from eta.priors import day_type
        self.schedule, self.rs, self.model, self.hist = schedule, route_stops, model, hist
        self.next = next_trip
        self.day_type = day_type
        self.prev_of = {b: a for a, b in next_trip.items()}
        self.departed = collections.defaultdict(list)  # güzergah → [(kalkış, gecikme)] sıralı
        self.seen = set()
        self.dep_of = {}  # trip_id → kalkış (güvenilir eşleşmeden)
        self.end_of = {}  # trip_id → aracın son durağa varışı (sefer bitince)
        self.mem = {}  # araç → (trip_id, son görülme)
        self.cache = {}  # trip_id → (hesap anı, blok durumu, kalkışa kalan 5 dk dilimi, gecikme)
        self.stats = collections.Counter()
        self.last_x = {}  # trip_id → son model girdileri (tekrar oynatmada teşhis)

    def _hist(self, code, dt, t):
        return self.hist.get((code, dt, datetime.fromtimestamp(t, IST).hour), (math.nan,) * 4)

    def _block(self, code, p, dt, now, running):
        """(durum, pay sn): 0 blok yok, 1 A başlamadı, 2 A sürüyor, 3 A bitti."""
        lt = datetime.fromtimestamp(p, IST)
        a = self.prev_of.get((code, lt.strftime("%H:%M")))
        if not a:
            return 0, math.nan
        h, mnt = map(int, a[1].split(":"))
        pa = lt.replace(hour=h, minute=mnt, second=0).timestamp()
        if pa > p:
            pa -= 86400
        tids = [tid for _, tid, _ in self.schedule.between(a[0], pa - 60, pa + 60)]
        tid = tids[0] if tids else None
        hm, _, _, dur = self._hist(a[0], dt, pa)
        if tid in self.end_of and self.end_of[tid] <= now - KNOWN_LAG:
            st, end = 3, self.end_of[tid]
        elif tid in self.dep_of and self.dep_of[tid] <= now - KNOWN_LAG:
            st, end = 2, self.dep_of[tid] + dur  # aracı izleniyor ve henüz bitmedi
        else:
            # Aracı izlenemedi: durum eğitimdeki tanımla tahmini zamanlardan (planlı + tipik gecikme, + tipik süre).
            # Önceden "kalkmış olmalı" diye hep "sürüyor" sayılıyordu: 20 Ekim tekrar oynatmasında canlı seferlerin
            # %77'si "sürüyor"du (eğitimde %15), tahmini bitişleri medyan 29 dk geçmişti; model boşuna gecikme
            # tahmin edip söylediğinden erken kalkanları %9'a çıkarıyordu.
            start = pa + (hm if hm == hm else 0)
            end = start + dur
            st = 3 if end <= now - KNOWN_LAG else 2 if start <= now - KNOWN_LAG else 1
        return st, (end + LAYOVER - p) if end == end else math.nan

    def predict(self, out, matched, now, vehicles=None, trusted=None):
        """Eski tahminciyle aynı arayüz → {trip_id: (planlı, tahmini kalkış, araç/None, servis tarihi, güzergah, aynı)}"""
        self.observe(out, matched, now, vehicles, trusted)
        return self.forecast(matched, now)

    def observe(self, out, matched, now, vehicles=None, trusted=None):
        """Her adımda: güvenilir eşleşmelerden kalkışlar ve biten seferlerin varışı (gölge modunda tahmin
        seyrek, gözlem her adım; kaçan adımda kalkış ve bitiş bilgisi kaybolur)."""
        for k, m in matched.items():
            if trusted is not None and k not in trusted:
                continue
            tid, planned, code = m[0], m[2], norm_code(m[3])
            dep = out[k][4] if k in out else None
            if dep and tid not in self.seen:
                self.seen.add(tid)
                self.dep_of[tid] = dep
                self.departed[code].append((dep, dep - planned))
                self.departed[code].sort()
            self.mem[k] = (tid, now)
        for k, (tid, seen) in list(self.mem.items()):
            veh = (vehicles or {}).get(k)
            tr = veh.trip if veh else None
            if k not in matched and tr is not None and tr.done and tr.track and tid not in self.end_of:
                self.end_of[tid] = tr.track[-1][0]
            if now - seen > 3 * 3600:
                del self.mem[k]

    def forecast(self, matched, now, fresh=False):
        """fresh: önbelleği kullanma (gölge kaydında girdiler tam o anın değerleri olsun)."""
        running = {m[0]: k for k, m in matched.items()}
        d0 = datetime.fromtimestamp(now, IST).date()
        dt = self.day_type(d0)
        res = {}
        for code in self.schedule.by_code:
            nc = norm_code(code)
            for p, tid, sd in self.schedule.between(code, now, now + MODEL_LEAD):
                if tid in running:
                    continue
                st, slack = self._block(nc, p, dt, now, running)
                slot = int((p - now) // 300)
                c = self.cache.get(tid)
                if c and not fresh and c[1] == st and c[2] == slot and now - c[0] < REFRESH:
                    d = c[3]
                    self.stats["önbellek"] += 1
                else:
                    hm, h10, h90, _ = self._hist(nc, dt, p)
                    rec = [x for x in self.departed.get(nc, ()) if now - 3600 <= x[0] <= now - KNOWN_LAG][-3:]
                    prev = self.schedule.between(code, p - 3 * 3600, p - 1)
                    lt = datetime.fromtimestamp(p, IST)
                    x = {"lead": (p - now) / 60, "hour": lt.hour + lt.minute / 60, "dtype": DTYPE.get(dt, 0),
                         "headway": p - prev[-1][0] if prev else math.nan, "h_med": hm, "h_p10": h10, "h_p90": h90,
                         "r_med": statistics.median([r[1] for r in rec]) if rec else math.nan,
                         "r_max": max(r[1] for r in rec) if rec else math.nan, "r_n": len(rec),
                         "r_age": now - rec[-1][0] if rec else math.nan, "blk_state": st, "blk_slack": slack}
                    d = self.model.predict(x)
                    self.last_x[tid] = x
                    self.cache[tid] = (now, st, slot, d)
                    self.stats["model"] += 1
                dep = max(p + d, now)
                res[tid] = (p, dep, None, sd, code, dep)
        for tid in [t for t, c in self.cache.items() if now - c[0] > 2 * 3600]:
            del self.cache[tid]
            self.last_x.pop(tid, None)
        return res
