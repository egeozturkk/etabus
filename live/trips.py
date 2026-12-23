"""Sefer eşleştirme: canlı araç → GTFS seferi (trip_id) ve GTFS-RT TripUpdate.

GTFS'te İETT seferlerinin sadece ilk durak saati var. Aracın kalkışı (ilk durak geçişi ya da, sefer gözlem
öncesi başladıysa, ilk görülen geçişten tablo süreleriyle geriye hesap) o güzergahın o gün geçerli
seferlerinden kalkışı en yakın olana atanır. Bir sefere tek araç: daha yakın araç alır.
"""
import bisect
import csv
import io
import json
import os
import zipfile
from datetime import date, datetime, timedelta

from matching.fleet import IST
from realtime.gtfsrt import StopTimeUpdate, TripUpdate

MATCH_TOL = 900  # sn; planlı kalkıştan en fazla bu kadar sapma


def _sec(hms):
    h, m, s = (int(x) for x in hms.split(":"))
    return h * 3600 + m * 60 + s


class Schedule:
    """güzergah kodu → servis → [(kalkış sn, trip_id)] (gün başından; 24:00 sonrası olabilir)."""

    def __init__(self, gtfs_zip, cache_dir):
        cache = os.path.join(cache_dir, "trip_starts_" + os.path.basename(gtfs_zip).replace(".zip", ".json"))
        if os.path.exists(cache) and os.path.getmtime(cache) > os.path.getmtime(gtfs_zip):
            with open(cache) as f:
                d = json.load(f)
        else:
            d = self._build(gtfs_zip)
            with open(cache, "w") as f:
                json.dump(d, f)
        self.calendar = d["calendar"]
        self.exceptions = d.get("exceptions", {})
        self.by_code = {code: {sv: [tuple(x) for x in lst] for sv, lst in svs.items()}
                        for code, svs in d["starts"].items()}

    @staticmethod
    def _build(gtfs_zip):
        z = zipfile.ZipFile(gtfs_zip)

        def rows(name):
            return csv.DictReader(io.TextIOWrapper(z.open(name), "utf-8-sig"))
        code_of = {r["route_id"]: r["route_code"] for r in rows("routes.txt")}
        trip = {r["trip_id"]: (code_of.get(r["route_id"]), r["service_id"]) for r in rows("trips.txt")}
        first = {}
        for r in rows("stop_times.txt"):
            if r["departure_time"]:
                seq = int(r["stop_sequence"])
                if r["trip_id"] not in first or seq < first[r["trip_id"]][0]:
                    first[r["trip_id"]] = (seq, _sec(r["departure_time"]))
        starts = {}
        for tid, (_, dep) in first.items():
            code, sv = trip.get(tid, (None, None))
            if code:
                starts.setdefault(code, {}).setdefault(sv, []).append((dep, tid))
        for svs in starts.values():
            for lst in svs.values():
                lst.sort()
        cal = {r["service_id"]: r for r in rows("calendar.txt")}
        exc = {}
        if "calendar_dates.txt" in z.namelist():
            for r in rows("calendar_dates.txt"):
                exc.setdefault(r["date"], {})[r["service_id"]] = r["exception_type"]
        return {"starts": starts, "calendar": cal, "exceptions": exc}

    def active_services(self, d: date):
        day = d.strftime("%Y%m%d")
        wd = ["monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday"][d.weekday()]
        exc = self.exceptions.get(day, {})
        out = [sv for sv, c in self.calendar.items()
               if c[wd] == "1" and c["start_date"] <= day <= c["end_date"] and exc.get(sv) != "2"]
        return out + [sv for sv, e in exc.items() if e == "1" and sv not in out]

    def candidates(self, code, t):
        """[(planlı kalkış epoch, trip_id, servis tarihi)] — t'ye MATCH_TOL içinde, bugün ve dünün servisinden."""
        out = []
        lt = datetime.fromtimestamp(t, IST)
        for d in (lt.date(), lt.date() - timedelta(days=1)):
            midnight = datetime(d.year, d.month, d.day, tzinfo=IST).timestamp()
            for sv in self.active_services(d):
                lst = self.by_code.get(code, {}).get(sv, [])
                i = bisect.bisect_left(lst, (t - midnight - MATCH_TOL, ""))
                while i < len(lst) and lst[i][0] <= t - midnight + MATCH_TOL:
                    out.append((midnight + lst[i][0], lst[i][1], d.strftime("%Y%m%d")))
                    i += 1
        return out

    def between(self, code, t_from, t_to):
        """[(planlı kalkış epoch, trip_id, servis tarihi)] t_from ≤ planlı ≤ t_to (bugün ve dünün servisi)."""
        out = []
        for d in {datetime.fromtimestamp(t_from, IST).date(), datetime.fromtimestamp(t_to, IST).date()} | \
                {datetime.fromtimestamp(t_from, IST).date() - timedelta(days=1)}:
            midnight = datetime(d.year, d.month, d.day, tzinfo=IST).timestamp()
            for sv in self.active_services(d):
                lst = self.by_code.get(code, {}).get(sv, [])
                i = bisect.bisect_left(lst, (t_from - midnight, ""))
                while i < len(lst) and lst[i][0] <= t_to - midnight:
                    out.append((midnight + lst[i][0], lst[i][1], d.strftime("%Y%m%d")))
                    i += 1
        return sorted(out)


