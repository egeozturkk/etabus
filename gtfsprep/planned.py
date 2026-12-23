"""İETT seferlerini günlük planlı kalkışlardan (PlanlananSeferSaati) yeniden üretir.

İBB GTFS'i (Nisan 2026) arşivdeki planlı başlamalarla 15 Ekim'de %68 tutuyordu (±1 dk); planlı kalkış servisi
%94. Hatlar, duraklar ve durak dizileri İBB GTFS'inden (gtfsprep çıktısı) alınır; her planlı kalkış için o
güzergahın kalkışı en yakın İBB seferinin durak dizisi ve süreleri kalkışa kaydırılarak kopyalanır (ara
duraklarda saat yok; MOTIS ara değerle doldurur, İBB GTFS'inde de böyle).

Sefer kimliği: <güzergah kodu>_<gün tipi>_<HHMM>[_n]; canlı sefer eşleştirme aynı kimliği kurar.
`--table` verilirse ara durak saatleri segment tablosundan doldurulur (timepoint=0: tahmini).
Gün tipi I (hafta içi), C (cumartesi), P (pazar); tatillerde İETT'nin o gün çalıştırdığı tarife
(gtfsprep.service_day, ref/tarife_gunleri.csv: hafta içi tatillerin çoğu cumartesi tarifesi).

    python3 -m gtfsprep.planned --base data/gtfs/iett.gtfs.zip \\
        --planned data/vm/raw/planned_departures/2026-10-15.jsonl.gz --out data/gtfs/iett_planned.gtfs.zip
"""
import argparse
import bisect
import collections
import csv
import gzip
import io
import json
import os
import zipfile
import zlib
from datetime import date, datetime, timedelta

DAYS = {"I": "1111100", "C": "0000010", "P": "0000001"}
BASE_SERVICE_DAYS = {"0": "I", "6": "C", "7": "P"}  # İBB GTFS calendar.txt servisleri


def sec(hms):
    h, m, s = (int(x) for x in hms.split(":"))
    return h * 3600 + m * 60 + s


def hms(n):
    return f"{n // 3600:02d}:{n % 3600 // 60:02d}:{n % 60:02d}"


def load_planned(path):
    """[(güzergah kodu, gün tipi, kalkış sn)]; aynı satır birden çok kayıtta tekrar etmez."""
    out = []
    with gzip.open(path, "rt", encoding="utf-8") as f:
        try:
            for line in f:
                try:
                    r = json.loads(line)
                except ValueError:
                    break
                if not r.get("ok") or not isinstance(r.get("payload"), list):
                    continue
                for x in r["payload"]:
                    code, gt, t = x.get("SGUZERAH"), (x.get("SGUNTIPI") or "").strip(), x.get("DT")
                    if code and gt in DAYS and t:
                        h, m = t.split(":")[:2]
                        out.append((code, gt, int(h) * 3600 + int(m) * 60))
        except (EOFError, gzip.BadGzipFile, zlib.error):
            pass  # toplayıcı hâlâ ekliyor ya da ekleme ortasında öldü: son gzip üyesi yarım, tamamlanmış kayıtlar kalır
    return out


def fill_times(rows, dep_epoch, line, table, stop_info):
    """Şablonun durak dizisi için saatler: her segment, otobüsün o segmente tahmini giriş saatindeki dilimden
    (eta.segments.Table; az veride gün tipi oranı ve hat hızı). Mesafe (sadece geri düşüşte kullanılır) iki durak
    arası kuş uçuşu × 1,3."""
    t, prev, out = dep_epoch, None, []
    for stop_id, *_ in rows:
        if prev is not None:
            a, b = stop_info.get(prev), stop_info.get(stop_id)
            if a and b:
                dm = max(1.0, 1.3 * _dist(a[1], a[2], b[1], b[2]))
                t += table.seg_time(a[0], b[0], dm, line, t)[0]
        out.append(t)
        prev = stop_id
    return out


def _dist(la1, lo1, la2, lo2):
    import math
    x = math.radians(lo2 - lo1) * math.cos(math.radians((la1 + la2) / 2))
    return 6_371_000 * math.hypot(x, math.radians(la2 - la1))


