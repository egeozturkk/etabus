"""A made-up city for the demo. Nothing here is real: the streets lie in the middle of the Black Sea.

Four lines share a central avenue, so a bus driving there could be on any of them. Every minute each bus reports a noisy
position and, like the real İstanbul feed, does NOT say which line it is on. Files are written in the same formats the
collector and the İBB portal produce, so the demo goes through the same code as real data.

    data/demo/routes.geojson                 route shapes
    data/demo/gtfs.zip                       stops, trips, first and last stop times
    data/demo/raw/fleet/<day>.jsonl.gz       one fleet snapshot per minute
    data/demo/archive/<yyyymmdd>.json.gz     which bus ran which trip (known only after the day is over)
"""
import csv
import gzip
import io
import json
import math
import os
import random
import zipfile
from datetime import date, datetime, timezone

from matching.fleet import IST
from matching.geo import KX, KY

ORIGIN = (29.0, 42.5)  # Black Sea
DAYS = [date(2026, 11, 9), date(2026, 11, 10), date(2026, 11, 11), date(2026, 11, 12)]  # last one is the test day
FIRST, LAST = 6 * 3600, 11 * 3600  # planned departures, seconds after midnight
STOP_GAP = 420.0  # m
BUSES_PER_LINE = 6
HALF_CYCLE = 57 * 60  # s; planned time between leaving one end and leaving the other
GPS_NOISE = 9.0  # m

# Corner points in metres from the city centre. All lines use the avenue between (-2500, 0) and (2500, 0).
LINES = {
    "D1": ("Harbour - Hilltop", [(-5200, -3600), (-2500, -3600), (-2500, 0), (2500, 0), (2500, 3800)]),
    "D2": ("Harbour - University", [(-5200, -3300), (-2800, -3300), (-2800, 0), (4200, 0), (4200, -3200)]),
    "D3": ("Old Town - Hilltop", [(-6300, 0), (2500, 0), (2500, 2300), (5000, 2300)]),
    "D4": ("Lakeside - Stadium", [(-2500, 4200), (-2500, 0), (3300, 0), (3300, -4200)]),
}
RUSH = {6: 0.95, 7: 1.15, 8: 1.35, 9: 1.2, 10: 1.0, 11: 1.0, 12: 1.0, 13: 1.0}
DAY_FACTOR = [1.0, 0.97, 1.04, 1.18]  # the test day is slower on purpose, so the live correction has something to do


def lonlat(x, y):
    """City metres -> lon/lat; inverse of matching.geo.to_xy around ORIGIN."""
    return ORIGIN[0] + x / KX, ORIGIN[1] + y / KY


def path_length(pts):
    return sum(math.dist(a, b) for a, b in zip(pts, pts[1:]))


def point_at(pts, m):
    for a, b in zip(pts, pts[1:]):
        d = math.dist(a, b)
        if m <= d:
            return a[0] + (b[0] - a[0]) * m / d, a[1] + (b[1] - a[1]) * m / d
        m -= d
    return pts[-1]


