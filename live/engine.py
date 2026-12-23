"""Canlı tahmin motoru: filo anlık görüntüsü → araç etiketi → güzergah üzerindeki konum → durak geçişleri
→ sonraki duraklara varış tahmini (ETA Seviye 2).

Her dakika `step(fetched_utc, payload)` çağrılır. Geçmiş günlerdeki ölçümlerden farkı: hat ve güzergah
görev arşivinden değil eşleştiriciden gelir, sefer başı/sonu izden çıkarılır, gözlemler sadece o ana kadar
bilinenlerdir.
"""
import collections
import logging
import math
from datetime import datetime, timedelta

from eta.live import CITY_WINDOW, SEG_WINDOW, ZONE_K, ZONE_WINDOW, ramp, ratio_of, recent_weight
from eta.zones import zone_of
from matching.fleet import IST
from matching.geo import to_xy
from matching.match import MIN_STEP, decide, match
from matching.departure import cue_lines
from matching.score import candidates, features
from passing.compute import passings
from passing.stops import project_forward

log = logging.getLogger("live")

KEEP = 7200  # sn; araç başına tutulan iz
WINDOW = 3600  # sn; eşleştirme penceresi
# Noktanın güzergah yakınlığı (index.near_compact, motorun en pahalı çağrısı) eşleştirme isteyince hesaplanır:
# pencereden eşleştirilmeden çıkan noktalar (ısınmada 2 saatlik geçmişin yarısı) hiç hesaplanmaz.
class _Lazy:
    def __reduce__(self):  # kayıtlı durumdan (live.serve) yüklenince yine aynı nesne: `is LAZY` bozulmaz
        return "LAZY"


LAZY = _Lazy()
MIN_POINTS = 4
CONFIRM = 2
TODAY_MEMORY = 4 * 3600
TRIP_START_ZONE = 300.0  # m; sefer başlangıcı bu ölçünün altında görülmüşse oradan başlar
TRIP_END_ZONE = 150.0  # m; güzergah sonuna bu kadar kalınca sefer bitti
FALLBACK_LOOKBACK = 600  # sn; sefer başı pencerede yoksa son bu kadarlık iz
TOL = 80.0
MAX_SPEED = 30.0
HORIZON = 5400  # sn; bu kadar ileriye tahmin
# Durak dizisi kardeş varyanttan üretilmiş güzergahta (passing.stops.synthesize_siblings) varyant bir yerde kardeşin
# yolundan ayrılabilir: 16 Ekim 10–12'de 10–20 dk 2,3 dk (GTFS 1,6) ama 20–40 dk 5,3 (2,7), 40–60 dk 12,4 (5,3).
SYNTH_HORIZON = 1200
# Metrobüs: 8 hat aynı koridoru paylaşıyor ve araçlar gün içinde hat değiştiriyor (ardışık görev aynı hat %54); iz
# hattı ayıramıyor ("belirsiz" %78, kapsama %4; 16 Ekim). Adaylar yalnız bu hatlarsa araç grup etiketi alır;
# tahmin, aday varyantların hepsinin ilerisinde ortak olan istasyonlarla sınırlıdır. Sefere bağlanmaz (MOTIS'e
# gitmez), arrivals.json'da görünür.
METROBUS_LINES = frozenset({"34", "34A", "34AS", "34B", "34BZ", "34C", "34G", "34Z"})
METROBUS = "Metrobüs"
METROBUS_MIN_M = 3000.0  # m; grup etiketi için açıklanan en az iz (decide'ın min_geo_m'i)
RECHECK = 300  # sn; etiketi oturmuş araçta tam iz eşleştirme aralığı
SKIP_LOG_EVERY = 600  # sn; bozuk filo kaydı özet log satırları arası en az süre


class Trip:
    __slots__ = ("ri", "code", "track", "passed", "done", "last_t", "on_route")

    def __init__(self, ri, code):
        self.ri, self.code = ri, code
        self.track = []  # [(t, ölçü)]
        self.passed = {}  # durak sırası → geçiş zamanı
        self.done = False
        self.last_t = None  # izdüşümü yapılmış son nokta (izi her adımda baştan değil, yeni noktalarla uzatmak için)
        self.on_route = False  # aracın son konumu bu güzergaha oturuyor mu