def norm_code(code):
    """Arşivdeki güzergah kodlarında bazen kısmi sefer eki var: '41C_G_D0( 9 - 54 )' → '41C_G_D0'."""
    return code.split("(")[0].strip()


def same_trip(code_a, planned_a, code_b, planned_b, tol=120):
    """Aynı sefer mi? Arşiv ve planlı kalkış servisi aynı sefere bazen farklı varyant kodu veriyor
    (131T: arşivde 131T_D_D6327, planlıda 131T_D_D0, sayılar birebir aynı). Aynı hat, aynı yön (G/D) ve planlı
    kalkışı tol içinde olan sefer aynı sayılır."""
    if planned_a is None or planned_b is None or abs(planned_a - planned_b) > tol:
        return False
    a, b = norm_code(code_a).split("_"), norm_code(code_b).split("_")
    return a[:2] == b[:2]


OTHER_VARIANT_COST = 120  # sn; motorun seçmediği varyanta geçmenin bedeli
PER_POINT_COST = 30  # sn; varyantın izde açıklamadığı her nokta için


def assign(schedule, vehicles):
    """vehicles: {kapı no: (seçilen güzergah kodu, [(varyant kodu, açıklamadığı nokta)], tahmini kalkış epoch)} →
    {kapı no: (trip_id, servis tarihi, planlı kalkış, güzergah kodu)}.

    İzin son kısmını açıklayan bütün varyantların planlı seferlerine bakılır: seçilen varyantın 15 dk içinde
    seferi yoksa varyant büyük ihtimalle yanlıştır (15 Ekim 08–09: eşleşmeyen araçların %91'inde arşivdeki
    güzergah farklıydı, çoğu aynı hattın başka varyantı). En yakın eşleşmeler önce; bir sefer ve bir araç tek
    kez kullanılır."""
    pairs = []
    for k, (code, variants, dep) in vehicles.items():
        extra = dict(variants)
        for c in dict.fromkeys([code, *extra]):
            cost = 0 if c == code else OTHER_VARIANT_COST + PER_POINT_COST * extra.get(c, 0)
            for planned, tid, sd in schedule.candidates(c, dep):
                pairs.append((abs(planned - dep) + cost, k, tid, sd, planned, c))
    pairs.sort()
    used_trip, out = set(), {}
    for _, k, tid, sd, planned, c in pairs:
        if k in out or tid in used_trip:
            continue
        out[k] = (tid, sd, planned, c, match_info(schedule, c, planned, vehicles[k][2]))
        used_trip.add(tid)
    return out


def match_info(schedule, code, planned, dep):
    """Eşleşmenin belirsizliği: en yakın planlı kalkışla fark (d1), aynı güzergahta bir sonraki en yakın planlı
    kalkışla fark (d2) ve seçilen seferin komşularına uzaklığı (sefer aralığı)."""
    cands = sorted(p for p, _, _ in schedule.candidates(code, dep))
    others = [p for p in cands if p != planned]
    d2 = min((abs(p - dep) for p in others), default=MATCH_TOL * 2)
    gaps = [abs(p - planned) for p in others]
    return {"d1": abs(planned - dep), "d2": d2, "headway": min(gaps, default=MATCH_TOL * 2)}


