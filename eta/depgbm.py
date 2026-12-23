"""Henüz kalkmamış seferlerin kalkış gecikmesi: görev arşivinden öğrenilen LightGBM (deneme hattı).

Arşivin her seferi (planlı p, gerçek kalkış a) için kalkışa L dk kala (L = LEADS) canlıda bilinebilecek girdiler:
- saat, gün tipi, aynı güzergahta önceki planlı sefere aralık
- geçmiş: aynı güzergah × gün tipi × saatte HIST günlük gecikme medyanı/p10/p90 ve tipik sefer süresi
- bugün: aynı güzergahın son 1 saatte (tahmin anından KNOWN_LAG önce) kalkmış son 3 seferinin gecikmesi
- blok: referans günün bloğunda bu seferden önceki sefer (A) bugün nerede — başlamadı / sürüyor / bitti — ve
  beklenen bitişi + mola ile planlı kalkış arasındaki pay (bitmişse gerçek bitiş, sürüyorsa başlangıç + tipik süre)
Hedef: a − p (sn). Girdi kurulumu standart kütüphane (`build`), eğitim/ölçüm ML ortamında (`evaluate`).
"""
import bisect
import collections
import csv
import gzip
import logging
import os
import statistics
from datetime import date, datetime, timedelta

from matching.badrec import BAD_RECORD, Skipped
from matching.fleet import IST
from matching.history import _date_ms, archive_path, load_archive_day

from .priors import day_type

LEADS = (0, 5, 10, 20)  # dk
KNOWN_LAG = 60  # sn; bir kalkış canlıda sefer eşleştirmeden ~1 dk sonra bilinir
LAYOVER = 180  # sn
HIST = 28  # gün
NA = float("nan")
FIELDS = ["day", "lead", "hour", "dtype", "headway", "h_med", "h_p10", "h_p90", "r_med", "r_max", "r_n", "r_age",
          "blk_state", "blk_slack", "actual_delay", "planned"]
DTYPE = {"H": 0, "C": 1, "P": 2}

log = logging.getLogger(__name__)


_CACHE = {}
_P_MIN, _P_MAX = -62135596800 + 86400, 253402300800 - 86400  # sn; datetime'ın 1–9999 yılı, bir gün pay


def _tasks(path):
    """[(planlı, kalkış, bitiş, güzergah, araç)] tamamlanmış ve zamanı sağlam görevler (bellekte önbellek: her gün
    önceki HIST günün geçmişini okur). Bozuk kayıt (sözlük değil, zaman metin değil/taşar ya da planlısı takvime
    sığmaz, güzergah/kapı no yok) yalnız kendisi atlanır; dosya başına tek özet satırı."""
    if path in _CACHE:
        return _CACHE[path]
    from live.trips import norm_code
    out = _CACHE[path] = []
    skipped = Skipped()
    rows = load_archive_day(path)
    for r in rows:
        try:
            if r.get("SGOREVDURUM") != "T":
                continue
            p, a, b = (_date_ms(r.get(k)) for k in ("DTPLANLANANBASLANGICZAMANI", "DTBASLAMAZAMANI", "DTBITISZAMANI"))
            if p is None or a is None or abs(a - p) > 3 * 3600:
                continue
            if not _P_MIN < p < _P_MAX:  # build_day/history/hold_rates planlıyı saate çevirir (takvime sığmalı)
                raise ValueError("planlı zaman takvim dışı")
            item = (p, a, b if b and 0 < b - a < 5 * 3600 else None, norm_code(r["SGUZERGAHKODU"]), r["SKAPINUMARA"])
        except BAD_RECORD:
            skipped.add(r)
            continue
        out.append(item)
    # aday: tamamlanmış (T); durum alanı yoksa da aday (şema değişikliği ERROR'a düşsün, sessiz boş çıktıya değil)
    skipped.tally(rows, len(out), lambda r: r.get("SGOREVDURUM", "T") != "T")
    skipped.report(log, path)
    return out


def _key(code, p):
    return code, datetime.fromtimestamp(p, IST).strftime("%H:%M")


