"""Aday puanlama modelini eğitir ve kural zinciriyle karşılaştırır.

Girdi: `eval-archive --dump` çıktıları (her an için adaylar, özellikler, arşivden gerçek hat).
Eğitim ve test ayrı günlerden. Karşılaştırma "art arda 2 aynı karar" şartıyla, üretimdeki gibi.

    python3 -m matching train --train feat14.jsonl --test feat13.jsonl feat15.jsonl --out matching/label_model.json
"""
import json
import random
import zlib

from .score import Model, train

STEP = 300  # sn; dump anları arası (eval-archive --step 5)


def load(path, share=1.0):
    """share < 1: araçların sabit bir kısmı (kapı no özetiyle; her aracın zaman dizisi bütün kalır). Tam günlük
    dökümler ~600 MB; 7 gün belleğe sığmıyor."""
    out = []
    with open(path) as f:
        for line in f:
            if share < 1.0:
                k = line[line.index('"k": "') + 6:line.index('"', line.index('"k": "') + 6)]
                if zlib.crc32(k.encode()) % 1000 >= share * 1000:
                    continue
            out.append(json.loads(line))
    return out


def simulate(rows, choose, confirm=2):
    """Kararları araç araç sırayla uygula; sayaçlar."""
    c = dict(on=0, lab=0, ok=0, off=0, ghost=0, nbr=0)
    prev_k, prev_t, recent = None, None, []
    for r in rows:
        if r["k"] != prev_k or r["t"] - prev_t > STEP:
            recent = []
        prev_k, prev_t = r["k"], r["t"]
        line = choose(r)
        recent = (recent + [line])[-confirm:]
        if len(recent) < confirm or len(set(recent)) > 1:
            line = None
        if r["truth"]:
            c["on"] += 1
            if line:
                c["lab"] += 1
                c["ok"] += line == r["truth"]
        else:
            c["off"] += 1
            if line:
                c["nbr" if line in r["nb"] else "ghost"] += 1
    return c


def fmt(name, c):
    return (f"  {name:22} etiket %{100 * c['lab'] / max(c['on'], 1):5.1f}  isabet %{100 * c['ok'] / max(c['lab'], 1):5.1f}"
            f"  yanlış/seferde %{100 * (c['lab'] - c['ok']) / max(c['on'], 1):4.1f}"
            f"  hayalet/sefer dışı %{100 * c['ghost'] / max(c['off'], 1):4.1f}")


def main(a):
    tr = [r for p in a.train for r in load(p, a.vehicle_share)]
    X, y = [], []
    for r in tr:
        for line, x in r["c"]:
            X.append(x)
            y.append(1.0 if line == r["truth"] else 0.0)
    random.seed(0)
    if len(X) > a.max_rows:
        idx = random.sample(range(len(X)), a.max_rows)
        X, y = [X[i] for i in idx], [y[i] for i in idx]
    print(f"eğitim: {len(tr)} an, {len(X)} aday satırı, pozitif %{100 * sum(y) / len(y):.1f}")
    model = train(X, y, epochs=a.epochs)
    from .score import DERIVED, FEATURES
    print("ağırlıklar (standart):", {f: round(w, 2) for f, w in zip(FEATURES + DERIVED, model.w)})
    base = Model.load(a.baseline) if getattr(a, "baseline", None) else None
    if a.out:
        model.save(a.out)
    for p in [*a.train, *a.test]:
        rows = load(p, a.vehicle_share)
        print(f"\n{p} ({'eğitim' if p in a.train else 'test'}): {len(rows)} an")
        print(fmt("kurallar", simulate(rows, lambda r: r["base"][0])))
        for th in a.thresholds:
            print(fmt(f"model eşik {th}", simulate(rows, lambda r: model.choose(r["c"], th)[0])))
        for th in a.veto:
            print(fmt(f"kurallar + veto {th}", simulate(rows, lambda r: veto(model, r, th))))
        if base:
            for th in a.veto:
                print(fmt(f"mevcut model veto {th}", simulate(rows, lambda r: veto(base, r, th))))


def veto(model, r, th):
    """Kuralların kararı; model o hatta `th` altında olasılık veriyorsa etiket yok (boş gidiş/hayalet süzgeci)."""
    line = r["base"][0]
    if not line:
        return None
    x = dict(r["c"]).get(line)
    return line if x is not None and model.prob(x) >= th else None
