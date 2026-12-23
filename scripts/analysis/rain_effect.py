"""Yağmurun sefer süresine etkisi: 8 haftalık arşiv + Open-Meteo saatlik yağış (İstanbul merkezi).

Her tamamlanan sefer için oran = süre / aynı güzergah × gün tipi × saat medyanı. Oranlar, seferin
planlı başlangıç saatindeki yağışa göre gruplanır.
"""
import collections
import json
import re
import statistics
import sys
from datetime import datetime, timedelta, timezone

sys.path.insert(0, ".")
from matching.history import archive_path, load_archive_day  # noqa: E402

IST = timezone(timedelta(hours=3))
MS = re.compile(r"/Date\((-?\d+)\)/")


def ts(v):
    m = MS.match(v or "")
    return int(m.group(1)) / 1000 if m else None


w = json.load(open(sys.argv[1] if len(sys.argv) > 1 else "data/weather/istanbul_2026-08-18_2026-10-12.json"))
rain = dict(zip(w["hourly"]["time"], w["hourly"]["precipitation"]))  # "YYYY-MM-DDTHH:00" yerel

trips = []
d0 = datetime(2026, 8, 18)
for i in range(56):
    d = (d0 + timedelta(days=i)).strftime("%Y%m%d")
    p = archive_path(["data/archive"], d)
    if not p:
        continue
    wd = (d0 + timedelta(days=i)).weekday()
    dtype = "hi" if wd < 5 else ("cmt" if wd == 5 else "paz")
    for r in load_archive_day(p):
        if r.get("SGOREVDURUM") != "T":
            continue
        a, b, pl = ts(r.get("DTBASLAMAZAMANI")), ts(r.get("DTBITISZAMANI")), ts(r.get("DTPLANLANANBASLANGICZAMANI"))
        if not (a and b and pl):
            continue
        dur = (b - a) / 60
        if not 5 <= dur <= 240:
            continue
        t = datetime.fromtimestamp(pl, IST)
        trips.append(((r["SGUZERGAHKODU"], dtype, t.hour), dur, rain.get(t.strftime("%Y-%m-%dT%H:00")), t.hour, dtype,
                      t.isocalendar().week))

groups = collections.defaultdict(list)
for k, dur, *_ in trips:
    groups[k].append(dur)
med = {k: statistics.median(v) for k, v in groups.items() if len(v) >= 5}


def band(mm):
    if mm is None:
        return None
    return "kuru" if mm == 0 else "hafif (<1 mm)" if mm < 1 else "orta (1–2 mm)" if mm < 2 else "kuvvetli (≥2 mm)"


res = collections.defaultdict(list)
for k, dur, mm, h, dtype, week in trips:
    if k not in med or band(mm) is None:
        continue
    peak = "hafta içi zirve (07–10, 16–20)" if dtype == "hi" and (7 <= h < 10 or 16 <= h < 20) else "diğer saatler"
    res[(peak, band(mm))].append(dur / med[k])

print(f"{len(trips)} sefer; oran = süre / güzergah×gün tipi×saat medyanı\n")
for peak in ("hafta içi zirve (07–10, 16–20)", "diğer saatler"):
    print(peak)
    for b in ("kuru", "hafif (<1 mm)", "orta (1–2 mm)", "kuvvetli (≥2 mm)"):
        v = sorted(res.get((peak, b), []))
        if v:
            print(f"  {b:18} {len(v):7} sefer  oran medyan {statistics.median(v):.2f}  "
                  f"p90 {v[int(.9 * (len(v) - 1))]:.2f}")


# Mevsim/okul karıştırıcısı: yağışlı günler Eylül sonunda, okul trafiği de o dönemde.
# Her haftanın zirve seferlerini kendi haftasının kuru seferleriyle kıyasla.
print("\nhafta içi zirve, haftaya göre (kuru / yağışlı ≥1 mm oran medyanı):")
wk = collections.defaultdict(lambda: collections.defaultdict(list))
for k, dur, mm, h, dtype, week in trips:
    if k in med and mm is not None and dtype == "hi" and (7 <= h < 10 or 16 <= h < 20):
        wk[week]["kuru" if mm == 0 else ("yağış" if mm >= 1 else "hafif")].append(dur / med[k])
within = []
for week in sorted(wk):
    d, r = wk[week]["kuru"], wk[week]["yağış"]
    line = f"  hafta {week}: kuru {statistics.median(d):.2f} ({len(d)})"
    if len(r) > 200:
        line += f"  yağış {statistics.median(r):.2f} ({len(r)})  fark {statistics.median(r) / statistics.median(d) - 1:+.0%}"
        within.append(statistics.median(r) / statistics.median(d))
    print(line)
if within:
    print(f"aynı hafta içi kıyasta yağış etkisi: {[f'{x - 1:+.0%}' for x in within]}")