def history(archive_dirs, day, days=HIST):
    """(güzergah, gün tipi, saat) → (gecikme medyan, p10, p90, sefer süresi medyanı) önceki `days` günden."""
    dl, du = collections.defaultdict(list), collections.defaultdict(list)
    for i in range(1, days + 1):
        d = day - timedelta(days=i)
        path = archive_path(archive_dirs, d.strftime("%Y%m%d"))
        if not path:
            continue
        dt = day_type(d)
        for p, a, b, code, _ in _tasks(path):
            k = (code, dt, datetime.fromtimestamp(p, IST).hour)
            dl[k].append(a - p)
            if b:
                du[k].append(b - a)
    out = {}
    for k, v in dl.items():
        if len(v) >= 5:
            q = statistics.quantiles(v, n=10)
            out[k] = (statistics.median(v), q[0], q[8], statistics.median(du[k]) if len(du.get(k, [])) >= 3 else NA)
    return out


def build_day(archive_dirs, day, hist=None):
    """Bir günün satırları (her sefer × LEADS)."""
    from live.departures import blocks, reference_day
    path = archive_path(archive_dirs, day.strftime("%Y%m%d"))
    ref = archive_path(archive_dirs, reference_day(day).strftime("%Y%m%d"))
    if not path or not ref:
        return
    hist = hist if hist is not None else history(archive_dirs, day)
    nxt = blocks(ref)
    prev_of = {b: a for a, b in nxt.items()}
    T = _tasks(path)
    by_key = {_key(code, p): (p, a, b, code, v) for p, a, b, code, v in T}
    by_code = collections.defaultdict(list)
    plan_code = collections.defaultdict(list)
    for p, a, b, code, v in T:
        by_code[code].append((a, a - p))
        plan_code[code].append(p)
    for v in by_code.values():
        v.sort()
    for v in plan_code.values():
        v.sort()
    dt = day_type(day)
    for p, a, b, code, veh in T:
        h = datetime.fromtimestamp(p, IST).hour
        hm = hist.get((code, dt, h), (NA, NA, NA, NA))
        pl = plan_code[code]
        i = bisect.bisect_left(pl, p)
        headway = p - pl[i - 1] if i > 0 else NA
        A = by_key.get(prev_of.get(_key(code, p)))
        lst = by_code[code]
        for L in LEADS:
            now = p - L * 60
            if a < now:
                continue  # o an kalkmış: canlıda bilinir, tahmin gerekmez
            j = bisect.bisect_right(lst, (now - KNOWN_LAG, float("inf")))
            rec = [x for x in lst[max(0, j - 3):j] if x[0] >= now - 3600]
            row = {"day": day.isoformat(), "lead": L, "hour": round(h + datetime.fromtimestamp(p, IST).minute / 60, 2),
                   "dtype": DTYPE[dt], "headway": headway, "h_med": hm[0], "h_p10": hm[1], "h_p90": hm[2],
                   "r_med": statistics.median([x[1] for x in rec]) if rec else NA,
                   "r_max": max(x[1] for x in rec) if rec else NA, "r_n": len(rec),
                   "r_age": now - rec[-1][0] if rec else NA, "actual_delay": a - p, "planned": p}
            if A is None:
                row.update(blk_state=0, blk_slack=NA)
            else:
                pa, aa, ba, ca, _ = A
                if ba is not None and ba <= now - KNOWN_LAG:
                    st, end = 3, ba  # bitti: gerçek bitiş
                else:
                    dur = hist.get((ca, dt, datetime.fromtimestamp(pa, IST).hour), (NA, NA, NA, NA))[3]
                    if aa <= now - KNOWN_LAG:
                        st, end = 2, aa + dur  # sürüyor: başlangıç + tipik süre
                    else:
                        st, end = 1, max(pa, now) + dur  # başlamadı
                row.update(blk_state=st, blk_slack=end + LAYOVER - p if end == end else NA)
            yield row


