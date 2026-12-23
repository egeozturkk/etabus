"""Run the whole prediction chain on a made-up city. No download, no packages, no real data.

    python3 -m demo                 # a few seconds; files go to data/demo/ (replaced on every run)
    python3 -m demo --at 09:10      # show the arrival board at another time (07:00-10:59)
"""
import argparse
import bisect
import collections
import contextlib
import csv
import gzip
import io
import os
import shutil
import statistics
from datetime import datetime
from types import SimpleNamespace

from eta.segments import Table, line_speed_only
from live.engine import Engine
from live.replay import archive_tasks, load_context, snapshots, truth
from matching.fleet import IST, load_tracks
from matching.history import archive_path, load_archive_day
from matching.routes import load_routes
from passing.compute import run_day
from passing.stops import build as build_stops

from .city import BUSES_PER_LINE, DAYS, LINES, build

ROOT = os.path.join("data", "demo")
HORIZONS = [(0, 5), (5, 10), (10, 20), (20, 40)]


def write_passings(path, rows):
    with gzip.open(path, "wt", newline="") as f:
        w = csv.writer(f)
        w.writerow(["task", "line", "route", "vehicle", "seq", "stop", "m", "t", "gap"])
        w.writerows(rows)


def clock(t):
    return datetime.fromtimestamp(t, IST).strftime("%H:%M")


def by_line_speed(table, line, stops, anchor, m, pred):
    """The simple alternative: distance left / the line's usual speed at that hour, from the same position."""
    out, t = [], anchor
    for seq, _, _ in pred:
        t += line_speed_only(table, line, t, max(stops[seq][2] - m, 1.0))
        m = stops[seq][2]
        out.append(t)
    return out


def main(argv=None):
    p = argparse.ArgumentParser(prog="python3 -m demo", description="The prediction chain on a made-up city")
    p.add_argument("--at", default="08:30", help="time of the arrival board, HH:MM (default 08:30)")
    p.add_argument("--seed", type=int, default=7, help="another number gives another city")
    a = p.parse_args(argv)
    try:
        hh, mm = (int(x) for x in a.at.split(":"))
    except ValueError:
        p.error("--at must be HH:MM")
    if not (7 <= hh < 11 and 0 <= mm < 60):
        p.error("--at must be between 07:00 and 10:59")

    print("etabus demo: everything below is SYNTHETIC. The numbers show that the code runs,")
    print("not how accurate it is in İstanbul (for that, see README.md).\n")
    shutil.rmtree(ROOT, ignore_errors=True)
    build(ROOT, a.seed)
    print(f"1. Made a city: {len(LINES)} lines, {len(LINES) * BUSES_PER_LINE} buses, {len(DAYS)} mornings of GPS positions.")

    derived, routes_path, gtfs = (os.path.join(ROOT, x) for x in ("derived", "routes.geojson", "gtfs.zip"))
    with contextlib.redirect_stdout(io.StringIO()):
        index = load_routes(routes_path, derived)
        route_stops = build_stops(gtfs, index, os.path.join(derived, "route_stops.json"))
    routes = {r.code: r for r in index.routes}
    archive, raw = os.path.join(ROOT, "archive"), os.path.join(ROOT, "raw")
    files, n = [], 0
    for d in DAYS:
        rows, _ = run_day(load_archive_day(archive_path([archive], d.strftime("%Y%m%d"))),
                          load_tracks(os.path.join(raw, "fleet", f"{d}.jsonl.gz")), routes, route_stops)
        files.append(os.path.join(derived, f"passings-{d}.csv.gz"))
        write_passings(files[-1], rows)
        n += len(rows)
    print(f"2. Measured when buses passed each stop: {n:,} stop passings.")

    table = Table()
    for f in files[:-1]:
        table.add_file(f)
    table.finalize()
    print(f"3. Built the travel-time table from the first {len(DAYS) - 1} mornings.")

    day = DAYS[-1]
    ctx = load_context(SimpleNamespace(raw=raw, date=str(day), archive=[archive], gtfs=gtfs, veto=0.4,
                                       model=os.path.join("matching", "label_model.json")), index)
    engine = Engine(index, route_stops, table, ctx)
    actual = truth(files[-1])
    tasks = archive_tasks(archive_path([archive], day.strftime("%Y%m%d")))
    errors, board = collections.defaultdict(list), {}
    labels = collections.Counter()
    for fetched, payload in snapshots(os.path.join(raw, "fleet", f"{day}.jsonl.gz")):
        out, now, lt = engine.step(fetched, payload), fetched.timestamp(), fetched.astimezone(IST)
        if not 7 <= lt.hour < 11:
            continue
        for bus, lst in tasks.items():
            cur = [x for x in lst if x[0] <= now <= x[1]]
            if cur:
                labels["running"] += 1
                if bus in out:
                    labels["labelled"] += 1
                    labels["right"] += out[bus][0] == cur[-1][2].split("_")[0]
        if lt.minute % 5 and (lt.hour, lt.minute) != (hh, mm):
            continue
        for bus, (line, code, pred, anchor, *_rest) in out.items():
            stops = route_stops[code]["stops"]
            simple = by_line_speed(table, line, stops, anchor, engine.v[bus].trip.track[-1][1], pred)
            for (_, stop, t), s in zip(pred, simple):
                lst = actual.get((bus, stop), [])
                i = bisect.bisect_left(lst, (now,))
                if i == len(lst) or lst[i][0] > now + 3600:
                    continue
                real = lst[i][0]
                if (lt.hour, lt.minute) == (hh, mm):
                    board.setdefault(stop, []).append((t, line, bus, real))
                if lt.minute % 5 == 0:
                    for lo, hi in HORIZONS:
                        if lo <= (real - now) / 60 < hi:
                            errors[lo, hi].append((abs(s - real) / 60, abs(t - real) / 60))
        if (lt.hour, lt.minute) == (hh, mm):
            board_now = now
    print("4. Replayed the last morning minute by minute, as if live. The feed never says which line a bus is on.\n")

    if labels["labelled"]:
        print(f"   Line found for {100 * labels['labelled'] / labels['running']:.0f}% of running buses; "
              f"{100 * labels['right'] / labels['labelled']:.0f}% of those were right.\n")
    if board:
        stop = max(board, key=lambda s: (len({x[1] for x in board[s]}), len(board[s]), s))
        name = next(s[1] for r in route_stops.values() for s in r["stops"] if s[0] == stop)
        print(f"   {name} at {a.at}")
        print("   line  bus    predicted       actually came")
        for t, line, bus, real in sorted(board[stop])[:6]:
            print(f"   {line:4}  {bus}   {clock(t)} ({max(t - board_now, 0) / 60:2.0f} min)  {clock(real)}")
        print()
    print("   Average error, minutes")
    print("   time to arrival   line's usual speed   etabus   predictions")
    for lo, hi in HORIZONS:
        e = errors.get((lo, hi))
        if e:
            print(f"   {lo:2}-{hi:2} min {'':12}{statistics.mean(x[0] for x in e):6.1f} {'':10}"
                  f"{statistics.mean(x[1] for x in e):6.1f} {len(e):13,}")


if __name__ == "__main__":
    main()
