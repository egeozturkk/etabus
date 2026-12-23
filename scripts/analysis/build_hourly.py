"""Görev arşivinden ara tablolar: saatlik sefer süresi oranı (bölge bazında) ve günlük sayımlar.

Oran = sefer süresi / aynı güzergah × gün tipi × saatin yıllık medyanı. Saat × bölge için log-oranların
ortalaması saklanır (geometrik ortalama; aykırı oranlar 0,33–3 aralığına kırpılır).
Bölge: güzergah geometrisinin ağırlık merkezine en yakın ERA5 ızgara noktası (scripts/era5_download.py).

    python3 scripts/analysis/build_hourly.py --start 2025-10-13 --end 2026-10-13
Çıktı: data/derived/hourly_ratio.csv, data/derived/daily_counts.csv
"""
import argparse
import collections
import csv
import math
import os
import re
import statistics
import sys
from array import array
from concurrent.futures import ProcessPoolExecutor
from datetime import date, datetime, timedelta, timezone

sys.path.insert(0, ".")
from matching.geo import to_xy  # noqa: E402
from matching.history import archive_path, load_archive_day  # noqa: E402
from matching.routes import load_routes  # noqa: E402

IST = timezone(timedelta(hours=3))
MS = re.compile(r"/Date\((-?\d+)\)/")
ERA5 = {"merkez": (41.00, 29.00), "bati": (41.00, 28.75), "beylikduzu": (41.00, 28.50),
        "kuzey": (41.25, 29.00), "dogu": (41.00, 29.25)}


def ts(v):
    m = MS.match(v or "")
    return int(m.group(1)) / 1000 if m else None


def parse_day(d: str):
    """Tek günün tamamlanan seferleri ve sayımları (ayrı süreçte çalışır)."""
    p = archive_path(["data/archive", "data/archive_tasks"], d)
    rows = load_archive_day(p) if p else []
    trips = []
    cnt = collections.Counter()
    vehicles, lines = set(), set()
    for r in rows:
        st = r.get("SGOREVDURUM")
        cnt[st] += 1
        if r.get("SKAPINUMARA"):
            vehicles.add(r["SKAPINUMARA"])
        lines.add(r.get("SHATKODU"))
        if st != "T":
            continue
        a, b, pl = ts(r.get("DTBASLAMAZAMANI")), ts(r.get("DTBITISZAMANI")), ts(r.get("DTPLANLANANBASLANGICZAMANI"))
        if not (a and b and pl):
            continue
        dur = (b - a) / 60
        if 5 <= dur <= 240:
            trips.append((r["SGUZERGAHKODU"], datetime.fromtimestamp(pl, IST).hour, dur,
                          datetime.fromtimestamp(a, IST).hour))
    return d, trips, {"gorev": len(rows), "T": cnt["T"], "I": cnt["I"], "YK": cnt["YK"], "B": cnt["B"],
                      "arac": len(vehicles), "hat": len(lines)}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--start", default="2025-10-13")
    ap.add_argument("--end", default="2026-10-13")
    ap.add_argument("--out", default="data/derived")
    a = ap.parse_args()
    d0, d1 = date.fromisoformat(a.start), date.fromisoformat(a.end)
    days = [(d0 + timedelta(days=i)).strftime("%Y%m%d") for i in range((d1 - d0).days + 1)]

    # Güzergah → bölge
    idx = load_routes("data/static/iett_hat_guzergahlari.geojson", "data/derived", tol=60.0)
    era_xy = {k: to_xy(lon, lat) for k, (lat, lon) in ERA5.items()}
    region = {}
    for r in idx.routes:
        cx = sum(x for x, _ in r.pts) / len(r.pts)
        cy = sum(y for _, y in r.pts) / len(r.pts)
        region[r.code] = min(era_xy, key=lambda k: (era_xy[k][0] - cx) ** 2 + (era_xy[k][1] - cy) ** 2)

    # Paralel okuma; seferler sıkıştırılmış dizilerde
    route_ids, key_ids = {}, {}
    k_arr, dur_arr, dh_arr = array("i"), array("f"), array("i")
    dayhours, daily = [], {}
    with ProcessPoolExecutor() as ex:
        for d, trips, counts in ex.map(parse_day, days, chunksize=4):
            daily[d] = counts
            wd = date(int(d[:4]), int(d[4:6]), int(d[6:])).weekday()
            dtype = "hi" if wd < 5 else ("cmt" if wd == 5 else "paz")
            for code, plan_h, dur, start_h in trips:
                key = key_ids.setdefault((code, dtype, plan_h), len(key_ids))
                dh = (d, start_h, region.get(code, "bilinmiyor"))
                k_arr.append(key)
                dur_arr.append(dur)
                dh_arr.append(_intern(dh, dayhours))
            print(f"  {d}: {len(trips)} sefer", end="\r", flush=True)
    print(f"\n{len(dur_arr)} sefer, {len(key_ids)} güzergah×gün tipi×saat anahtarı")

    by_key = collections.defaultdict(lambda: array("f"))
    for k, v in zip(k_arr, dur_arr):
        by_key[k].append(v)
    med = {k: statistics.median(v) for k, v in by_key.items() if len(v) >= 8}
    del by_key

    agg = collections.defaultdict(lambda: [0, 0.0])
    for k, v, dh in zip(k_arr, dur_arr, dh_arr):
        m = med.get(k)
        if not m:
            continue
        lr = math.log(min(3.0, max(1 / 3, v / m)))
        for key in (dayhours[dh], dayhours[dh][:2] + ("sehir",)):
            agg[key][0] += 1
            agg[key][1] += lr

    os.makedirs(a.out, exist_ok=True)
    with open(os.path.join(a.out, "hourly_ratio.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "hour", "region", "n", "mean_log_ratio"])
        for (d, h, reg), (n, s) in sorted(agg.items()):
            w.writerow([d, h, reg, n, round(s / n, 5)])
    with open(os.path.join(a.out, "daily_counts.csv"), "w", newline="") as f:
        w = csv.writer(f)
        w.writerow(["date", "weekday", "gorev", "T", "I", "YK", "B", "arac", "hat"])
        for d in days:
            c = daily[d]
            w.writerow([d, date(int(d[:4]), int(d[4:6]), int(d[6:])).weekday(), c["gorev"], c["T"], c["I"],
                        c["YK"], c["B"], c["arac"], c["hat"]])
    print(f"yazıldı: {len(agg)} saat×bölge satırı, {len(days)} gün")


_index = {}


def _intern(key, store):
    i = _index.get(key)
    if i is None:
        i = _index[key] = len(store)
        store.append(key)
    return i


if __name__ == "__main__":
    main()