def build(archive_dirs, days, out_dir):
    os.makedirs(out_dir, exist_ok=True)
    for day in days:
        out = os.path.join(out_dir, f"{day.isoformat()}.csv.gz")
        if os.path.exists(out):
            continue
        n = 0
        with gzip.open(out + ".tmp", "wt", newline="") as f:
            w = csv.DictWriter(f, fieldnames=FIELDS)
            w.writeheader()
            for row in build_day(archive_dirs, day):
                w.writerow(row)
                n += 1
        os.replace(out + ".tmp", out)
        print(f"{day}: {n} satır", flush=True)


FEATURES = ["lead", "hour", "dtype", "headway", "h_med", "h_p10", "h_p90", "r_med", "r_max", "r_n", "r_age",
            "blk_state", "blk_slack"]


def _paths(feature_dirs, days=None):
    """Girdi dosyaları (bir ya da birkaç dizin; aynı gün iki dizinde de olabilir), en yeni `days` gün."""
    import glob
    dirs = [feature_dirs] if isinstance(feature_dirs, str) else feature_dirs
    paths = sorted((os.path.basename(p), p) for d in dirs for p in glob.glob(os.path.join(d, "*.csv.gz")))
    keep = sorted({n for n, _ in paths})[-days:] if days else None
    return [p for n, p in paths if keep is None or n in keep]


LIVE_EXTRA = ["model_delay", "published_delay"]


def label_shadow(shadow_path, archive_file, out):
    """Canlı gölge kaydı (live_log/<gün>_depshadow.csv.gz) → eğitim satırları (FIELDS + model/yayın): girdiler
    canlıda gerçekten bilinenler, hedef arşivdeki gerçek kalkış. O an zaten kalkmış seferler atlanır (arşiv
    girdileriyle aynı)."""
    from live.replay import actual_departures, find_actual
    idx = actual_departures(archive_file)
    day = os.path.basename(shadow_path)[:10]
    c = collections.Counter()
    with gzip.open(shadow_path, "rt", newline="") as f, gzip.open(out + ".tmp", "wt", newline="") as g:
        w = csv.DictWriter(g, fieldnames=FIELDS + LIVE_EXTRA, extrasaction="ignore")
        w.writeheader()
        for r in csv.DictReader(f):
            c["satır"] += 1
            now, planned = int(r["now"]), int(r["planned"])
            actual = find_actual(idx, r["route"], planned)
            if actual is None or actual < now:
                c["gerçek kalkış yok" if actual is None else "zaten kalkmış"] += 1
                continue
            w.writerow(dict(r, day=day, actual_delay=int(actual - planned), planned=planned))
            c["etiketli"] += 1
    os.replace(out + ".tmp", out)
    print(f"{day}: {dict(c)} → {out}")