def build(base, planned_path, out, start, days, table=None):
    z = zipfile.ZipFile(base)

    def rows(name):
        return list(csv.DictReader(io.TextIOWrapper(z.open(name), "utf-8-sig")))
    routes = rows("routes.txt")
    route_of = {r["route_code"]: r["route_id"] for r in routes}
    trips = rows("trips.txt")
    trip_meta = {t["trip_id"]: t for t in trips}
    # Şablon seferler: güzergah × gün tipi → [(kalkış sn, trip_id)]. Durak satırları kalkışa göre göreli bir
    # desen olarak saklanır; aynı desenli seferler tek kopyayı paylaşır (6 milyon satırı belleğe almamak için).
    with z.open("stop_times.txt") as f:
        reader = csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))
        rows_of = collections.defaultdict(list)
        cur, buf = None, []

        def flush():
            if cur is None or not buf:
                return
            buf.sort(key=lambda r: int(r["stop_sequence"]))
            if not buf[0]["departure_time"]:
                return
            d0 = sec(buf[0]["departure_time"])
            pat = tuple((r["stop_id"], r["stop_sequence"], sec(r["arrival_time"]) - d0 if r["arrival_time"] else None,
                         sec(r["departure_time"]) - d0 if r["departure_time"] else None, r.get("timepoint", ""))
                        for r in buf)
            rows_of[cur] = (d0, patterns.setdefault(pat, pat))
        patterns = {}
        for r in reader:
            if r["trip_id"] != cur:
                flush()
                cur, buf = r["trip_id"], []
            buf.append(r)
        flush()
    templates = collections.defaultdict(list)
    for tid, (d0, _) in rows_of.items():
        t = trip_meta.get(tid)
        gt = BASE_SERVICE_DAYS.get(t["service_id"]) if t else None
        if gt:
            templates[(t["route_id"], gt)].append((d0, tid))
    for v in templates.values():
        v.sort()

    planned = sorted(set(load_planned(planned_path)))
    report = collections.Counter()
    new_trips, new_st = [], []  # new_st: (trip_id, kalkış sn, şablon trip_id)
    seen = collections.Counter()
    for code, gt, dep in planned:
        rid = route_of.get(code)
        if rid is None:
            report["güzergah İBB GTFS'inde yok"] += 1
            continue
        tpl = templates.get((rid, gt)) or templates.get((rid, "I")) or next(
            (templates[(rid, g)] for g in "CP" if templates.get((rid, g))), None)
        if not tpl:
            report["şablon sefer yok"] += 1
            continue
        i = bisect.bisect_left(tpl, (dep, ""))
        cand = [tpl[j] for j in (i - 1, i) if 0 <= j < len(tpl)]
        base_dep, base_tid = min(cand, key=lambda x: abs(x[0] - dep))
        key = f"{code}_{gt}_{dep // 3600:02d}{dep % 3600 // 60:02d}"
        seen[key] += 1
        tid = key if seen[key] == 1 else f"{key}_{seen[key]}"
        meta = trip_meta[base_tid]
        new_trips.append({**meta, "trip_id": tid, "service_id": gt})
        new_st.append((tid, dep, base_tid, gt, meta["route_id"]))
        report["sefer"] += 1
    used = {t["route_id"] for t in new_trips}
    short_name = {r["route_id"]: r.get("route_short_name", "") for r in routes}
    stop_info, midnight = {}, {}
    if table is not None:
        from eta.priors import day_type
        from matching.fleet import IST
        for r in rows("stops.txt"):
            try:
                stop_info[r["stop_id"]] = (r["stop_code"], float(r["stop_lat"]), float(r["stop_lon"]))
            except ValueError:
                pass
        for gt, want in (("I", "H"), ("C", "C"), ("P", "P")):  # gün tipinin geçerli olduğu ilk tarih
            d = next(start + timedelta(days=i) for i in range(14) if day_type(start + timedelta(days=i)) == want)
            midnight[gt] = datetime(d.year, d.month, d.day, tzinfo=IST).timestamp()

    end = start + timedelta(days=days)
    cal = [{"service_id": gt, **dict(zip(["monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
                                            "sunday"], d)),
            "start_date": start.strftime("%Y%m%d"), "end_date": end.strftime("%Y%m%d")} for gt, d in DAYS.items()]
    cal_dates = []
    from .service_day import natural, service_type
    for i in range((end - start).days + 1):
        d = start + timedelta(days=i)
        st, nat = service_type(d), natural(d)
        if st != nat:
            ds = d.strftime("%Y%m%d")
            cal_dates.append({"service_id": st, "date": ds, "exception_type": "1"})
            cal_dates.append({"service_id": nat, "date": ds, "exception_type": "2"})

    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zo:
        def write(name, fields, data):
            buf = io.StringIO()
            w = csv.DictWriter(buf, fieldnames=fields, lineterminator="\n", extrasaction="ignore")
            w.writeheader()
            w.writerows(data)
            zo.writestr(name, buf.getvalue())
        for name in ("agency.txt", "stops.txt"):
            zo.writestr(name, z.read(name))
        write("routes.txt", list(routes[0].keys()), [r for r in routes if r["route_id"] in used])
        write("trips.txt", list(trips[0].keys()), new_trips)
        write("calendar.txt", ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
                               "sunday", "start_date", "end_date"], cal)
        write("calendar_dates.txt", ["service_id", "date", "exception_type"], cal_dates)
        with zo.open("stop_times.txt", "w", force_zip64=True) as raw:  # satırlar biriktirilmeden yazılır
            out_f = io.TextIOWrapper(raw, "utf-8", newline="")
            w = csv.writer(out_f, lineterminator="\n")
            w.writerow(["trip_id", "stop_id", "stop_sequence", "arrival_time", "departure_time", "timepoint"])
            for tid, dep, base_tid, gt, rid in new_st:
                rows = rows_of[base_tid][1]
                if table is not None:
                    mid = midnight[gt]
                    ts = fill_times(rows, mid + dep, short_name.get(rid, ""), table, stop_info)
                    for k, ((stop_id, seq, *_), t) in enumerate(zip(rows, ts)):
                        hh = hms(int(round(t - mid)))
                        w.writerow([tid, stop_id, seq, hh, hh, 1 if k == 0 else 0])  # ara saatler tahmini
                    continue
                for stop_id, seq, arr, dp, tp in rows:
                    w.writerow([tid, stop_id, seq, hms(dep + arr) if arr is not None else "",
                                hms(dep + dp) if dp is not None else "", tp])
            out_f.flush()
            out_f.detach()
        write("feed_info.txt", ["feed_publisher_name", "feed_publisher_url", "feed_lang", "feed_start_date",
                                "feed_end_date", "feed_version"],
              [{"feed_publisher_name": "İstMap (İETT planlı kalkışlar + İBB GTFS durak dizileri)",
                "feed_publisher_url": "https://data.ibb.gov.tr", "feed_lang": "tr",
                "feed_start_date": start.strftime("%Y%m%d"), "feed_end_date": end.strftime("%Y%m%d"),
                "feed_version": os.path.basename(planned_path)}])
    report["planlı kalkış"] = len(planned)
    report["durak deseni"] = len(patterns)
    report["hat (route)"] = len(used)
    return dict(report)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--base", default="data/gtfs/iett.gtfs.zip")
    ap.add_argument("--planned", required=True)
    ap.add_argument("--out", default="data/gtfs/iett_planned.gtfs.zip")
    ap.add_argument("--start", default=date.today().isoformat())
    ap.add_argument("--days", type=int, default=30)
    ap.add_argument("--table", help="segment tablosu (eta build-table); verilirse ara durak saatleri ölçülmüş "
                                    "sürelerle doldurulur, yoksa İBB şablonundaki gibi boş kalır")
    a = ap.parse_args()
    table = None
    if a.table:
        from eta.segments import Table
        table = Table.load(a.table)
    print(build(a.base, a.planned, a.out, date.fromisoformat(a.start), a.days, table))


if __name__ == "__main__":
    main()
