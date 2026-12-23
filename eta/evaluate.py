"""ETA Seviye 1 ölçümü: eğitim günlerinden segment tablosu, test gününde durak varış tahmini.

Test gününün her seferinde her 5. duraktan (sefer o durağı gerçekten geçmişken) sonraki bütün duraklara
varış tahmin edilir; hata gerçek varış süresine (ufuk) göre gruplanır. Tahmin saati yürür: her segment,
o segmente varılması beklenen andaki dilimden okunur.
"""
import collections
import statistics

from .live import Live
from .segments import Table, line_speed_only, load_trips, local

HORIZONS = [(0, 5), (5, 10), (10, 20), (20, 40), (40, 60)]
ORIGIN_EVERY = 5


def bucket(h_min):
    for lo, hi in HORIZONS:
        if lo <= h_min < hi:
            return f"{lo:02d}-{hi:02d} dk"
    return None


def predict(trip, i, seg_fn):
    """i. geçişten sonraki her geçiş için tahmin edilen varış zamanı."""
    p = trip["p"]
    t = p[i][3]
    out = []
    for (_, a, m1, _, _), (_, b, m2, _, _) in zip(p[i:], p[i + 1:]):
        t += seg_fn(a, b, max(m2 - m1, 1.0), trip["line"], t)
        out.append(t)
    return out


def summarize(errs):
    ab = [abs(e) for e in errs]
    q = statistics.quantiles(ab, n=10)
    return (f"n {len(errs):8}  ort. mutlak {statistics.mean(ab) / 60:4.1f} dk  medyan {statistics.median(ab) / 60:4.1f}"
            f"  p90 {q[8] / 60:4.1f}  sapma ort. {statistics.mean(errs) / 60:+4.1f} medyan {statistics.median(errs) / 60:+4.1f}")


def evaluate(train_paths, test_path, peak_hours=(7, 8, 9, 17, 18, 19), city_mode="sum", zones_gtfs=None,
             incomplete=False):
    table = Table()
    for p in train_paths:
        table.add_file(p)
    table.finalize()
    n_seg, n_slot = table.counts()
    print(f"segment tablosu: {n_seg} segment (gün geneli), {n_slot} segment×15dk dilimi")
    test = load_trips(test_path)
    errs = collections.defaultdict(list)

    def base(a, b, dm, line, t):
        return line_speed_only(table, line, t, dm)

    stop_xy = None
    if zones_gtfs:
        from .zones import load_stop_xy
        stop_xy = load_stop_xy(zones_gtfs)
    live = Live(table, test, city_mode, stop_xy, incomplete)
    ctx = {}

    def l2(a, b, dm, line, t):
        return live.seg_time(a, b, dm, line, t, ctx["t0"], ctx["ratio"])

    for trip in test.values():
        p = trip["p"]
        for i in range(0, len(p) - 1, ORIGIN_EVERY):
            t0 = p[i][3]
            band = "zirve" if local(t0).hour in peak_hours and local(t0).weekday() < 5 else "diğer"
            ctx["t0"], ctx["ratio"] = t0, live.city_ratio(t0)
            for name, fn in (("hat hızı", base), ("seviye 2", l2)):
                for j, pt in enumerate(predict(trip, i, fn), start=i + 1):
                    actual = p[j][3]
                    b = bucket((actual - t0) / 60)
                    if b:
                        errs[(name, "hepsi", b)].append(pt - actual)
                        errs[(name, band, b)].append(pt - actual)
    for band in ("hepsi", "zirve", "diğer"):
        print(f"\n{band}:")
        for lo, hi in HORIZONS:
            b = f"{lo:02d}-{hi:02d} dk"
            for name in ("hat hızı", "seviye 2"):
                e = errs.get((name, band, b))
                if e and len(e) > 20:
                    print(f"  {b}  {name:9} {summarize(e)}")
