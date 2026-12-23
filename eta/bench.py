"""ETA sabit ölçüm protokolü (Seviye 1/2): donmuş günler, yayındaki Seviye 2 sınıfı, gün gün karne, eşli karşılaştırma.

Neden: Ekim–Kasım ölçümleri her değişiklikte başka test günü, başka tablo uzunluğu ve başka ölçütle yapıldı. Günler
arası oynama (40–60 dk'da ±1,5 dk) iddia edilen kazançlardan büyüktü; ilerleme görülemiyordu. Burada iki çalıştırma
aynı günlerde, aynı veriyle karşılaştırılır (eşli fark). Gün gün fark çoğu gürültüyü götürür; karar ölçütü farkın
bütün günlerde aynı yönde olması.

Protokol:
- Günler ref/eta_bench.json'da: "tune" (dene/ayarla), "holdout" (yalnız karar öncesi onay). --rolling N: listede
  olmayan en yeni N gün ("new"; hiç bakılmamış veri).
- Test günü D için tablo, D'den önceki --table-days günün geçişlerinden kurulur (gece işi gibi; D'nin kendisi yok).
  Arşiv önbilgisi (--priors) verilirse gömülür.
- Seviye 2 yayındaki sınıfla (live.engine.LiveObs): gözlem, bilinme anında (geçiş + konum aralığı + SOURCE_LAG)
  eklenir. Pencereler geçiş anına göre, refresh dakikada bir (motor adımı gibi). Yönlü bölge --gtfs ile açılır
  (canlıdaki gibi).
- Başlangıçlar: örneklenen seferlerin (görev kimliğinin özetiyle, her çalıştırmada aynı) her ORIGIN_EVERY. durağı.
  Hedefler gerçek ufku 60 dk'ya kadar olan duraklar. Konum aralığı MAX_GAP'i aşan geçişler (ara değeri uydurma)
  ne başlangıç ne hedef olur; öz-ölçümün gerçeği de böyle.
- Yöntemler:
  - "hat hızı": statik tarifenin muadili;
  - "seviye 1": yalnız tablo;
  - "seviye 2": canlı düzeltme.
- Ölçütler, gerçek ufuk kovasına göre:
  - n, ortalama mutlak hata, ortalama sapma, p90;
  - kaçırttı %: gösterilenden erken toleransı kadar erken geldi;
  - pencere içi % ve geç %, eta.asym.tolerances ile. Gösterilen = tahmin edilen kalan süre.

Sınırlar:
- LightGBM ve kaçırtma düzeltmesi burada yok. Onlar canlı kayıt girdisi ister; yayındaki zincir öz-ölçümde
  (live selfcheck) ölçülür. Seviye 1 ya da 2 değişirse LightGBM ve asym eski girdiyle eğitilmiş kalır; yayın
  kararı öz-ölçümle verilir.
- Gözlemler arşiv etiketli bütün araçlardan gelir. Canlıda yalnız etiketlenenlerden gelir, bu yüzden Seviye 2
  biraz iyimser. Bu, iki çalıştırmanın karşılaştırmasını etkilemez.

    python3 -m eta bench --passings data/vm/derived/passings --priors data/vm/derived/priors.pkl --label base \\
        --out data/derived/bench/base.json
    python3 -m eta bench-compare data/derived/bench/base.json data/derived/bench/aday.json
"""
import collections
import glob
import hashlib
import json
import math
import os
import subprocess
import zlib
from array import array
from datetime import date, timedelta

from .asym import tolerances
from .live import SOURCE_LAG
from .priors import day_type
from .segments import MAX_GAP, Table, line_speed_only, load_trips, segments

HORIZONS = [(0, 5), (5, 10), (10, 20), (20, 40), (40, 60)]
BUCKETS = [f"{lo:02d}-{hi:02d}" for lo, hi in HORIZONS]
METHODS = ("hat hızı", "seviye 1", "seviye 2")
ORIGIN_EVERY = 5
STEP = 60  # sn; LiveObs.refresh aralığı (canlı motor adımı)
HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "..", "ref", "eta_bench.json")
SETS = ("tune", "holdout", "new")


def bucket(h):
    m = h / 60
    for name, (lo, hi) in zip(BUCKETS, HORIZONS):
        if lo <= m < hi:
            return name
    return None


