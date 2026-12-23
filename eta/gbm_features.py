"""ETA Seviye 3 (LightGBM) için girdi tablosu: canlı tahmin kaydının her satırı + o günün durak geçişlerinden, tahmin
anında bilinebilecek bilgiler (sadece standart kütüphane; VM'de gece işi kurar).

Satır: (tahmin anı, araç, hedef durak, Seviye 2 tahmini). Hedef = gerçek varış (aynı aracın o duraktan tahmin
anından sonraki ilk geçişi). Girdiler (sızıntı yok: başka araçların geçişleri ancak KNOWN_LAG sonra bilinir,
aracın konumu tahmin anından önceki son geçişinden):
- shown: Seviye 2'nin gösterdiği kalan süre; saat (ondalık), gün tipi, hafta günü
- n_ahead, dist_ahead: aracın bilinen son geçişinden (OWN_LAG) hedefe kalan durak sayısı ve metre; last_age: o
  geçişten beri sn
- own_speed: bu seferde şimdiye kadarki ortalama hız (m/sn)
- recent_*: hedefe kadarki yol parçalarından son RECENT_WINDOW içinde geçen diğer araçların süreleri — kapsanan
  parça payı (mesafeyle), kapsanan kısmın toplam süresi ve hızı, ve bu hızla tüm kalan yolun süresi / shown
- ti, ti_d30, ti_dev: İBB trafik indeksi 5 dk'da bir çekilseydi bilinecek değer, son 30 dk'daki değişimi ve aynı gün
  tipinde o dilimin önceki günlerdeki medyanından sapması; ti_hourly, ti_hourly_age: bugünkü saatlik çekimle o an
  bilinen değer ve yaşı (eta/traffic.py)
Kayıt t_raw sütunu taşıyorsa (Seviye 3 canlıdayken) Seviye 2 tahmini odur.
"""
import bisect
import collections
import csv
import gzip
import math
import os
from datetime import datetime

from matching.fleet import IST

from .priors import day_type
from .segments import MAX_GAP

KNOWN_LAG = 45  # sn; canlıda bir geçiş en erken bu kadar sonra bilinir (eta/live.py)
OWN_LAG = 60  # sn; aracın kendi geçişi ancak ondan sonraki GPS noktası gelince (≈1 dk) hesaplanır
RECENT_WINDOW = 1800  # sn
FIELDS = ["day", "now", "vehicle", "line", "shown", "hour", "dtype", "weekday", "n_ahead", "dist_ahead", "last_age",
          "own_speed", "recent_share", "recent_time", "recent_speed", "recent_ratio",
          "ti", "ti_d30", "ti_dev", "ti_hourly", "ti_hourly_age", "own_ratio", "own_ratio_10", "actual"]
# own_ratio(_10): bu seferin geçtiği (son 10) segmentlerde gerçek süre / tablo süresi — sadece canlı gölge kaydında
# (eta.gbm_live; gece girdilerinde boş). "Less is More" (arXiv 2512.07200): aracın şimdiye kadarki gecikmesi
# ilerideki segmentlerle ilişkili.
NA = float("nan")
DTYPE = {"H": 0, "C": 1, "P": 2}