class Vehicle:
    __slots__ = ("pts", "near", "last_t", "stay_t", "recent", "today", "label", "trip", "why", "variants",
                 "full_at", "matched_pt", "skip", "cands")

    def __init__(self):
        self.pts, self.near = [], []
        self.last_t = None
        self.stay_t = None
        self.recent = []
        self.today = None
        self.label = None
        self.trip = None
        self.why = None
        self.variants = []
        self.full_at = 0.0  # son tam iz eşleştirme
        self.matched_pt = None  # son tam eşleştirmede izin son noktası
        self.skip = None  # etiketli ama tahmin çıkmadıysa nedeni (kapsama analizi)
        self.cands = None  # etiketsizse eşleştirmenin aday hatları ve açıkladıkları iz (kapsama analizi)


class LiveObs:
    """Bugün bilinen segment süreleri: şehir oranı, yönlü bölge oranı ve segmentin son gözlemleri (eta/live.py ile
    aynı kurallar).

    Pencereler gözlemin geçiş anına göre (bilinme anına göre değil): geç etiketlenen araç izini geriye işleyince
    yarım saat önceki geçişleri "şimdi" kaydedilir. 20 Ekim 13–14 tekrar oynatmasında gözlemlerin %30'u geçişten
    7 dk, %10'u 30 dk sonra bilindi; bilinme anına göre pencerede bunlar taze sayılıyor, segmentin son gözlemi de
    daha yeni bir geçişin üzerine yazılıyordu (eta/live.py'nin ölçtüğü tasarımda her gözlem geçişten ~1–2 dk
    sonra bilinir). Sıra artık tam monoton olmadığından budama soldan, kullanım pencereyle süzülerek."""

    def __init__(self, table, stop_xy=None):
        self.table = table
        self.stop_xy = stop_xy
        self.seg = collections.defaultdict(collections.deque)  # (a, b) → [(geçiş, süre)]
        self.last = {}  # (a, b) → en yeni geçişli (geçiş, süre); seg SEG_WINDOW'da budanır, Seviye 3 30 dk'ya bakar
        self.ratios = collections.deque()  # (geçiş, gerçek, tablo)
        self.zone_obs = collections.defaultdict(collections.deque)  # bölge → [(geçiş, gerçek, tablo, araç)]
        self.zones = {}  # bölge → (oran, farklı araç)
        self._zone_of = {}
        self.city = 1.0

    def zone(self, a, b):
        if self.stop_xy is None:
            return None
        if (a, b) not in self._zone_of:
            self._zone_of[(a, b)] = zone_of(self.stop_xy, a, b)
        return self._zone_of[(a, b)]

    def add(self, a, b, dm, line, t1, dt, known, vehicle=None):
        tb = t1 + dt  # geçiş anı (known: kaydedildiği an, sadece bilgi)
        self.seg[(a, b)].append((tb, dt))
        if (a, b) not in self.last or tb >= self.last[(a, b)][0]:
            self.last[(a, b)] = (tb, dt)
        exp, _ = self.table.seg_time(a, b, dm, line, t1)
        if exp > 0:
            self.ratios.append((tb, dt, exp))
            z = self.zone(a, b)
            if z is not None:
                self.zone_obs[z].append((tb, dt, exp, vehicle))

    def refresh(self, now):
        cut = now - CITY_WINDOW
        while self.ratios and self.ratios[0][0] < cut:
            self.ratios.popleft()
        cur = [r for r in self.ratios if r[0] >= cut]
        self.city = ratio_of(cur) if len(cur) >= 50 else 1.0
        self.zones = {}
        cut = now - ZONE_WINDOW
        for z, obs in list(self.zone_obs.items()):
            while obs and obs[0][0] < cut:
                obs.popleft()
            cur = [o for o in obs if o[0] >= cut]
            if not cur:
                if not obs:
                    del self.zone_obs[z]
                continue
            self.zones[z] = (ratio_of([(o[0], o[1], o[2]) for o in cur]), len({o[3] for o in cur}))

    def seg_time(self, a, b, dm, line, t, now):
        base, _ = self.table.seg_time(a, b, dm, line, t)
        ratio = self.city
        zr = self.zones.get(self.zone(a, b))
        if zr:
            w = zr[1] / (zr[1] + ZONE_K)
            ratio = w * zr[0] + (1 - w) * ratio
        est = base * ramp(ratio, t - now)  # eta/live.py: oran ufukla rampalanır, son gözlem araç sayısıyla
        obs = self.seg.get((a, b))
        if obs:
            cut = now - SEG_WINDOW
            while obs and obs[0][0] < cut:
                obs.popleft()
            cur = sorted(o[1] for o in obs if o[0] >= cut)
            if cur:
                recent = (cur[(len(cur) - 1) // 2] + cur[len(cur) // 2]) / 2  # medyan (eta/live.py ile aynı)
                w = recent_weight(t - now, len(cur))
                est = w * recent + (1 - w) * est
        return est


class Engine:
    def __init__(self, index, route_stops, table, ctx):
        """ctx: history, active, pools, garage_of, geo_lines, schedule, model, veto (matching.evaluate_archive ile aynı)."""
        self.index, self.route_stops, self.ctx = index, route_stops, ctx
        self.obs = LiveObs(table, ctx.get("stop_xy"))
        self.v: dict[str, Vehicle] = {}
        self.now = None
        self.stats = collections.Counter()
        self.preferred = {}  # kapı no → sefer eşleştirmenin seçtiği güzergah kodu
        self.code_ri = {r.code: ri for ri, r in enumerate(index.routes)}
        self._skip_log_at, self._skip_unlogged = None, 0  # bozuk filo kaydı özet logu (skipped)
        self.last_ingest = None  # son ayrıştırılan görüntü: (zaman, kayıt sayısı | None, atlanan); /status.json için

    def prefer(self, k, code):
        self.preferred[k] = code
        veh = self.v.get(k)
        if veh and veh.trip and veh.trip.code != code:
            veh.full_at = 0.0  # sefer eşleştirme başka varyant buldu: bir sonraki adımda tam eşleştirme (RECHECK beklenmez)

    # ------------------------------------------------------------ girdi
    def ingest(self, fetched_utc: datetime, payload):
        fetched = fetched_utc.astimezone(IST)
        bad, example = 0, None
        for rec in payload:
            # Bozuk kayıt (Saat 24+ ya da biçimsiz, koordinat sayı değil/sonsuz, KapiNo yok, kayıt sözlük değil)
            # yalnız kendisi atlanır; görüntünün kalanı işlenir.
            try:
                k = rec.get("KapiNo")
                h, m, s = (int(p) for p in rec["Saat"].split(":"))
                lon, lat = float(rec["Boylam"]), float(rec["Enlem"])
                t = fetched.replace(hour=h, minute=m, second=s, microsecond=0)
                hash(k)  # liste/sözlük KapiNo araç sözlüğüne anahtar olamaz (TypeError)
                ok = k and math.isfinite(lon) and math.isfinite(lat)
            except (KeyError, ValueError, AttributeError, TypeError, OverflowError):
                ok = False
            if not ok:
                bad += 1
                if example is None:
                    example = rec
                continue
            if t > fetched + timedelta(minutes=2):
                t -= timedelta(days=1)
            t = t.timestamp()
            veh = self.v.setdefault(k, Vehicle())
            if veh.last_t is not None and t <= veh.last_t:
                continue
            veh.last_t = t
            x, y = to_xy(lon, lat)
            if veh.pts and math.hypot(x - veh.pts[-1][1], y - veh.pts[-1][2]) < MIN_STEP:
                veh.stay_t = t  # yerinde bekliyor: bu yerde son görüldüğü an
                continue
            if veh.stay_t is not None and veh.pts and veh.stay_t > veh.pts[-1][0]:
                # Bekleme bitti: aynı yerde son görüldüğü anı da ekle; yoksa durak/terminalden ayrılış anı
                # varış anı olarak görünür (sefer kalkışı bekleme süresi kadar erken çıkar).
                _, px, py = veh.pts[-1]
                veh.pts.append((veh.stay_t, px, py))
                veh.near.append(veh.near[-1])
            veh.stay_t = None
            veh.pts.append((t, x, y))
            veh.near.append(LAZY)
            while veh.pts and veh.pts[0][0] < t - KEEP:
                veh.pts.pop(0)
                veh.near.pop(0)
        try:
            n = len(payload)
        except TypeError:
            n = None
        self.last_ingest = (fetched_utc.timestamp(), n, bad)
        if bad:
            self.skipped(fetched_utc.timestamp(), bad, example)

    def skipped(self, now, bad, example):
        """Atlanan filo kayıtlarını say; özet log satırı ilk görülüşte, sonra en fazla SKIP_LOG_EVERY'de bir (bozuk
        kayıt her görüntüde tekrarlanabilir), son satırdan beri atlananların toplamıyla."""
        self.stats["atlanan filo kaydı"] += bad
        self._skip_unlogged += bad
        if self._skip_log_at is not None and 0 <= now - self._skip_log_at < SKIP_LOG_EVERY:
            return
        ex = repr(example)
        log.warning("filo görüntüsünde bozuk kayıt atlandı: bu görüntüde %d, son özetten beri %d, toplam %d; örnek: %s",
                    bad, self._skip_unlogged, self.stats["atlanan filo kaydı"],
                    ex if len(ex) <= 300 else ex[:300] + "…")
        self._skip_log_at, self._skip_unlogged = now, 0

    # ------------------------------------------------------------ etiket
    def label(self, k, veh):
        c = self.ctx
        i0 = next((i for i, p in enumerate(veh.pts) if p[0] >= self.now - WINDOW), len(veh.pts))
        for j in range(i0 - 1, -1, -1):  # pencereden çıkan noktaların güzergah yakınlıkları bellekte tutulmaz
            if veh.near[j] is None:
                break
            veh.near[j] = None
        for j in range(i0, len(veh.pts)):
            if veh.near[j] is LAZY:
                veh.near[j] = self.index.near_compact(veh.pts[j][1], veh.pts[j][2])
        pts, near = veh.pts[i0:], veh.near[i0:]
        if len(pts) < MIN_POINTS:
            veh.recent, veh.label, veh.why = [], None, "az nokta"
            return None
        res = match(self.index, pts, near=near)
        h = c["history"].get(k, {})
        pool = c["pools"].get(c["garage_of"].get(k))
        line, why = decide(res, h, c["active"], pool, c["geo_lines"])
        ev = c["evidence"].line(k, self.now) if c.get("evidence") else None
        if ev and ev != line and ev in res.lines:
            # Hat çağrısında bu hatta görüldü ve iz bununla uyumlu (14–20 Ekim: 3 saate kadar %97,7+ doğru).
            line, why = ev, "hat çağrısı"
        if line is None and self.is_metrobus(res, h, c["active"]):
            line, why = METROBUS, "metrobüs koridoru"
        if why == "geometri":
            veh.today = (line, self.now)
        if line and line != METROBUS and why != "hat çağrısı" and c.get("model"):
            tl = veh.today[0] if veh.today and self.now - veh.today[1] <= TODAY_MEMORY else None
            dep = cue_lines(self.index, c["schedule"], pts, near) if c.get("schedule") else None
            x = dict(features(res, candidates(res, c["active"]), h, pool, tl, dep, c["geo_lines"])).get(line)
            if x is None or c["model"].prob(x) < c["veto"]:
                line, why = None, "model veto"
        veh.cands = None if line else [(l, int(res.scores.get(l, 0))) for l in res.lines[:6]]
        veh.recent = (veh.recent + [line])[-CONFIRM:]
        if len(veh.recent) < CONFIRM or len(set(veh.recent)) > 1 or line is None:
            veh.label, veh.why = None, why if line is None else "tutarsız"
            return None
        veh.label, veh.why = line, why
        if line == METROBUS:
            return self.pick_metrobus(veh, res)
        return self.pick_variant(k, res, line)

    def line_targets(self, now, limit=200):
        """Hat çağrısı hedefleri: etiketsiz, hareketli araçların aday hatları (her araç 1 puanı adaylarına böler).
        Geçerli kanıtı olan araçlar (iz kanıtla uyuşmuyor; tekrar çağırmak çözmez) ve adaylarında Metrobüs hattı
        olanlar (grup etiketi kapsıyor; ilk denemede listenin başında koridoru paylaşan AVR1 vardı) sayılmaz. Toplayıcı bu sırayla çağırır (collector.streams)."""
        score = collections.Counter()
        ev = self.ctx.get("evidence")
        for k, veh in self.v.items():
            if veh.label or not veh.cands or not veh.pts or veh.pts[-1][0] < now - 600:
                continue
            if ev and ev.line(k, now):
                continue
            if any(l in METROBUS_LINES for l, _ in veh.cands):
                continue  # büyük ihtimalle Metrobüs aracı: koridoru paylaşan hattı (AVR1 vb.) çağırmak çözmez
            lines = [l for l, _ in veh.cands]
            for l in lines:
                score[l] += 1 / len(lines)
        return [(l, round(v, 2)) for l, v in score.most_common(limit)]

    @staticmethod
    def is_metrobus(res, history, active):
        """Adaylarda Metrobüs hattı var ve Metrobüs dışı çalışan adayların hiçbiri bu araç için olası değil: ya hiç
        yoklar ya da araç son günlerde Metrobüs'te çalışmış ve o hatlarda hiç çalışmamış. (16 Ekim 08–09: belirsiz
        kalan Metrobüs araçlarının adaylarında koridoru paylaşan AVR1, 76TM, 145T, HT18; açıkladıkları iz aynı.)"""
        mb = [l for l in res.lines if l in METROBUS_LINES]
        if not mb or max(res.scores.get(l, 0) for l in mb) < METROBUS_MIN_M:
            return False
        other = [l for l in res.lines if l not in METROBUS_LINES and (active is None or l in active)]
        if not other:
            return True
        mb_days = sum(history.get(l, 0) for l in METROBUS_LINES)
        return mb_days >= 2 and not any(history.get(l, 0) for l in other)

    def pick_metrobus(self, veh, res):
        """Grup etiketli araç: izin son ayağını açıklayan bütün Metrobüs varyantları aday; takip en iyi açıklayan
        (eşitse en uzun) durak dizili varyantla yapılır."""
        cands = [(s, -self.index.routes[ri].length, ri) for l in res.lines if l in METROBUS_LINES
                 for ri, s in res.variants.get(l, []) if self.index.routes[ri].code in self.route_stops]
        if not cands:
            return None
        best = min(c[0] for c in cands)
        veh.variants = [(self.index.routes[ri].code, s - best) for s, _, ri in sorted(cands)]
        return min(cands)[2]

    def common_ahead(self, veh, trip, pred):
        """Grup etiketli araçta tahmini, aday varyantların hepsinin ilerisinde olan istasyonlarla sınırla (ayrım
        noktasından sonrası belirsiz)."""
        _, x, y = veh.pts[-1]
        aheads = []
        for code, _ in veh.variants:
            if code == trip.code:
                continue
            route = self.index.routes[self.code_ri[code]]
            p = project_forward(route, x, y, 0.0, route.length, TOL)
            if p is None:
                continue  # araç artık bu varyantın üstünde değil: aday düştü
            aheads.append({st[0] for st in self.route_stops[code]["stops"] if st[2] > p[1] - 50})
        out = []
        for item in pred:
            if any(item[1] not in a for a in aheads):
                break
            out.append(item)
        return out

    def pick_variant(self, k, res, line):
        """İz birden çok varyantla eşit uyuyorsa: sefer eşleştirmenin bulduğu varyant (prefer), yoksa aracın son
        günlerde en çok çalıştığı varyant, sonra o saatte en çok planlı kalkışı olan varyant (2026-10-16 tekrar oynatma: rastgele seçimde tahminlerin %39'u yanlış
        varyantta)."""
        allv = res.variants.get(line) or [(res.routes.get(line), 0)]
        best = allv[0][1]
        # Sefer eşleştirmeye: izin son kısmını açıklayan bütün varyantlar ve açıklamadıkları nokta sayısı.
        self.v[k].variants = [(self.index.routes[ri].code, s - best) for ri, s in allv]
        vs = [ri for ri, s in allv if s == best]
        if len(vs) == 1:
            return vs[0]
        ev = self.ctx["evidence"].variant(k, self.now) if self.ctx.get("evidence") else None
        for want in (self.preferred.get(k), ev):  # sefer eşleştirmenin seçtiği, sonra taze hat çağrısındaki
            for ri in vs:
                if want and self.index.routes[ri].code == want:
                    return ri
        own = self.ctx.get("vehicle_codes", {}).get(k, {})
        sch = self.ctx.get("schedule")
        return max(vs, key=lambda ri: (own.get(self.index.routes[ri].code, 0),
                                       sch.count_in_hour(self.index.routes[ri].code, self.now) if sch else 0, -ri))

    # ------------------------------------------------------------ sefer
    def track_trip(self, veh, ri):
        route = self.index.routes[ri]
        if veh.trip is None or veh.trip.ri != ri:
            veh.trip = Trip(ri, route.code)
            self.stats["sefer başladı"] += 1
        trip = veh.trip
        if trip.done:
            t, x, y = veh.pts[-1]
            if project_forward(route, x, y, 0.0, TRIP_START_ZONE, TOL) is None:
                return trip
            veh.trip = trip = Trip(ri, route.code)  # aynı güzergahta yeni sefer (güzergah başına döndü)
            self.stats["sefer başladı"] += 1
        if trip.track:
            # Sefer izi zaten var: sadece yeni noktalarla uzat.
            pts = [p for p in veh.pts if p[0] > trip.last_t]
            tr = trip.track
        else:
            # İlk kez: sefer başı (güzergah başına yakın son nokta) ya da son 10 dk.
            pts = [p for p in veh.pts if p[0] >= self.now - KEEP]
            start = None
            for i in range(len(pts) - 1, -1, -1):
                p = project_forward(route, pts[i][1], pts[i][2], 0.0, TRIP_START_ZONE, TOL)
                if p is not None:
                    start = i
                    break
            if start is None:
                pts = [p for p in pts if p[0] >= self.now - FALLBACK_LOOKBACK]
            else:
                pts = pts[start:]
            tr = []
        if pts:
            trip.last_t = pts[-1][0]
        for t, x, y in pts:
            if not tr:
                p = project_forward(route, x, y, 0.0, route.length, TOL)
            else:
                t0, m0 = tr[-1]
                p = project_forward(route, x, y, m0 - 50, m0 + MAX_SPEED * max(t - t0, 1) + 300, TOL)
            if p is not None:
                tr.append((t, max(p[1], tr[-1][1]) if tr else p[1]))
        trip.track = tr
        trip.on_route = bool(tr) and tr[-1][0] >= veh.pts[-1][0]
        if tr and tr[-1][1] >= route.length - TRIP_END_ZONE:
            trip.done = True
            self.stats["sefer bitti"] += 1
        return trip

    def record_passings(self, veh, trip, line, veh_id=None):
        rs = self.route_stops.get(trip.code)
        if not rs or len(trip.track) < 2:
            return
        stops = rs["stops"]
        new = [p for p in passings(trip.track, stops) if p[0] not in trip.passed]
        for seq, code, s, t, gap in new:
            trip.passed[seq] = t
            prev = trip.passed.get(seq - 1)
            if prev is not None and t > prev:
                a = stops[seq - 1]
                self.obs.add(a[0], code, s - a[2], line, prev, t - prev, self.now, veh_id)
                self.stats["canlı segment"] += 1

    def departure(self, trip, line, pred):
        """Seferin tahmini kalkış zamanı (ilk durak): görüldüyse o an; değilse ilk görülen geçişten tablo
        süreleriyle geriye; araç ilk duraktan henüz çıkmadıysa tahmin. Bilinmiyorsa None."""
        if 0 in trip.passed:
            self.dep_source = "ilk durak görüldü"
            return trip.passed[0]
        stops = self.route_stops[trip.code]["stops"]
        if trip.passed:
            s = min(trip.passed)
            t = trip.passed[s]
            for i in range(s, 0, -1):
                a, b = stops[i - 1], stops[i]
                t -= self.obs.table.seg_time(a[0], b[0], max(b[2] - a[2], 1.0), line, t)[0]
            self.dep_source = "geriye hesap" if s > 3 else "ilk duraklarda"
            return t
        if pred and pred[0][0] == 0:
            self.dep_source = "henüz kalkmadı"
            return pred[0][2]
        return None

    # ------------------------------------------------------------ tahmin
    def predict(self, veh, trip, line):
        """[(durak sırası, durak kodu, tahmini varış)] — son konumdan ileriye."""
        rs = self.route_stops.get(trip.code)
        if not rs or not trip.track or trip.done:
            return []
        stops = rs["stops"]
        t, m = trip.track[-1]
        k = next((i for i, s in enumerate(stops) if s[2] > m), None)
        if k is None:
            return []
        out = []
        if k > 0:
            a, b = stops[k - 1], stops[k]
            full = self.obs.seg_time(a[0], b[0], max(b[2] - a[2], 1.0), line, t, self.now)
            t += full * (b[2] - m) / max(b[2] - a[2], 1.0)
        else:
            t += (stops[0][2] - m) / 5.0
        out.append((k, stops[k][0], t))
        horizon = SYNTH_HORIZON if rs.get("from") else HORIZON
        for i in range(k + 1, len(stops)):
            a, b = stops[i - 1], stops[i]
            t += self.obs.seg_time(a[0], b[0], max(b[2] - a[2], 1.0), line, t, self.now)
            if t - self.now > horizon:
                break
            out.append((i, b[0], t))
        return out

    # ------------------------------------------------------------ adım
    def step(self, fetched_utc: datetime, payload, vehicles=None):
        """Bir anlık görüntüyü işle; {kapı no: (hat, güzergah kodu, tahminler, son konumun zamanı, tahmini kalkış,
        aday varyantlar, kalkışın kaynağı, geçilen duraklar [(sıra, durak kodu, geçiş)])}."""
        self.now = fetched_utc.timestamp()
        if self.ctx.get("evidence"):
            self.ctx["evidence"].refresh(self.now)
        self.ingest(fetched_utc, payload)
        self.obs.refresh(self.now)
        out = {}
        for k, veh in self.v.items():
            if vehicles is not None and k not in vehicles:
                continue
            if not veh.pts or veh.pts[-1][0] < self.now - 600:
                continue  # 10 dk'dır yeni konum yok
            if veh.label is None and veh.matched_pt == veh.pts[-1][0] and self.now - veh.full_at < RECHECK:
                # Etiketsiz ve son eşleştirmeden beri yeni konum yok (garajda, terminalde duran): sonuç değişmez.
                self.stats["etiketsiz (yeni konum yok)"] += 1
                continue
            if (veh.label and veh.trip and not veh.trip.done and veh.trip.on_route
                    and self.now - veh.full_at < RECHECK):
                # Etiketi oturmuş, güzergahında ilerleyen araç: iz eşleştirmesi her dakika gerekmez (adım
                # süresinin %65'i). Güzergahtan çıkarsa, sefer biterse ya da RECHECK dolunca tam eşleştirme.
                ri = veh.trip.ri
                self.stats["etiketli (yeniden kullanıldı)"] += 1
            else:
                ri = self.label(k, veh)
                veh.full_at, veh.matched_pt = self.now, veh.pts[-1][0]
                self.stats["etiketli" if ri is not None else "etiketsiz"] += 1
            if ri is None:
                veh.trip = None
                veh.skip = "varyant seçilemedi" if veh.label else None
                continue
            trip = self.track_trip(veh, ri)
            group = veh.label == METROBUS
            line = self.index.routes[trip.ri].line if group else veh.label  # segment/hat hızı için gerçek varyant
            self.record_passings(veh, trip, line, k)
            pred = self.predict(veh, trip, line)
            if group and pred:
                pred = self.common_ahead(veh, trip, pred)
            veh.skip = None
            if not pred:
                veh.skip = ("durak dizisi yok" if trip.code not in self.route_stops else
                            "iz güzergaha oturmadı" if not trip.track else
                            "sefer bitti" if trip.done else "son duraktan sonra / ufuk dışı")
            if pred:
                self.dep_source = None
                stops = self.route_stops[trip.code]["stops"]
                passed = [(i, stops[i][0], t) for i, t in sorted(trip.passed.items())]
                dep = None if group else self.departure(trip, veh.label, pred)  # grup: sefer eşleştirmesi yok
                out[k] = (veh.label, trip.code, pred, trip.track[-1][0], dep, veh.variants,
                          "metrobüs koridoru" if group else self.dep_source, passed)
        return out