def sampled(task, share):
    return zlib.crc32(task.encode()) % 10000 < share * 10000


def day_path(passings, d):
    return os.path.join(passings, f"{d}.csv.gz")


def available_days(passings):
    return sorted(os.path.basename(p)[:10] for p in glob.glob(os.path.join(passings, "????-??-??.csv.gz")))


def select_days(cfg, passings, sets, rolling):
    """[(gün, küme)]; dosyası olmayan gün atlanır (uyarıyla)."""
    have = set(available_days(passings))
    out = []
    for s in sets:
        if s == "new":
            last = max(cfg["tune"] + cfg["holdout"])
            fresh = [d for d in sorted(have) if d > last and d not in cfg.get("exclude", {})]
            out += [(d, "new") for d in fresh[-rolling:]] if rolling else []
            continue
        for d in cfg[s]:
            if d in have:
                out.append((d, s))
            else:
                print(f"uyarı: {d} ({s}) geçiş dosyası yok, atlandı")
    return out


def code_hash(*names):
    h = hashlib.sha1()
    for n in names:
        with open(os.path.join(HERE, n), "rb") as f:
            h.update(f.read())
    return h.hexdigest()[:12]


def table_for(d, passings, k, priors, cache_dir):
    """D'den önceki k günün tablosu (önbellekli: anahtar = günler + dosya boyutları + tablo kodu + önbilgi)."""
    d0 = date.fromisoformat(d)
    files = [day_path(passings, (d0 - timedelta(days=i)).isoformat()) for i in range(k, 0, -1)]
    files = [f for f in files if os.path.exists(f)]
    h = hashlib.sha1(code_hash("segments.py", "priors.py").encode())
    for f in files:
        h.update(f"{os.path.basename(f)}:{os.path.getsize(f)}".encode())
    if priors and os.path.exists(priors):
        h.update(f"priors:{os.path.getsize(priors)}:{os.path.getmtime(priors)}".encode())
    path = os.path.join(cache_dir, f"table_{d}_{k}_{h.hexdigest()[:12]}.pkl") if cache_dir else None
    if path and os.path.exists(path):
        return Table.load(path), [os.path.basename(f)[:10] for f in files]
    t = Table()
    for f in files:
        t.add_file(f)
    t.finalize()
    if priors and os.path.exists(priors):
        from .priors import load
        t.set_priors(load(priors))
    if path:
        os.makedirs(cache_dir, exist_ok=True)
        t.save(path + ".tmp")
        os.replace(path + ".tmp", path)
    return t, [os.path.basename(f)[:10] for f in files]


class Acc:
    """Bir (yöntem, kova) için hata birikimi."""

    __slots__ = ("err", "miss", "inwin", "late")

    def __init__(self):
        self.err = array("f")
        self.miss = self.inwin = self.late = 0

    def add(self, shown, actual):
        self.err.append(shown - actual)
        early, late = tolerances(shown)
        if actual < shown - early:
            self.miss += 1
        elif actual > shown + late:
            self.late += 1
        else:
            self.inwin += 1

    def metrics(self):
        n = len(self.err)
        if not n:
            return None
        ab = sorted(abs(e) for e in self.err)
        return {"n": n, "mae": sum(ab) / n / 60, "bias": sum(self.err) / n / 60,
                "p90": ab[min(n - 1, int(math.ceil(0.9 * n)) - 1)] / 60,
                "miss": self.miss / n, "inwin": self.inwin / n, "late": self.late / n}