class BlockConfirm:
    """Araç bloğuyla sefer doğrulama. Aracın bugün son yayınlanan seferi A ise referans günün bloğunda A'dan sonra
    gelen B beklenir (live.departures.blocks). 1–2 Kasım kayıtları, gerçekten yeni sefere geçmiş araç×anlar (arşivle):
    - blok = şimdiki eşleşme: yayınlananlarda %99,5, "fark > 3 dk" diye yayınlanmayanlarda %94,3 (6,6 bin), diğer
      nedenlerle yayınlanmayanlarda %98,3 doğru sefer → yayın engelleri (fark, sefer aralığı, varyant) kalkar;
    - blok başka bir sefer gösteriyor (aynı hat-yön, kalkış B'nin planlısından en fazla 2 dk erken, 30 dk geç):
      yayınlananlarda şimdiki eşleşme ancak %48,6 doğru → yayın durur.
    Doğrulama sefer boyunca sürer (aynı trip_id)."""
    EARLY, LATE = 120, 1800  # sn; çelişki için kalkışın B'nin planlısına göre penceresi

    def __init__(self, next_of):
        """next_of(güzergah, planlı epoch) → (sıradaki güzergah, planlı epoch) ya da None."""
        self.next_of = next_of
        self.last = {}  # kapı no → (güzergah, planlı) son yayınlanan sefer
        self.ok = {}  # kapı no → blokla doğrulanmış trip_id

    def judge(self, k, match, dep, chosen_code):
        """→ "agree" | "conflict" | None (blok bilgisi yok ya da araç hâlâ aynı seferde)."""
        tid, _, planned, code = match[:4]
        if self.ok.get(k) == tid:
            return "agree"
        prev = self.last.get(k)
        if not prev or same_trip(prev[0], prev[1], code, planned):
            return None
        b = self.next_of(*prev)
        if not b:
            return None
        if same_trip(b[0], b[1], code, planned):
            self.ok[k] = tid
            return "agree"
        if dep is not None and -self.EARLY <= dep - b[1] <= self.LATE and \
                norm_code(b[0]).split("_")[:2] == norm_code(chosen_code).split("_")[:2]:
            return "conflict"
        return None

    def published(self, k, match):
        self.last[k] = (match[3], match[2])


MAX_PUBLISH_DIFF = 180  # sn; planlı kalkışla tahmini kalkış farkı bundan büyükse yayınlanmaz
HEADWAY_SHARE = 1 / 3  # fark, sefer aralığının bu kadarından küçük olmalı (sık seferli hatlarda ayırt edilemez)
VARIANT_CHANGE_DIFF = 60  # sn; eşleşme motorun seçmediği varyanta geçtiyse daha sıkı fark


def publishable(match, dep, source, chosen_code=None):
    """Eşleşme GTFS-RT'ye yazılacak kadar güvenilir mi? Yanlış sefere tahmin yazmak (MOTIS'te başka bir seferin
    saatini kaydırmak) hiç yazmamaktan zararlı.

    15–16 Ekim tekrar oynatmaları (bütün filo, arşivle etiketli 118 bin eşleşme):
    - kalkış geriye hesapla bulunduysa %50–67 yanlış → yayınlanmaz;
    - sefer aralığı <5 dk iken %37–61 yanlış → fark aralığın üçte birinden küçük olmalı;
    - varyant değiştiyse %23 yanlış (aynıysa %6–11) → fark < 1 dk.
    Bu kurallarla yanlış yayın 6.126 → 4.276 ve 4.089 → 2.497; doğru yayın ~%6 azalıyor.
    """
    return reject_reason(match, dep, source, chosen_code) is None


def reject_reason(match, dep, source, chosen_code=None):
    """Yayınlanmama nedeni (yayınlanabilirse None)."""
    diff = abs(match[2] - dep)
    if source in ("geriye hesap", "henüz kalkmadı"):
        return source
    if diff > MAX_PUBLISH_DIFF:
        return "fark > 3 dk"
    info = match[4] if len(match) > 4 else None
    if info and diff > info["headway"] * HEADWAY_SHARE:
        return "fark > sefer aralığı/3"
    if chosen_code is not None and match[3] != chosen_code and diff >= VARIANT_CHANGE_DIFF:
        return "varyant değişti"
    return None


def trip_update(tid, service_date, route_stops_entry, preds, now, same_variant=True):
    """preds: [(liste sırası, durak kodu, tahmini zaman)] → TripUpdate (GTFS stop_id ve stop_sequence ile).

    Eşleşen sefer aracın kendi varyantıysa GTFS sırası doğrudan durak kaydından alınır. Başka varyantsa durak
    kodu, bir önceki eşlenen duraktan sonraki ilk yerde aranır: GTFS'te gidiş-dönüşü tek seferde birleştiren
    halkalarda aynı durak iki kez geçer, "ilk geçtiği yer" tahmini yanlış yarıya oturtur (14ES, 2026-10-16)."""
    stops = route_stops_entry["stops"]
    where = {}
    for j, st in enumerate(stops):
        where.setdefault(st[0], []).append(j)
    stus = []
    last = -1
    for i, code, t in preds:
        if same_variant:
            j = i
        else:
            j = next((x for x in where.get(code, []) if x > last), None)
        if j is None or j <= last or j >= len(stops):
            continue
        last = j
        st = stops[j]
        stus.append(StopTimeUpdate(stop_sequence=st[5], stop_id=st[4], arrival_time=int(t), departure_time=int(t)))
    return TripUpdate(trip_id=tid, start_date=service_date, timestamp=int(now), stop_time_updates=stus)
