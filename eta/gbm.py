"""ETA Seviye 3 (LightGBM): Seviye 2'nin hatasını gbm_features girdilerinden öğrenir. numpy ve lightgbm ister:
sadece ML ortamında çalışır (VM: ~/ml-venv; requirements-ml.txt), canlı servisler bunu içe aktarmaz.

Hedef: kalan süre hatası (gerçek − gösterilen, sn), amaç l1 (ortalama mutlak hatayı doğrudan küçültür); tahmin =
gösterilen + öğrenilen düzeltme, 5 dk altına dokunulmaz (eta.correction ile aynı). Değerlendirme: son günlerin her
biri dışarıda bırakılır, kalan günlerle eğitilir; Seviye 2 ve basit düzeltme (eta.correction) ile aynı satırlarda
gerçek ufka göre ortalama mutlak hata.

    ~/ml-venv/bin/python -m eta gbm-train --features data/derived/gbm_features --test-days 3 --out data/derived/gbm.txt
"""
import csv
import glob
import gzip
import os
import statistics

from . import correction
from .gbm_features import FIELDS

BASE = ["shown", "hour", "dtype", "weekday", "n_ahead", "dist_ahead", "last_age", "own_speed", "recent_share",
        "recent_time", "recent_speed", "recent_ratio"]
FEATURE_SETS = {"temel": BASE, "trafik 5 dk": BASE + ["ti", "ti_d30", "ti_dev"],
                "trafik saatlik": BASE + ["ti_hourly", "ti_hourly_age"],
                "temel+kendi": BASE + ["own_ratio", "own_ratio_10"]}
FEATURES = FEATURE_SETS["temel+kendi"]  # yayın modelinin girdileri (8–21 Aralık 2026 ölçümü: docs/eta-durum.md)
BUCKETS = [(0, 5), (5, 10), (10, 20), (20, 40), (40, 60)]
PARAMS = {"objective": "l1", "learning_rate": 0.05, "num_leaves": 63, "min_data_in_leaf": 200,
          "feature_fraction": 0.9, "bagging_fraction": 0.8, "bagging_freq": 1, "verbose": -1, "num_threads": 1}
ROUNDS = 400
MIN_SHOWN = correction.MIN_SHOWN


def load(paths, features=None, sample=None):
    """sample: her günün satırlarından rastgele alınacak pay (0–1; aynı dosyada hep aynı satırlar). Çok günle eğitimi
    aynı bellekte tutar. features: yüklenecek girdiler (varsayılan bütün kümeler). Sütunlar array('d') ile (değer başına 8 bayt; Python
    listesi ~32 bayt): 14 günlük tablo listeyle 8 GB'lık VM'de belleği aşıyor, gece işi SIGKILL ile duruyordu
    (1–4 Kasım)."""
    import array
    import random
    import numpy as np
    allf = sorted(set(features) if features else {f for v in FEATURE_SETS.values() for f in v})
    names = allf + [k for k in ("actual", "now", "shown") if k not in allf]
    cols = {k: array.array("d") for k in names}
    days = []
    nan = float("nan")
    for p in paths:
        rnd = random.Random(os.path.basename(p)).random
        with gzip.open(p, "rt", newline="") as f:
            for r in csv.DictReader(f):
                if sample and rnd() >= sample:
                    continue
                for k in names:
                    v = r.get(k, "")
                    cols[k].append(float(v) if v not in ("", "nan") else nan)
                days.append(r["day"])
    return {k: np.frombuffer(v, dtype=np.float64) for k, v in cols.items()}, np.asarray(days)


def _mae_by_bucket(pred, actual):
    import numpy as np
    out = []
    for lo, hi in BUCKETS:
        m = (actual >= lo * 60) & (actual < hi * 60)
        out.append(float(np.mean(np.abs(pred[m] - actual[m]))) / 60 if m.any() else float("nan"))
    return out


def fit(data, mask, features=FEATURES, rounds=ROUNDS):
    import lightgbm as lgb
    import numpy as np
    X = np.column_stack([data[k][mask] for k in features])
    y = data["actual"][mask] - data["shown"][mask]
    return lgb.train(PARAMS, lgb.Dataset(X, y, feature_name=list(features), free_raw_data=True), rounds)


def predict(model, data, mask, features=FEATURES):
    import numpy as np
    X = np.column_stack([data[k][mask] for k in features])
    shown = data["shown"][mask]
    return np.where(shown >= MIN_SHOWN, shown + model.predict(X), shown)


def evaluate(feature_dir, test_days=3, out=None, sets=None, days=None, sample=None):
    """days: sadece en yeni bu kadar gün (bellek: 6 gün ~4 milyon satır); sample: bkz. load."""
    import numpy as np
    paths = sorted(glob.glob(os.path.join(feature_dir, "*.csv.gz")))[-days:] if days else \
        sorted(glob.glob(os.path.join(feature_dir, "*.csv.gz")))
    need = FEATURES if not test_days and not sets else sorted({f for v in (sets or FEATURE_SETS).values() for f in v})
    data, days = load(paths, need, sample)
    uniq = sorted(set(days))
    print(f"{len(days)} satır, günler: {', '.join(uniq)}")
    lines = []
    for test in (uniq[-test_days:] if test_days else []):
        tr, te = days != test, days == test
        tab = correction.build(list(zip(data["now"][tr], data["shown"][tr], data["actual"][tr])))
        shown, actual, now = data["shown"][te], data["actual"][te], data["now"][te]
        simple = np.array([s * correction.factor(tab, s, n) for s, n in zip(shown, now)])
        res = {"Seviye 2": _mae_by_bucket(shown, actual), "basit düzeltme": _mae_by_bucket(simple, actual)}
        imps = {}
        for name, feats in (sets or FEATURE_SETS).items():
            model = fit(data, tr, feats)
            res[f"LightGBM {name}"] = _mae_by_bucket(predict(model, data, te, feats), actual)
            imp = model.feature_importance("gain")
            imps[name] = ", ".join(f"{k} {100 * g / imp.sum():.0f}"
                                   for k, g in sorted(zip(feats, imp), key=lambda x: -x[1])[:6])
        n0 = len(lines)
        lines.append(f"\n== test {test} (eğitim: diğer {len(uniq) - 1} gün, {int(tr.sum())} satır)  "
                     "ort. mutlak hata dk, gerçek ufka göre 0-5 / 5-10 / 10-20 / 20-40 / 40-60")
        for name, v in res.items():
            lines.append(f"  {name:24} " + "  ".join(f"{x:4.2f}" for x in v))
        for name, txt in imps.items():
            lines.append(f"  önem {name} (kazanç %): {txt}")
        print("\n".join(lines[n0:]), flush=True)
    if out:
        model = fit(data, np.ones(len(days), dtype=bool))
        model.save_model(out + ".tmp")
        os.replace(out + ".tmp", out)
        lines.append(f"\nbütün günlerle model → {out}")
        print(lines[-1])
    return "\n".join(lines)
