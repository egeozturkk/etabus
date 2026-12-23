"""python3 -m matching eval --date 2026-10-13 [--raw data/vm/raw]"""
import argparse
import collections
import logging
import os
import statistics
import time
from datetime import date, timedelta

from .fleet import load_garages, load_tracks, load_truth
from .history import active_lines, archive_path, garage_pools, vehicle_history
from .match import decide, match, moving_points
from .routes import load_routes


def cmd_eval(a):
    t0 = time.time()
    index = load_routes(a.routes, a.cache, tol=a.tol)
    print(f"güzergah: {len(index.routes)} ({time.time() - t0:.0f} sn)")
    tracks = load_tracks(os.path.join(a.raw, "fleet", f"{a.date}.jsonl.gz"))
    garage_of = load_garages(os.path.join(a.raw, "fleet", f"{a.date}.jsonl.gz"))
    pools = garage_pools(a.archive, a.date, garage_of, a.history_days) if a.garage else {}
    truth = load_truth(os.path.join(a.raw, "line_positions", f"{a.date}.jsonl.gz"))
    hist = vehicle_history(a.archive, a.date, a.history_days)
    print(f"geçmiş: {len(hist)} araç, son {a.history_days} gün")
    prev = archive_path(a.archive, (date.fromisoformat(a.date) - timedelta(days=1)).strftime("%Y%m%d"))
    active = active_lines(prev) if prev else None
    print(f"filo: {len(tracks)} araç; etiket: {len(truth)} gözlem, "
          f"{len({o['kapino'] for o in truth})} araç")
    for w in a.windows:
        geo, comb, dec = collections.Counter(), collections.Counter(), collections.Counter()
        sizes, rows = [], []
        for o in truth:
            tr = tracks.get(o["kapino"])
            if not tr:
                geo["filoda yok"] += 1
                continue
            pts = moving_points(tr, o["t"] - w * 60, o["t"] + 60)
            if len(pts) < a.min_points:
                geo["az hareket"] += 1
                continue
            r = match(index, pts)
            geo[classify(r.lines, o["line"])] += 1
            if r.status == "ambiguous" and o["line"] in r.lines:
                sizes.append(len(r.lines))
            # Geometri + geçmiş: adaylardan aracın son günlerde çalıştığı hat(lar) seçilir.
            h = hist.get(o["kapino"], {})
            picked = [l for l in r.lines if l in h]
            if len(picked) > 1:
                top = max(h[l] for l in picked)
                picked = [l for l in picked if h[l] == top]
            comb[classify(picked or r.lines, o["line"])] += 1
            line, _ = decide(r, h, active, pools.get(garage_of.get(o["kapino"])), {x.line for x in index.routes})
            dec["karar yok" if line is None else ("doğru" if line == o["line"] else "yanlış")] += 1
            if o["line"] not in (picked or r.lines) and r.lines:
                rows.append((o, r, picked, h))
        skipped = geo["filoda yok"] + geo["az hareket"]
        judged = sum(geo.values()) - skipped
        print(f"\npencere {w} dk — değerlendirilen {judged} (az hareket {geo['az hareket']}, filoda yok {geo['filoda yok']})")
        print(f"  {'':30} {'geometri':>12} {'+ geçmiş':>12}")
        for k in ("tek ve doğru", "belirsiz (doğru içinde)", "yanlış", "aday yok"):
            print(f"  {k:30} {geo[k]:5} ({100 * geo[k] / max(judged, 1):3.0f}%) "
                  f"{comb[k]:5} ({100 * comb[k] / max(judged, 1):3.0f}%)")
        nd = dec["doğru"] + dec["yanlış"]
        print(f"  karar kuralı: {nd} etiket ({100 * nd / max(judged, 1):.0f}%), "
              f"isabet {100 * dec['doğru'] / max(nd, 1):.1f}% ({dec['yanlış']} yanlış)")
        if sizes:
            print(f"  belirsizlerde aday hat: medyan {statistics.median(sizes)}, en çok {max(sizes)}")
        for o, r, picked, h in rows[: a.show_wrong]:
            print(f"    yanlış: {o['kapino']} gerçek {o['line']} → geo {r.lines[:4]} geçmiş {dict(h.most_common(3))}")