def evaluate(feature_dir, test_days):
    """ML ortamı: test günleri dışındakilerle eğit; planlı / geçmiş medyan / basit kombinasyon / blok kuralı /
    LightGBM (medyan ve alt dilim) karşılaştırması, kalkışa kalan süreye göre."""
    import lightgbm as lgb
    import numpy as np
    paths = _paths(feature_dir)
    cols = {k: [] for k in FEATURES + ["actual_delay"]}
    days = []
    for p in paths:
        with gzip.open(p, "rt", newline="") as f:
            for r in csv.DictReader(f):
                for k in cols:
                    v = r[k]
                    cols[k].append(float(v) if v not in ("", "nan") else np.nan)
                days.append(r["day"])
    X = np.column_stack([np.asarray(cols[k], dtype=np.float32) for k in FEATURES])
    y = np.asarray(cols["actual_delay"], dtype=np.float32)
    days = np.asarray(days)
    te = np.isin(days, test_days)
    tr = ~te
    print(f"eğitim {int(tr.sum())} satır ({len(set(days[tr]))} gün), test {int(te.sum())} ({', '.join(test_days)})")
    base = {"objective": "l1", "learning_rate": 0.05, "num_leaves": 63, "min_data_in_leaf": 500, "verbose": -1,
            "num_threads": 1, "feature_fraction": 0.9, "bagging_fraction": 0.7, "bagging_freq": 1}
    models = {"LightGBM medyan": lgb.train(base, lgb.Dataset(X[tr], y[tr], feature_name=FEATURES), 300)}
    for q in (0.3, 0.2):
        models[f"LightGBM %{int(q * 100)} dilim"] = lgb.train(dict(base, objective="quantile", alpha=q),
                                                               lgb.Dataset(X[tr], y[tr], feature_name=FEATURES), 300)
    f = {k: X[te][:, FEATURES.index(k)] for k in FEATURES}
    yt, lead = y[te], f["lead"] * 60
    hm = np.nan_to_num(f["h_med"])
    rm = f["r_med"]
    simple = np.where(np.isnan(rm), hm, 0.5 * np.nan_to_num(rm) + 0.5 * hm)
    slack = f["blk_slack"]
    block = np.where(~np.isnan(slack) & (slack > hm + 180), slack - 180, hm)  # canlıdaki kuralın yaklaşığı
    preds = {"planlı": np.zeros_like(yt), "geçmiş medyan": hm, "son kalkış + geçmiş": simple, "blok kuralı": block}
    for name, m in models.items():
        preds[name] = m.predict(X[te])
    lines = []
    for name, d in preds.items():
        d = np.maximum(d, -lead)  # tahmin anından önceye kalkış söylenmez
        e = d - yt
        parts = []
        for i, L in enumerate(LEADS):  # canlı girdilerde kalan süre sürekli: [L, sonraki L)
            mk = (f["lead"] >= L) & (f["lead"] < (LEADS[i + 1] if i + 1 < len(LEADS) else np.inf))
            parts.append(f"{L:2} dk: {np.mean(np.abs(e[mk])) / 60:4.2f}/%{100 * np.mean(e[mk] > 180):2.0f}")
        late = yt > 600
        parts.append(f"10+ dk geç kalkanlarda {np.mean(np.abs(e[late])) / 60:5.2f}")
        lines.append(f"  {name:20} " + "  ".join(parts))
    imp = models["LightGBM medyan"].feature_importance("gain")
    lines.append("  önem (medyan modeli, kazanç %): " + ", ".join(
        f"{k} {100 * g / imp.sum():.0f}" for k, g in sorted(zip(FEATURES, imp), key=lambda x: -x[1])[:8]))
    text = "ort. mutlak hata dk / kaçırtan % (söylenenden 3+ dk erken kalktı), kalkışa kalan süreye göre\n" + "\n".join(lines)
    print(text)
    return text


ALPHA = 0.3  # alt dilim: 19–22 Ekim testinde kaçırtan %2–3 (planlı %0–2), hata 2,74 → 2,09 dk (5 dk kala)
TRAIN_DAYS = 35


def train_save(feature_dir, out, alpha=ALPHA, days=TRAIN_DAYS, rounds=300):
    """ML ortamı: son `days` günün girdileriyle %alpha dilim modeli eğit, LightGBM metin biçiminde kaydet
    (canlıda eta.trees ile okunur)."""
    import lightgbm as lgb
    import numpy as np
    paths = _paths(feature_dir, days)
    rows, y = [], []
    for p in paths:
        with gzip.open(p, "rt", newline="") as f:
            for r in csv.DictReader(f):
                rows.append([float(r[k]) if r[k] not in ("", "nan") else np.nan for k in FEATURES])
                y.append(float(r["actual_delay"]))
    params = {"objective": "quantile", "alpha": alpha, "learning_rate": 0.05, "num_leaves": 63,
              "min_data_in_leaf": 500, "verbose": -1, "num_threads": 1, "feature_fraction": 0.9,
              "bagging_fraction": 0.7, "bagging_freq": 1}
    b = lgb.train(params, lgb.Dataset(np.asarray(rows, dtype=np.float32), np.asarray(y, dtype=np.float32),
                                      feature_name=FEATURES), rounds)
    b.save_model(out + ".tmp")
    os.replace(out + ".tmp", out)
    print(f"{len(y)} satır ({len(paths)} gün) → {out}")


def save_history(archive_dirs, day, out):
    import pickle
    h = history(archive_dirs, day)
    with open(out + ".tmp", "wb") as f:
        pickle.dump({"day": day.isoformat(), "hist": h}, f)
    os.replace(out + ".tmp", out)
    print(f"{day}: {len(h)} hücre → {out}")
