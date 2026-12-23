"""ETA belirsizlik aralığı: geçmiş tahminlerin hatalarından kuantil tablosu.

Hata = gerçek varış − tahmin edilen varış. Gruplar: gösterilen kalan süre (tahmin anında kullanıcıya söylenen,
gerçek ufuk değil) × saat dilimi. Tablo p10/p50/p90 düzeltmesi verir; aralık [tahmin + p10, tahmin + p90]
nominal %80'dir, gerçek kapsama ayrı ölçülür (`check`). Az gözlemde saat dilimi atlanır.

Kaynaklar: `live replay --resid-dump` (geçmiş günler) ya da canlı öz-ölçüm kaydı + o günün durak geçişleri.
"""
import bisect
import collections
import csv
import gzip
import os
import pickle
import statistics
from datetime import datetime

from matching.fleet import IST

from .priors import day_type

BUCKETS = [0, 2, 5, 10, 15, 20, 30, 45, 60, 90]  # dk, gösterilen kalan süre
MIN_N = 200


def bucket(shown_s):
    m = shown_s / 60
    i = bisect.bisect_right(BUCKETS, m) - 1
    return BUCKETS[max(0, min(i, len(BUCKETS) - 2))]


def period(now):
    lt = datetime.fromtimestamp(now, IST)
    h, weekday = lt.hour, day_type(lt.date()) == "H"
    if weekday and (7 <= h < 10 or 17 <= h < 20):
        return "zirve"
    if 10 <= h < 20:
        return "gündüz"
    if 20 <= h < 24:
        return "akşam"
    return "gece"


def quantiles(v):
    q = statistics.quantiles(v, n=10)
    return int(q[0]), int(statistics.median(v)), int(q[8])


def build(rows):
    """rows: [(tahmin anı, gösterilen sn, hata sn)] → tablo"""
    by = collections.defaultdict(list)
    for now, shown, resid in rows:
        b = bucket(shown)
        by[(period(now), b)].append(resid)
        by[("*", b)].append(resid)
    return {k: quantiles(v) for k, v in by.items() if len(v) >= MIN_N}


def offsets(table, shown, now):
    """(p10, p50, p90) sn ya da None"""
    b = bucket(shown)
    return table.get((period(now), b)) or table.get(("*", b))


def check(table, rows, use_median=False):
    """Kapsama ve genişlik, gösterilen kalan süre kovasına göre."""
    c = collections.defaultdict(lambda: [0, 0, [], [], []])
    for now, shown, resid in rows:
        q = offsets(table, shown, now)
        if not q:
            continue
        x = c[bucket(shown)]
        x[0] += 1
        x[1] += q[0] <= resid <= q[2]
        x[2].append(q[2] - q[0])
        x[3].append(abs(resid))
        x[4].append(abs(resid - q[1]))
    out = []
    for b in BUCKETS[:-1]:
        if b in c:
            n, inside, width, e0, e1 = c[b]
            out.append((b, n, inside / n, statistics.median(width), statistics.mean(e0), statistics.mean(e1)))
    return out


def load_resid_csv(path):
    with open(path) as f:
        return [(int(r["now"]), int(r["shown"]), int(r["resid"])) for r in csv.DictReader(f)]


def resid_from_live_log(preds_path, passings_path):
    """Canlı öz-ölçüm kaydından (live_log/<gün>_preds) hatalar."""
    from live.replay import truth
    tr = truth(passings_path)
    rows = []
    with gzip.open(preds_path, "rt", newline="") as f:
        for r in csv.DictReader(f):
            now, t = int(r["now"]), int(r["t"])
            lst = tr.get((r["vehicle"], r["stop"]))
            if not lst:
                continue
            i = bisect.bisect_left(lst, (now - 60,))
            if i >= len(lst) or lst[i][0] > now + 7200:
                continue
            rows.append((now, t - now, lst[i][0] - t))
    return rows


def save(table, path):
    tmp = path + ".tmp"  # canlı servis açılışta yüklüyor; yarım pickle açılışı düşürür
    try:
        with open(tmp, "wb") as f:
            pickle.dump(table, f)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def load(path):
    with open(path, "rb") as f:
        return pickle.load(f)