def live_labeled(matches_path, slot=600):
    """Canlı kayıtta (10 dk'da bir) tahmini olan, yani o an etiketli araçlar → keep(araç, t) süzgeci: canlı
    motorun segment gözlemleri sadece etiketli araçlardan gelir; geçişler ise arşivle eşleşmiş bütün araçlardan."""
    seen = set()
    with gzip.open(matches_path, "rt", newline="") as f:
        for r in csv.DictReader(f):
            seen.add((r["vehicle"], int(r["now"]) // slot))
    return lambda veh, t: any((veh, t // slot + d) in seen for d in (-1, 0, 1))


def load_passings(path, keep=None):
    """görev → [(sıra, durak, m, t)] sıralı; araç → [(ilk geçiş, son geçiş, görev)]; parça → [(t_b, süre)] sıralı.
    keep(araç, t): parça gözlemi süzgeci (live_labeled)."""
    tasks = collections.defaultdict(list)
    meta = {}
    with gzip.open(path, "rt", newline="") as f:
        for r in csv.DictReader(f):
            if int(r.get("gap") or 0) > MAX_GAP:  # uzun boşluktan ara değer: uydurma geçiş (eta.segments)
                continue
            tasks[r["task"]].append((int(r["seq"]), r["stop"], float(r["m"]), int(r["t"])))
            meta[r["task"]] = r["vehicle"]
    by_veh = collections.defaultdict(list)
    seg = collections.defaultdict(list)
    for tid, lst in tasks.items():
        lst.sort()
        ts = [x[3] for x in lst]
        by_veh[meta[tid]].append((min(ts), max(ts), tid))
        for a, b in zip(lst, lst[1:]):
            if b[0] == a[0] + 1 and b[3] > a[3] and (keep is None or keep(meta[tid], b[3])):
                seg[(a[1], b[1])].append((b[3], b[3] - a[3]))
    for v in by_veh.values():
        v.sort()
    for v in seg.values():
        v.sort()
    return tasks, by_veh, seg


def _recent(seg, a, b, now):
    lst = seg.get((a, b))
    if not lst:
        return None
    i = bisect.bisect_right(lst, (now - KNOWN_LAG, math.inf)) - 1
    if i < 0 or lst[i][0] < now - RECENT_WINDOW:
        return None
    return lst[i][1]


def _target(tasks, by_veh, veh, stop, now):
    """Hedef: aracın tahmin anından (60 sn pay) sonraki görevlerinde bu duraktan ilk geçişi → (görev, sıra) ya da None."""
    for t0, t1, tid in by_veh.get(veh, ()):
        if t1 < now - 60 or t0 > now + 7200:
            continue
        for k, (sq, sc, m, tp) in enumerate(tasks[tid]):
            if sc == stop and tp >= now - 60:
                return tid, k
    return None


def label_live(day, gbm_log, passings_path, out_path):
    """Gölge kaydı (live_log/<gün>_gbm.csv.gz: canlıda hesaplanmış girdiler) + o günün durak geçişleri → eğitim
    satırları (FIELDS; trafik girdileri boş). Gece girdilerinden farkı: girdiler canlıda gerçekten bilinenler."""
    tasks, by_veh, _ = load_passings(passings_path)
    n = 0
    with gzip.open(gbm_log, "rt", newline="") as f, gzip.open(out_path + ".tmp", "wt", newline="") as g:
        w = csv.DictWriter(g, fieldnames=FIELDS, restval=NA, extrasaction="ignore")
        w.writeheader()
        for r in csv.DictReader(f):
            now = int(r["now"])
            hit = _target(tasks, by_veh, r["vehicle"], r["stop"], now)
            if hit is None:
                continue
            actual = tasks[hit[0]][hit[1]][3] - now
            if actual > 7200:
                continue
            w.writerow(dict({k: (v if v != "" else NA) for k, v in r.items()}, day=day, actual=actual))
            n += 1
    os.replace(out_path + ".tmp", out_path)
    return n


def rows_for_day(day, preds_path, passings_path, traffic_dir=None, keep=None):
    tasks, by_veh, seg = load_passings(passings_path, keep)
    ti = typ = None
    if traffic_dir and os.path.isdir(traffic_dir):
        from datetime import date, timedelta
        from .traffic import TrafficIndex, typical
        d0 = date.fromisoformat(day)
        ti = TrafficIndex().load(traffic_dir, [(d0 - timedelta(days=i)).isoformat() for i in range(28, -1, -1)])
        typ = typical(ti, day)
    with gzip.open(preds_path, "rt", newline="") as f:
        rd = csv.DictReader(f)
        raw_col = "t_raw" if "t_raw" in (rd.fieldnames or []) else "t"
        for r in rd:
            now, t = int(r["now"]), int(r[raw_col])
            shown = t - now
            if shown < 30:
                continue
            veh, stop = r["vehicle"], r["stop"]
            hit = _target(tasks, by_veh, veh, stop, now)
            if hit is None:
                continue
            tid, k = hit
            lst = tasks[tid]
            actual = lst[k][3] - now
            if actual > 7200:
                continue
            j = bisect.bisect_right([x[3] for x in lst[:k]], now - OWN_LAG) - 1  # tahmin anında bilinen son geçişi
            lt = datetime.fromtimestamp(now, IST)
            f = {"day": day, "now": now, "vehicle": veh, "line": r["line"], "shown": shown,
                 "hour": round(lt.hour + lt.minute / 60, 3), "dtype": DTYPE.get(day_type(lt.date()), 0),
                 "weekday": lt.weekday(), "actual": actual}
            if j >= 0:
                cur = lst[j]
                f.update(n_ahead=lst[k][0] - cur[0], dist_ahead=round(lst[k][2] - cur[2], 1), last_age=now - cur[3])
                dm = cur[2] - lst[0][2]
                f["own_speed"] = round(dm / (cur[3] - lst[0][3]), 3) if j > 0 and cur[3] > lst[0][3] and dm > 0 else NA
                cov_m = cov_t = 0.0
                for a, b in zip(lst[j:k], lst[j + 1:k + 1]):
                    if b[0] != a[0] + 1:
                        continue
                    d = _recent(seg, a[1], b[1], now)
                    if d is not None:
                        cov_m += b[2] - a[2]
                        cov_t += d
                total = max(lst[k][2] - cur[2], 1.0)
                f["recent_share"] = round(cov_m / total, 3)
                f["recent_time"] = cov_t if cov_m else NA
                f["recent_speed"] = round(cov_m / cov_t, 3) if cov_t > 0 else NA
                f["recent_ratio"] = round(total / (cov_m / cov_t) / shown, 3) if cov_t > 0 and cov_m > 0 else NA
            else:
                f.update(n_ahead=NA, dist_ahead=NA, last_age=NA, own_speed=NA, recent_share=NA, recent_time=NA,
                         recent_speed=NA, recent_ratio=NA)
            if ti is not None:
                v, v30 = ti.at(now), ti.at(now, 1800)
                tv = typ.get((day_type(lt.date()), lt.hour * 12 + lt.minute // 5)) if v is not None else None
                hv, hage = ti.known_at(now)
                f.update(ti=v if v is not None else NA, ti_d30=v - v30 if v is not None and v30 is not None else NA,
                         ti_dev=v - tv if tv is not None else NA, ti_hourly=hv if hv is not None else NA,
                         ti_hourly_age=hage if hage is not None and hage < 4 * 3600 else NA)
            yield f


def write_day(day, preds_path, passings_path, out_path, traffic_dir=None, keep=None):
    n = 0
    tmp = out_path + ".tmp"
    try:
        with gzip.open(tmp, "wt", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS, restval=NA)
            w.writeheader()
            for row in rows_for_day(day, preds_path, passings_path, traffic_dir, keep):
                w.writerow(row)
                n += 1
        os.replace(tmp, out_path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    return n