def evaluate_day(table, trips, stop_xy=None, share=0.2, horizon=3600):
    """{yöntem: {kova: ölçütler}} — tek test günü."""
    from live.engine import LiveObs  # yayındaki Seviye 2
    events = []
    for tr in trips.values():
        for a, b, dm, t1, dt, gap in segments(tr):
            events.append((t1 + dt + gap + SOURCE_LAG, a, b, dm, tr["line"], t1, dt, tr.get("vehicle")))
    events.sort(key=lambda e: e[0])
    origins = []
    for key, tr in trips.items():
        if not sampled(key, share):
            continue
        p = tr["p"]
        for i in range(0, len(p) - 1, ORIGIN_EVERY):
            if p[i][4] <= MAX_GAP:
                origins.append((p[i][3], key, i))
    origins.sort()
    obs = LiveObs(table, stop_xy)
    fns = {
        "hat hızı": lambda a, b, dm, line, t, t0: line_speed_only(table, line, t, dm),
        "seviye 1": lambda a, b, dm, line, t, t0: table.seg_time(a, b, dm, line, t)[0],
        "seviye 2": lambda a, b, dm, line, t, t0: obs.seg_time(a, b, dm, line, t, t0),
    }
    acc = collections.defaultdict(Acc)
    k, step = 0, None
    for t0, key, i in origins:
        while k < len(events) and events[k][0] <= t0:
            _, a, b, dm, line, t1, dt, veh = events[k]
            obs.add(a, b, dm, line, t1, dt, events[k][0], veh)
            k += 1
        if int(t0 // STEP) != step:
            step = int(t0 // STEP)
            obs.refresh(t0)
        tr = trips[key]
        p, line = tr["p"], tr["line"]
        pred = dict.fromkeys(METHODS, float(t0))
        for j in range(i + 1, len(p)):
            (_, a, m1, _, _), (_, b, m2, tj, gj) = p[j - 1], p[j]
            dm = max(m2 - m1, 1.0)
            for m in METHODS:
                pred[m] += fns[m](a, b, dm, line, pred[m], t0)
            h = tj - t0
            if h >= horizon:
                break
            bk = bucket(h)
            if gj > MAX_GAP or bk is None:
                continue
            for m in METHODS:
                acc[(m, bk)].add(pred[m] - t0, h)
    out = {m: {} for m in METHODS}
    for (m, bk), a in acc.items():
        out[m][bk] = a.metrics()
    return out


def run_day(job):
    d, kind, a = job
    stop_xy = None
    if a["gtfs"]:
        from .zones import load_stop_xy
        stop_xy = load_stop_xy(a["gtfs"])
    table, tdays = table_for(d, a["passings"], a["table_days"], a["priors"], a["cache"])
    trips = load_trips(day_path(a["passings"], d))
    res = evaluate_day(table, trips, stop_xy, a["sample"])
    print(f"  {d} ({kind}) bitti: tablo {len(tdays)} gün, {len(trips)} sefer", flush=True)
    return d, {"set": kind, "dtype": day_type(date.fromisoformat(d)), "table_days": tdays, "results": res}


def git_info():
    def g(*args):
        try:
            return subprocess.run(["git", *args], capture_output=True, text=True, cwd=HERE, timeout=10).stdout.strip()
        except (OSError, subprocess.SubprocessError):
            return ""
    diff = g("diff", "HEAD", "--", "eta", "live")
    return {"commit": g("rev-parse", "--short", "HEAD"), "dirty": g("diff", "--name-only", "HEAD").split(),
            "diff_sha": hashlib.sha1(diff.encode()).hexdigest()[:12] if diff else ""}


def bench(passings, label, out, sets=("tune", "holdout"), rolling=0, table_days=14, priors=None, gtfs=None,
          sample=0.2, jobs=1, cache="data/derived/bench/cache", config=CONFIG, days=None):
    with open(config) as f:
        cfg = json.load(f)
    chosen = [(d, "custom") for d in days] if days else select_days(cfg, passings, sets, rolling)
    if not chosen:
        raise SystemExit("ölçülecek gün yok")
    a = {"passings": passings, "table_days": table_days, "priors": priors, "gtfs": gtfs, "sample": sample,
         "cache": cache}
    print(f"{len(chosen)} gün ölçülüyor ({jobs} süreç): " + ", ".join(d for d, _ in chosen), flush=True)
    jobs_list = [(d, k, a) for d, k in chosen]
    if jobs > 1:
        import multiprocessing as mp
        with mp.get_context("spawn").Pool(min(jobs, len(jobs_list))) as pool:
            results = dict(pool.map(run_day, jobs_list))
    else:
        results = dict(map(run_day, jobs_list))
    card = {"label": label, "git": git_info(), "table_code": code_hash("segments.py", "priors.py"),
            "live_code": code_hash("live.py"), "params": {k: v for k, v in a.items() if k != "cache"},
            "days": {d: results[d] for d, _ in chosen}}
    if out:
        os.makedirs(os.path.dirname(out) or ".", exist_ok=True)
        with open(out, "w") as f:
            json.dump(card, f, ensure_ascii=False, indent=1)
    print(summary(card))
    return card


def _mean(xs):
    return sum(xs) / len(xs) if xs else float("nan")


W = 32  # karne sütun genişliği


def summary(card):
    lines = [f"\n{card['label']}  (commit {card['git']['commit']}"
             f"{', değişmiş: ' + ' '.join(card['git']['dirty']) if card['git']['dirty'] else ''})"]
    by_set = collections.defaultdict(list)
    for d, v in card["days"].items():
        by_set[v["set"]].append(d)
    for s, ds in by_set.items():
        lines.append(f"\n[{s}] {len(ds)} gün: " + ", ".join(f"{d}({card['days'][d]['dtype']})" for d in ds))
        lines.append("  kova     " + "".join(m.rjust(W) for m in METHODS))
        lines.append("  (dk)     " + "".join("ort.mutlak [min–max] kaçırttı".rjust(W) for _ in METHODS))
        for bk in BUCKETS:
            row = f"  {bk:8} "
            for m in METHODS:
                ms = [card["days"][d]["results"][m].get(bk) for d in ds]
                ms = [x for x in ms if x]
                if not ms:
                    row += "—".rjust(W)
                    continue
                maes = [x["mae"] for x in ms]
                row += (f"{_mean(maes):.2f} [{min(maes):.2f}–{max(maes):.2f}] "
                        f"{100 * _mean([x['miss'] for x in ms]):5.1f}%").rjust(W)
            lines.append(row)
        lines.append("  seviye 2 gün gün (ort. mutlak, dk): " + "  ".join(
            f"{d[5:]}: " + "/".join(f"{card['days'][d]['results']['seviye 2'][bk]['mae']:.2f}"
                                    if card["days"][d]["results"]["seviye 2"].get(bk) else "—" for bk in BUCKETS)
            for d in ds))
    return "\n".join(lines)


def verdict(deltas, eps=0.005):
    """Eşli gün farkları (B − A, dk) → karar. Bütün günlerde aynı yön (ve eps'ten büyük) şartı."""
    if not deltas:
        return "—"
    if all(x < -eps for x in deltas):
        return "İYİ (her gün)"
    if all(x > eps for x in deltas):
        return "KÖTÜ (her gün)"
    if all(abs(x) <= eps for x in deltas):
        return "aynı"
    return "karışık"


def compare(path_a, path_b, method="seviye 2"):
    with open(path_a) as f:
        A = json.load(f)
    with open(path_b) as f:
        B = json.load(f)
    common = [d for d in A["days"] if d in B["days"]]
    lines = [f"A = {A['label']} ({A['git']['commit']})   B = {B['label']} ({B['git']['commit']})   yöntem: {method}",
             "Fark B − A, ortalama mutlak hata (dk); eksi = B iyi. Karar: bütün günlerde aynı yön mü?"]
    for pa in ("table_days", "sample", "priors", "gtfs"):
        if A["params"].get(pa) != B["params"].get(pa):
            lines.append(f"UYARI: parametre farklı: {pa} {A['params'].get(pa)} ≠ {B['params'].get(pa)}")
    groups = collections.defaultdict(list)
    for d in common:
        v = A["days"][d]
        groups[(v["set"], "hafta içi" if v["dtype"] == "H" else "hafta sonu/tatil")].append(d)
        groups[(v["set"], "hepsi")].append(d)
    for (s, g), ds in sorted(groups.items()):
        lines.append(f"\n[{s} · {g}] {len(ds)} gün")
        for bk in BUCKETS:
            dm, dmiss = [], []
            for d in ds:
                x, y = A["days"][d]["results"][method].get(bk), B["days"][d]["results"][method].get(bk)
                if x and y:
                    dm.append(y["mae"] - x["mae"])
                    dmiss.append(y["miss"] - x["miss"])
            if not dm:
                continue
            lines.append(f"  {bk} dk  ort. {_mean(dm):+.3f}  günler " + " ".join(f"{x:+.2f}" for x in dm)
                         + f"   kaçırttı {100 * _mean(dmiss):+.1f} puan   → {verdict(dm)}")
    return "\n".join(lines)
