"""Öğrenilmiş tarife ne kadar tutar? 8 haftalık arşivde sefer süresi ve kalkış gecikmesi: 18 Ağu–5 Eki ile öğren, 6–12 Eki ile ölç."""
import sys, collections, statistics, re
from datetime import datetime, timedelta, timezone
sys.path.insert(0, '.')
from matching.history import archive_path, load_archive_day
IST = timezone(timedelta(hours=3)); MS = re.compile(r"/Date\((-?\d+)\)/")
def ts(v):
    m = MS.match(v or ""); return int(m.group(1)) / 1000 if m else None
d0 = datetime(2026, 8, 18)
train = collections.defaultdict(list); dep_train = collections.defaultdict(list); test = []
for i in range(57):
    d = (d0 + timedelta(days=i)).strftime("%Y%m%d"); p = archive_path(["data/archive"], d)
    if not p: continue
    dt_ = datetime.strptime(d, "%Y%m%d"); wd = dt_.weekday(); dtype = "hi" if wd < 5 else ("cmt" if wd == 5 else "paz")
    is_test = d >= "20261006"
    for r in load_archive_day(p):
        if r.get("SGOREVDURUM") != "T": continue
        a, b, pl = ts(r.get("DTBASLAMAZAMANI")), ts(r.get("DTBITISZAMANI")), ts(r.get("DTPLANLANANBASLANGICZAMANI"))
        if not (a and b and pl): continue
        dur = (b - a) / 60; delay = (a - pl) / 60
        if not (5 <= dur <= 240) or abs(delay) > 120: continue
        h = datetime.fromtimestamp(pl, IST).hour
        key = (r["SGUZERGAHKODU"], dtype, h)
        if is_test: test.append((key, dur, delay, h))
        else: train[key].append(dur); dep_train[key].append(delay)
med = {k: statistics.median(v) for k, v in train.items() if len(v) >= 3}
dmed = {k: statistics.median(v) for k, v in dep_train.items() if len(v) >= 3}
byh = collections.defaultdict(lambda: collections.defaultdict(list))
for key, dur, delay, h in test:
    if key not in med: continue
    band = "05-07" if h < 7 else "07-10" if h < 10 else "10-16" if h < 16 else "16-20" if h < 20 else "20+"
    byh[band]["dur_err"].append(abs(dur - med[key]))
    byh[band]["dur_rel"].append(abs(dur - med[key]) / med[key])
    byh[band]["delay"].append(delay)
    byh[band]["delay_err_learned"].append(abs(delay - dmed.get(key, 0)))
    byh[band]["dur"].append(dur)
def q(v, p): v = sorted(v); return v[int(p * (len(v) - 1))]
print("test: 6–12 Ekim tamamlanan seferler; öğrenme: 18 Ağu – 5 Eki, aynı güzergah × gün tipi × saat medyanı\n")
print(f"{'saat':6} {'sefer':>7} {'süre medyan':>11} | {'süre hatası medyan':>18} {'p90':>5} {'göreli medyan':>13} | {'kalkış gecikmesi medyan':>23} {'p90':>5} | {'öğrenilmiş gecikmeyle hata medyan':>33} {'p90':>5}")
for band in ("05-07", "07-10", "10-16", "16-20", "20+"):
    v = byh[band]
    print(f"{band:6} {len(v['dur']):7} {statistics.median(v['dur']):9.0f}dk | {statistics.median(v['dur_err']):16.1f}dk {q(v['dur_err'],.9):5.1f} {100*statistics.median(v['dur_rel']):12.0f}% | "
          f"{statistics.median(v['delay']):21.1f}dk {q(v['delay'],.9):5.1f} | {statistics.median(v['delay_err_learned']):31.1f}dk {q(v['delay_err_learned'],.9):5.1f}")