class City:
    def __init__(self, seed=7):
        self.rng = random.Random(seed)
        self.routes = {}  # code -> (line, direction, corner points, [(stop code, measure)])
        self.stops = {}  # stop code -> (name, x, y)
        self.speed = {}  # (stop, stop) -> free-flow speed, m/s, stops included
        for line, (name, pts) in LINES.items():
            for direction, p in (("G", pts), ("D", pts[::-1])):
                length = path_length(p)
                n = round(length / STOP_GAP)
                stops = [(self._stop(point_at(p, i * length / n), direction), i * length / n) for i in range(n + 1)]
                self.routes[f"{line}_{direction}_D0"] = (line, direction, p, stops)
                for (a, _), (b, _) in zip(stops, stops[1:]):
                    self.speed.setdefault((a, b), self.rng.uniform(4.6, 8.2))

    def _stop(self, xy, direction):
        """Reuse a stop within 150 m on the same side of the street, so lines share stops on the avenue."""
        for code, (_, x, y, side) in self.stops.items():
            if side == direction and math.dist((x, y), xy) < 150:
                return code
        code = str(900001 + len(self.stops))
        self.stops[code] = (f"Stop {len(self.stops) + 1}", *xy, direction)
        return code

    # ---------------------------------------------------------------- static files
    def write_static(self, root):
        feats = [{"type": "Feature",
                  "properties": {"GUZERGAH_KODU": code, "HAT_KODU": line, "YON": d, "GUZERGAH_ADI": LINES[line][0]},
                  "geometry": {"type": "LineString", "coordinates": [lonlat(*q) for q in p]}}
                 for code, (line, d, p, _) in self.routes.items()]
        with open(os.path.join(root, "routes.geojson"), "w", encoding="utf-8") as f:
            json.dump({"type": "FeatureCollection", "features": feats}, f)
        tables = {
            "routes.txt": [["route_id", "route_code", "route_short_name", "route_long_name", "route_type"]],
            "stops.txt": [["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon"]],
            "calendar.txt": [["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday",
                              "start_date", "end_date"], ["I", 1, 1, 1, 1, 1, 0, 0, "20261101", "20261130"]],
            "trips.txt": [["route_id", "service_id", "trip_id"]],
            "stop_times.txt": [["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence"]],
        }
        for code, (name, x, y, _) in self.stops.items():
            lon, lat = lonlat(x, y)
            tables["stops.txt"].append([code, code, name, f"{lat:.6f}", f"{lon:.6f}"])
        hms = lambda s: f"{s // 3600:02d}:{s % 3600 // 60:02d}:00"
        for code, (line, _, _, stops) in self.routes.items():
            tables["routes.txt"].append([code, code, line, LINES[line][0], 3])
            for _, _, dep in (x for x in self.planned() if x[0] == code):
                tid = f"{code}_I_{hms(dep)[:5].replace(':', '')}"
                tables["trips.txt"].append([code, "I", tid])
                for i, (sc, _) in enumerate(stops):  # only the first and last stop have a time, as in the İETT feed
                    t = hms(dep) if i == 0 else hms(dep + 45 * 60) if i == len(stops) - 1 else ""
                    tables["stop_times.txt"].append([tid, t, t, sc, i + 1])
        with zipfile.ZipFile(os.path.join(root, "gtfs.zip"), "w", zipfile.ZIP_DEFLATED) as z:
            for name, rows in tables.items():
                buf = io.StringIO()
                csv.writer(buf, lineterminator="\n").writerows(rows)
                z.writestr(name, buf.getvalue())

    def planned(self):
        """[(route code, bus number on the line, planned departure)]"""
        out = []
        headway = 2 * HALF_CYCLE // BUSES_PER_LINE // 60 * 60
        for line in LINES:
            for v in range(BUSES_PER_LINE):
                dep, d = FIRST + v * headway, "G"
                while dep <= LAST:
                    out.append((f"{line}_{d}_D0", v, dep))
                    dep, d = dep + HALF_CYCLE, "D" if d == "G" else "G"
        return out

    # ---------------------------------------------------------------- one day
    def write_day(self, root, i):
        day, rng = DAYS[i], self.rng
        midnight = datetime(day.year, day.month, day.day, tzinfo=IST).timestamp()
        traffic, level = [], 0.0  # city-wide congestion that drifts during the day; nobody publishes it
        for _ in range(24 * 12):
            level = 0.93 * level + rng.gauss(0, 0.035)
            traffic.append(math.exp(level))
        tasks, traces = [], {}
        blocks = {}
        for code, v, dep in self.planned():
            blocks.setdefault((code.split("_")[0], v), []).append((code, dep))
        lines = list(LINES)
        for (line, v), trips in blocks.items():
            # One bus per line moves to the next line on the test day: history alone cannot give the answer.
            home = lines[(lines.index(line) - 1) % len(lines)] if i == len(DAYS) - 1 and v == 0 else line
            bus = f"X{lines.index(home) + 1}{v:02d}"
            free, trace = 0.0, []  # trace: [(time, x, y)] corner points of the movement
            for code, planned in sorted(trips, key=lambda x: x[1]):
                _, _, pts, stops = self.routes[code]
                t = max(midnight + planned + rng.uniform(0, 100), free + 240)
                trace.append((t - 1500 if not trace else free, *point_at(pts, 0)))
                start = t
                trace.append((t, *point_at(pts, 0)))
                driver = math.exp(rng.gauss(0, 0.05))
                for (a, ma), (b, mb) in zip(stops, stops[1:]):
                    lt = t - midnight
                    slow = RUSH.get(int(lt // 3600), 1.0) * DAY_FACTOR[i] * traffic[int(lt // 300)] * driver
                    dt = (mb - ma) / self.speed[(a, b)] * slow * math.exp(rng.gauss(0, 0.10))
                    for k in range(1, 5):
                        trace.append((t + dt * k / 4, *point_at(pts, ma + (mb - ma) * k / 4)))
                    t += dt
                free = t
                tid = len(tasks) + 1 + i * 1000
                ms = lambda s: f"/Date({round(s * 1000)})/"
                tasks.append({"ID": tid, "NARSIVGOREVID": tid, "NKAYITGUNU": int(day.strftime("%Y%m%d")),
                              "SHATKODU": line, "SGUZERGAHKODU": code, "SKAPINUMARA": bus,
                              "DTBASLAMAZAMANI": ms(start), "DTBITISZAMANI": ms(t), "SGOREVDURUM": "T", "NGOREVID": tid,
                              "DTPLANLANANBASLANGICZAMANI": ms(midnight + planned),
                              "DTDUZENLENENBASLANGICZAMANI": ms(midnight + planned)})
            trace.append((free + 900, *trace[-1][1:]))
            traces[bus] = trace
        with gzip.open(os.path.join(root, "archive", day.strftime("%Y%m%d") + ".json.gz"), "wt", encoding="utf-8") as f:
            json.dump(tasks, f)
        phase = {b: rng.randrange(60) for b in traces}
        at = dict.fromkeys(traces, 0)
        with gzip.open(os.path.join(root, "raw", "fleet", f"{day}.jsonl.gz"), "wt", encoding="utf-8") as f:
            for minute in range(FIRST // 60 - 25, LAST // 60 + 100):
                fetched, payload = midnight + minute * 60 + 59, []
                for bus, tr in traces.items():
                    t = midnight + minute * 60 + phase[bus]
                    if not tr[0][0] <= t <= tr[-1][0]:
                        continue
                    while tr[at[bus] + 1][0] < t:
                        at[bus] += 1
                    (t1, x1, y1), (t2, x2, y2) = tr[at[bus]], tr[at[bus] + 1]
                    w = (t - t1) / (t2 - t1) if t2 > t1 else 0.0
                    noise = GPS_NOISE if (x1, y1) != (x2, y2) else 2.0
                    lon, lat = lonlat(x1 + w * (x2 - x1) + rng.gauss(0, noise), y1 + w * (y2 - y1) + rng.gauss(0, noise))
                    payload.append({"Operator": "DEMO", "Garaj": None, "KapiNo": bus,
                                    "Saat": datetime.fromtimestamp(t, IST).strftime("%H:%M:%S"),
                                    "Boylam": f"{lon:.6f}", "Enlem": f"{lat:.6f}", "Hiz": "0", "Plaka": None})
                rec = {"fetched_at_utc": datetime.fromtimestamp(fetched, timezone.utc).isoformat(), "params": {},
                       "ok": True, "payload": payload}
                f.write(json.dumps(rec, separators=(",", ":")) + "\n")


def build(root, seed=7):
    for d in ("raw/fleet", "archive", "derived"):
        os.makedirs(os.path.join(root, d), exist_ok=True)
    city = City(seed)
    city.write_static(root)
    for i in range(len(DAYS)):
        city.write_day(root, i)
    return city