def classify(lines, truth):
    if not lines:
        return "aday yok"
    if truth not in lines:
        return "yanlış"
    return "tek ve doğru" if len(lines) == 1 else "belirsiz (doğru içinde)"


def main():
    p = argparse.ArgumentParser(prog="matching")
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("eval")
    e.add_argument("--date", required=True)
    e.add_argument("--raw", default="data/vm/raw")
    e.add_argument("--routes", default="data/static/iett_hat_guzergahlari.geojson")
    e.add_argument("--cache", default="data/derived")
    e.add_argument("--tol", type=float, default=60.0)
    e.add_argument("--archive", nargs="+", default=["data/archive", "data/archive_tasks"])
    e.add_argument("--history-days", type=int, default=7)
    e.add_argument("--no-garage", dest="garage", action="store_false", help="garaj havuzu kısıtını kapat")
    e.add_argument("--windows", type=int, nargs="+", default=[10, 20, 30, 60])
    e.add_argument("--min-points", type=int, default=4)
    e.add_argument("--show-wrong", type=int, default=8)
    q = sub.add_parser("patterns", help="çok günlük arşivde araç→hat düzeni")
    q.add_argument("--archive", nargs="+", default=["data/archive", "data/archive_tasks"])
    q.add_argument("--fleet", default="data/vm/raw/fleet/2026-10-13.jsonl.gz", help="işletmeci bilgisi için")
    q.add_argument("--start", required=True)
    q.add_argument("--end", required=True)
    q.add_argument("--min-history", type=int, default=21)
    r = sub.add_parser("eval-archive", help="aynı günün görev arşiviyle tam gün değerlendirme")
    r.add_argument("--date", required=True)
    r.add_argument("--raw", default="data/vm/raw")
    r.add_argument("--routes", default="data/static/iett_hat_guzergahlari.geojson")
    r.add_argument("--cache", default="data/derived")
    r.add_argument("--tol", type=float, default=60.0)
    r.add_argument("--archive", nargs="+", default=["data/archive", "data/archive_tasks"])
    r.add_argument("--history-days", type=int, default=7)
    r.add_argument("--window", type=int, default=60, help="dk")
    r.add_argument("--step", type=int, default=15, help="değerlendirme anları arası dk")
    r.add_argument("--min-points", type=int, default=4)
    r.add_argument("--confirm", type=int, default=1, help="art arda kaç anda aynı karar gerekli")
    r.add_argument("--sample", type=float, default=1.0, help="araçların bu kadarı (hız için)")
    r.add_argument("--model", default="matching/label_model.json",
                   help="aday puanlama modeli; kuralların kararını veto eder (boş: kapalı)")
    r.add_argument("--veto", type=float, default=0.4, help="model olasılığı bunun altındaysa etiket verilmez")
    r.add_argument("--dump", help="her an için aday özelliklerini bu JSONL dosyasına yaz (model eğitimi)")
    r.add_argument("-v", "--verbose", action="store_true")
    m = sub.add_parser("train", help="aday puanlama modelini eğit, kurallarla karşılaştır")
    m.add_argument("--train", nargs="+", required=True)
    m.add_argument("--test", nargs="*", default=[])
    m.add_argument("--out")
    m.add_argument("--thresholds", type=float, nargs="+", default=[0.5, 0.6, 0.7, 0.8, 0.9])
    m.add_argument("--veto", type=float, nargs="*", default=[0.2, 0.3, 0.4])
    m.add_argument("--vehicle-share", type=float, default=1.0, help="dökümlerden araçların bu kadarı (bellek)")
    m.add_argument("--baseline", help="karşılaştırma için mevcut model (ör. matching/label_model.json)")
    m.add_argument("--epochs", type=int, default=400)
    m.add_argument("--max-rows", type=int, default=60000)
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if a.cmd == "eval-archive":
        from .evaluate_archive import evaluate
        evaluate(a, load_routes(a.routes, a.cache, tol=a.tol))
    elif a.cmd == "train":
        from .train import main as train_main
        train_main(a)
    elif a.cmd == "patterns":
        from .patterns import analyze
        analyze(a.archive, a.fleet, a.start, a.end, a.min_history)
    else:
        cmd_eval(a)


if __name__ == "__main__":
    main()
