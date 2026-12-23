"""İBB trafik indeksi ile otobüs sefer süresi ilişkisi.

Her tamamlanan sefer: oran = süre / aynı güzergah × gün tipi × saat medyanı (rain_effect.py ile aynı).
Saat başına seferlerin medyan oranı, o saatin trafik indeksiyle kıyaslanır. Günlük döngünün kendisi
(zirve saatinde hem indeks hem süre yüksek) ilişkiyi şişirmesin diye ayrıca "aynı haftagünü × saatin
olağan indeksinden sapma" ile "olağan süreden sapma" karşılaştırılır.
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
start = datetime.strptime(sys.argv[1] if len(sys.argv) > 1 else "20260818", "%Y%m%d")
ndays = int(sys.argv[2]) if len(sys.argv) > 2 else 56


def ts(v):
    m = MS.match(v or "")
    return int(m.group(1)) / 1000 if m else None


ti = {r["TrafficIndexDate"][:13]: r["TrafficIndex"] for r in json.load(open("data/traffic/ti_400_H.json"))}

trips = []
for i in range(ndays):
    d = start + timedelta(days=i)
    p = archive_path(["data/archive"], d.strftime("%Y%m%d"))
    if not p:
        continue
    dtype = "hi" if d.weekday() < 5 else ("cmt" if d.weekday() == 5 else "paz")
    for r in load_archive_day(p):
        if r.get("SGOREVDURUM") != "T":
            continue
        a, b = ts(r.get("DTBASLAMAZAMANI")), ts(r.get("DTBITISZAMANI"))
        if not (a and b) or not 5 <= (b - a) / 60 <= 240:
            continue
        t = datetime.fromtimestamp(a, IST)
        trips.append(((r["SGUZERGAHKODU"], dtype, t.hour), (b - a) / 60, t.strftime("%Y-%m-%dT%H"), t.weekday(), t.hour))

g = collections.defaultdict(list)
for k, dur, *_ in trips:
    g[k].append(dur)
med = {k: statistics.median(v) for k, v in g.items() if len(v) >= 5}

hourly = collections.defaultdict(list)
for k, dur, hkey, wd, h in trips:
    if k in med and hkey in ti:
        hourly[(hkey, wd, h)].append(dur / med[k])
rows = [(hkey, wd, h, ti[hkey], statistics.median(v)) for (hkey, wd, h), v in hourly.items() if len(v) >= 100]


def corr(x, y):
    mx, my = statistics.mean(x), statistics.mean(y)
    sx = sum((a - mx) ** 2 for a in x) ** .5
    sy = sum((b - my) ** 2 for b in y) ** .5
    return sum((a - mx) * (b - my) for a, b in zip(x, y)) / (sx * sy)


print(f"{len(trips)} sefer, {len(rows)} saat (≥100 sefer)")
print(f"ham korelasyon (indeks ↔ saatlik medyan süre oranı): {corr([r[3] for r in rows], [r[4] for r in rows]):.2f}")

# Olağandan sapma: aynı haftagünü × saat ortalamasından fark
base_ti = collections.defaultdict(list)
base_r = collections.defaultdict(list)
for _, wd, h, x, y in rows:
    base_ti[(wd, h)].append(x)
    base_r[(wd, h)].append(y)
dx = [x - statistics.mean(base_ti[(wd, h)]) for _, wd, h, x, y in rows if len(base_ti[(wd, h)]) >= 3]
dy = [y - statistics.mean(base_r[(wd, h)]) for _, wd, h, x, y in rows if len(base_ti[(wd, h)]) >= 3]
print(f"sapma korelasyonu (indeksin olağandan sapması ↔ sürenin olağandan sapması): {corr(dx, dy):.2f}")

# Kaba etki: indeks sapması gruplarına göre süre sapması
print("\nindeks olağandan ... puan saparken sefer süresi olağandan:")
bins = collections.defaultdict(list)
for x, y in zip(dx, dy):
    b = "≤-10" if x <= -10 else "-10..-3" if x < -3 else "-3..+3" if x <= 3 else "+3..+10" if x < 10 else "≥+10"
    bins[b].append(y)
for b in ("≤-10", "-10..-3", "-3..+3", "+3..+10", "≥+10"):
    if bins[b]:
        print(f"  {b:8} {len(bins[b]):5} saat  süre {statistics.median(bins[b]) * 100:+.1f}%")
