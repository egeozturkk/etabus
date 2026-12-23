"""ETA Seviye 3 (ilk sürüm): canlı tahminlerin ölçülmüş hatasından çarpımsal düzeltme.

Seviye 2'nin hatası ufka ve günün saatine göre tekrar eden bir yön taşıyor. Düzeltme oranı = medyan(gerçek kalan
süre / gösterilen kalan süre), gruplar: gösterilen ufuk kovası × saat × gün tipi, az gözlemde ufuk kovasının
genel değerine büzülür. Kova merkezleri arasında doğrusal geçiş (kova sınırında durak sırası bozulmasın);
5 dk'dan kısa ufka dokunulmaz.

17–21 Ekim canlı kaydı, gün dışarıda bırakma (19/20/21 test): 10–20 dk 2,25/2,18/2,22 → 2,13/2,08/2,13 dk,
20–40 dk 3,88/3,78/3,73 → 3,53/3,51/3,50, 40–60 dk 6,03/5,97/5,86 → 5,40/5,46/5,49; 0–5 dk değişmedi. Hattı da
gruba katmak az veride kötüleştirdi.

Kaynak: yayıncının öz-ölçüm kaydı (live_log/<gün>_preds; düzeltilmemiş tahmin `t_raw` sütununda) + o günün durak
geçişleri. Gece işi her gece son günlerden yeniden kurar.
"""
import bisect
import collections
import os
import pickle
import statistics
from datetime import datetime

from matching.fleet import IST

from .priors import day_type

EDGES = [0, 5, 10, 20, 40, 60, 90]  # dk; gösterilen kalan süre kovaları
MIN_SHOWN = 300  # sn
SHRINK = 30  # gözlem; grup oranı ufuk kovasının genel oranına bu ağırlıkla büzülür
MIN_N = 20
CLAMP = (0.7, 1.4)


def _bucket(shown):
    m = shown / 60
    return max(0, min(bisect.bisect_right(EDGES, m) - 1, len(EDGES) - 2))


def _centers():
    return [(EDGES[i] + EDGES[i + 1]) / 2 * 60 for i in range(len(EDGES) - 1)]


def _group(now):
    lt = datetime.fromtimestamp(now, IST)
    return lt.hour, day_type(lt.date())


def build(rows):
    """rows: [(tahmin anı, gösterilen kalan sn, gerçek kalan sn)] → tablo"""
    g = collections.defaultdict(list)
    for now, shown, actual in rows:
        if shown < 30:
            continue
        b = _bucket(shown)
        r = actual / shown
        g[(b,)].append(r)
        g[(b, *_group(now))].append(r)
    return {k: (statistics.median(v), len(v)) for k, v in g.items() if len(v) >= MIN_N}


def _ratio(table, b, hour, dt):
    m0 = table.get((b,), (1.0, 0))[0]
    m, n = table.get((b, hour, dt), (m0, 0))
    return (n * m + SHRINK * m0) / (n + SHRINK)


def factor(table, shown, now):
    """Gösterilen kalan süreye uygulanacak oran (kova merkezleri arasında doğrusal)."""
    if not table or shown < MIN_SHOWN:
        return 1.0
    hour, dt = _group(now)
    c = _centers()
    if shown <= c[0]:
        f = _ratio(table, 0, hour, dt)
    elif shown >= c[-1]:
        f = _ratio(table, len(c) - 1, hour, dt)
    else:
        i = bisect.bisect_right(c, shown) - 1
        w = (shown - c[i]) / (c[i + 1] - c[i])
        f = (1 - w) * _ratio(table, i, hour, dt) + w * _ratio(table, i + 1, hour, dt)
    return min(max(f, CLAMP[0]), CLAMP[1])


def apply(table, pred, now):
    """pred: [(sıra, durak, zaman)] → düzeltilmiş (zaman sırası korunur)."""
    out, last = [], now
    for i, stop, t in pred:
        shown = t - now
        t2 = now + shown * factor(table, shown, now)
        last = max(last, t2)
        out.append((i, stop, last))
    return out


LIVE_SINCE = "2026-10-22"  # düzeltme bu gün canlıya girdi; o günden sonra t_raw'sız kayıt düzeltilmiş tahmin içerir


def rows_from_live_log(preds_path, passings_path):
    """Canlı kayıttan (tahmin anı, gösterilen kalan sn, gerçek kalan sn); düzeltilmemiş tahmin varsa o."""
    import csv
    import gzip
    import os
    from live.replay import truth
    rows = []
    with gzip.open(preds_path, "rt", newline="") as f:
        rd = csv.DictReader(f)
        if "t_raw" not in (rd.fieldnames or []) and os.path.basename(preds_path)[:10] >= LIVE_SINCE:
            return rows  # düzeltilmiş tahminden düzeltme öğrenilmez
        tr = truth(passings_path)
        for r in rd:
            now = int(r["now"])
            t = int(r.get("t_raw") or r["t"])
            lst = tr.get((r["vehicle"], r["stop"]))
            if not lst:
                continue
            i = bisect.bisect_left(lst, (now - 60,))
            if i >= len(lst) or lst[i][0] > now + 7200:
                continue
            rows.append((now, t - now, lst[i][0] - now))
    return rows


def save(table, path):
    tmp = path + ".tmp"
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
