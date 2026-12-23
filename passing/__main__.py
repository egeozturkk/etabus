"""Durak geçiş zamanları.

    python3 -m passing run --date 2026-10-15            # data/derived/passings/2026-10-15.csv.gz
    python3 -m passing validate --date 2026-10-15       # seyreltme testi, görev uçları
"""
import argparse
import csv
import gzip
import os

from matching.badrec import UnusableInput
from matching.fleet import load_tracks
from matching.history import archive_path, load_archive_day
from matching.routes import load_routes

from .compute import run_day
from .stops import build


def main():
    p = argparse.ArgumentParser(prog="passing")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("run", help="bir günün durak geçiş zamanları")
    r.add_argument("--out", default="data/derived/passings")
    v = sub.add_parser("validate", help="dolaylı doğrulama: seyreltme testi ve görev uçları")
    v.add_argument("--sample", type=int, default=5, help="her N görevden biri")
    for x in (r, v):
        x.add_argument("--date", required=True)
        x.add_argument("--raw", default="data/vm/raw")
        x.add_argument("--archive", nargs="+", default=["data/archive", "data/archive_tasks"])
        x.add_argument("--routes", default="data/static/iett_hat_guzergahlari.geojson")
        x.add_argument("--gtfs", default="data/gtfs/iett.gtfs.zip")
        x.add_argument("--cache", default="data/derived")
    a = p.parse_args()

    index = load_routes(a.routes, a.cache)
    route_stops = build(a.gtfs, index, os.path.join(a.cache, "route_stops.json"))
    routes = {r.code: r for r in index.routes}
    tracks = load_tracks(os.path.join(a.raw, "fleet", f"{a.date}.jsonl.gz"))
    tasks = load_archive_day(archive_path(a.archive, a.date.replace("-", "")))
    if a.cmd == "validate":
        from .validate import validate
        validate(tasks, tracks, routes, route_stops, a.sample)
        return
    try:
        rows, c = run_day(tasks, tracks, routes, route_stops)
    except UnusableInput as e:  # boş çıktı yayımlanmaz; gece işi günü başarısız sayar, sonra yeniden dener
        raise SystemExit(f"{a.date}: {e}; çıktı yazılmadı")
    os.makedirs(a.out, exist_ok=True)
    path = os.path.join(a.out, f"{a.date}.csv.gz")
    tmp = path + ".tmp"  # yarıda ölen süreç son adla yarım dosya bırakmasın (gece işi var olanı "tamam" sayar)
    try:
        with gzip.open(tmp, "wt", newline="") as f:
            w = csv.writer(f)
            w.writerow(["task", "line", "route", "vehicle", "seq", "stop", "m", "t", "gap"])
            w.writerows(rows)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
    print({k: v for k, v in c.items()})
    print(f"durak kapsamı (işlenen görevlerde) %{100 * c['geçiş'] / max(c['durak'], 1):.1f} → {path}")


if __name__ == "__main__":
    main()
