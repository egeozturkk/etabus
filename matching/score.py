"""Aday hat puanlama: kural zinciri yerine her aday için olasılık (lojistik regresyon, saf Python).

Girdiler bir an ve bir aday hat içindir: geometrinin ne kadarını açıkladığı, aracın geçmiş günlerde bu
hatta kaç gün çalıştığı, bugün geometriyle aldığı etiket, kalkış ipucu. Karar: en olası aday, olasılığı
eşiğin üstündeyse; değilse "tarifeye göre".
"""
import json
import math

FEATURES = [
    "geo_ratio", "geo_km", "n_cand", "unique", "hist_days", "hist_share", "hist_top", "hist_none",
    "today_same", "today_other", "dep_cue", "dep_other", "geoless_hist", "pool", "path_km",
]


def candidates(res, active=None, pool=None, min_ratio=0.7):
    """Geometri puanı en iyinin `min_ratio` katını geçen, dünkü aktif hatlardan olan adaylar."""
    if not res.scores:
        return []
    best = max(res.scores.values())
    return sorted((l for l, v in res.scores.items() if v >= min_ratio * best and (active is None or l in active)),
                  key=lambda l: -res.scores[l])


def features(res, lines, history, pool=None, today_line=None, dep=None, geo_lines=None):
    """[(hat, [özellik])]"""
    if not lines:
        return []
    best = max(res.scores[l] for l in lines)
    hsum = sum(history.values()) or 1
    htop = max(history, key=history.get) if history else None
    dep = dep or set()
    geoless = bool(geo_lines is not None and any(l not in geo_lines for l in history))
    out = []
    for l in lines:
        h = history.get(l, 0)
        out.append((l, [
            res.scores[l] / best, min(res.scores[l] / 1000, 20.0), min(len(lines), 10), float(len(lines) == 1),
            h, h / hsum, float(l == htop), float(not history),
            float(today_line == l), float(today_line is not None and today_line != l),
            float(l in dep), float(bool(dep) and l not in dep),
            float(geoless and l not in history), float(not pool or l in pool), min(res.path_len / 1000, 30.0),
        ]))
    return out


# Doğrusal modelin göremediği etkileşimler; dump'taki temel özelliklerden hesaplanır (yeniden üretim gerekmez).
DERIVED = ["cover", "unique_x_km", "today_x_ratio", "hist_x_ratio", "dep_x_ratio", "today_x_hist", "ncand_x_ratio"]


def expand(x):
    f = dict(zip(FEATURES, x))
    return list(x) + [
        min(f["geo_km"] / max(f["path_km"], 0.1), 1.5),
        f["unique"] * f["geo_km"],
        f["today_same"] * f["geo_ratio"],
        f["hist_share"] * f["geo_ratio"],
        f["dep_cue"] * f["geo_ratio"],
        f["today_same"] * f["hist_share"],
        f["n_cand"] * f["geo_ratio"],
    ]


class Model:
    def __init__(self, w=None, b=0.0, mean=None, std=None):
        n = len(FEATURES) + len(DERIVED)
        self.w, self.b = w or [0.0] * n, b
        self.mean, self.std = mean or [0.0] * n, std or [1.0] * n

    def prob(self, x):
        x = expand(x)
        z = self.b + sum(wi * (xi - m) / s for wi, xi, m, s in zip(self.w, x, self.mean, self.std))
        return 1 / (1 + math.exp(-max(-30.0, min(30.0, z))))

    def choose(self, feats, threshold):
        """(hat, olasılık) ya da (None, en iyi olasılık)"""
        if not feats:
            return None, 0.0
        p, l = max((self.prob(x), l) for l, x in feats)
        return (l if p >= threshold else None), p

    def to_dict(self):
        return {"features": FEATURES + DERIVED, "w": self.w, "b": self.b, "mean": self.mean, "std": self.std}

    def save(self, path):
        with open(path, "w") as f:
            json.dump(self.to_dict(), f, indent=1)

    @classmethod
    def load_dict(cls, d):
        assert d["features"] == FEATURES + DERIVED, "model özellikleri kodla uyuşmuyor"
        return cls(d["w"], d["b"], d["mean"], d["std"])

    @classmethod
    def load(cls, path):
        with open(path) as f:
            return cls.load_dict(json.load(f))


def train(X, y, epochs=300, lr=0.5, l2=1e-3):
    """Tam yığın gradyan inişi; özellikler standartlaştırılır."""
    X = [expand(x) for x in X]
    n, k = len(X), len(FEATURES) + len(DERIVED)
    mean = [sum(x[j] for x in X) / n for j in range(k)]
    std = [max(1e-6, math.sqrt(sum((x[j] - mean[j]) ** 2 for x in X) / n)) for j in range(k)]
    Z = [[(x[j] - mean[j]) / std[j] for j in range(k)] for x in X]
    w, b = [0.0] * k, 0.0
    for _ in range(epochs):
        gw, gb = [0.0] * k, 0.0
        for z, t in zip(Z, y):
            s = b + sum(wj * zj for wj, zj in zip(w, z))
            p = 1 / (1 + math.exp(-max(-30.0, min(30.0, s))))
            e = p - t
            gb += e
            for j in range(k):
                gw[j] += e * z[j]
        b -= lr * gb / n
        w = [wj - lr * (gj / n + l2 * wj) for wj, gj in zip(w, gw)]
    return Model(w, b, mean, std)
