"""Güzergah → sıralı duraklar ve her durağın güzergah başından mesafesi (ölçü).

Durak sırası İETT GTFS'inden (routes.route_code = GeoJSON GUZERGAH_KODU), geometri GeoJSON'dan. Durak,
güzergaha bir önceki durağın ölçüsünden ileride ilk yaklaşılan yerde izdüşürülür (güzergah aynı yoldan
geri dönüyorsa dönüş koluna düşmesin). Güzergahtan MAX_STOP_DIST'ten uzak duraklar atlanır.

Durak kaydı: [durak kodu, ad, ölçü (m), güzergaha uzaklık (m), GTFS stop_id, GTFS stop_sequence]. Güzergaha
oturmayan duraklar atlandığı için listedeki sıra GTFS sırasından kayabilir; GTFS-RT'de son iki alan kullanılır.

Önbellek: data/derived/route_stops.json
"""
import bisect
import collections
import csv
import io
import json
import os
import zipfile

from matching.geo import seg_dist, to_xy

MAX_STOP_DIST = 60.0  # m


def project_forward(route, x, y, m_min, m_max, tol):
    """Güzergahın [m_min, m_max] ölçü aralığında noktaya en yakın izdüşüm: (uzaklık, ölçü) ya da None."""
    cum, xy = route.cum, route.xy  # noktalar doğrudan dizilerden (canlı motorda dakikada ~140 bin çağrı)
    i0 = max(0, bisect.bisect_right(cum, m_min) - 1)
    i1 = min(len(cum) - 1, bisect.bisect_right(cum, m_max))
    best = None
    for i in range(i0, i1):
        d, t = seg_dist(x, y, xy[2 * i], xy[2 * i + 1], xy[2 * i + 2], xy[2 * i + 3])
        m = cum[i] + t * (cum[i + 1] - cum[i])
        if d <= tol and m_min <= m <= m_max and (best is None or d < best[0] - 1e-6):
            best = (d, m)
    return best


def project_first(route, x, y, m_min, m_max, tol):
    """[m_min, m_max] aralığında güzergah boyunca noktaya `tol` içinde yaklaşılan İLK yer (o yakınlaşmanın
    en yakın noktası). Güzergah aynı yoldan geri dönüyorsa en yakın değil ilk geçiş seçilir."""
    cum, xy = route.cum, route.xy
    i0 = max(0, bisect.bisect_right(cum, m_min) - 1)
    i1 = min(len(cum) - 1, bisect.bisect_right(cum, m_max))
    best = None
    for i in range(i0, i1):
        d, t = seg_dist(x, y, xy[2 * i], xy[2 * i + 1], xy[2 * i + 2], xy[2 * i + 3])
        m = cum[i] + t * (cum[i + 1] - cum[i])
        if d <= tol and m_min <= m <= m_max:
            if best is None or d < best[0]:
                best = (d, m)
        elif best is not None and m > best[1] + 2 * tol:
            break  # ilk yakınlaşma bitti
    return best


def first_trip_per_route(z):
    """route_id → en çok duraklı seferin trip_id'si (aynı güzergahın seferleri aynı durak dizisini izler)."""
    trip_route = {}
    with z.open("trips.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
            trip_route[r["trip_id"]] = r["route_id"]
    count = collections.Counter()
    with z.open("stop_times.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
            count[r["trip_id"]] += 1
    best = {}
    for t, n in count.items():
        rid = trip_route.get(t)
        if rid is not None and (rid not in best or n > count[best[rid]]):
            best[rid] = t
    return best


BUILD_VERSION = "2"  # 2: GTFS'te olmayan varyantlara kardeşten durak dizisi


MIN_SYNTH_STOPS = 3


def synthesize_siblings(out, routes, stops, report):
    """GTFS'te olmayan güzergah varyantları (geometrisi var, durak dizisi yok; 7.401'in 4.533'ü): aynı hat ve
    yöndeki kardeşin (önce D0, sonra en çok duraklı) durakları bu geometriye sırayla izdüşürülür, uzak düşenler
    atlanır. Kayıtta "from" kardeşin kodudur. Motor bu varyantları seçince "durak dizisi yok" diye tahmin
    vermiyordu (16 Ekim: seferdeki etiketli araçların ~%5'i), durak geçişi hesabı da bu görevleri atlıyordu."""
    by_dir = collections.defaultdict(list)
    for code, v in out.items():
        by_dir[tuple(code.split("_")[:2])].append(code)
    xy_of = {}
    for sid, (sc, name, lat, lon) in stops.items():
        xy_of[sid] = to_xy(lon, lat)
    for code, route in routes.items():
        if code in out:
            continue
        sibs = by_dir.get(tuple(code.split("_")[:2]))
        if not sibs:
            report["kardeşsiz varyant"] += 1
            continue
        sib = sorted(sibs, key=lambda c: (not c.endswith("_D0"), -len(out[c]["stops"])))[0]
        m_prev, items = 0.0, []
        for sc, name, _m, _d, sid, gseq in out[sib]["stops"]:
            x, y = xy_of[sid]
            p = project_first(route, x, y, m_prev - 20, route.length, MAX_STOP_DIST)
            if p is None:
                continue
            items.append([sc, name, round(p[1], 1), round(p[0], 1), sid, gseq])
            m_prev = p[1]
        if len(items) < MIN_SYNTH_STOPS:
            report["kardeşten az durak"] += 1
            continue
        out[code] = {"line": route.line, "length": round(route.length, 1), "stops": items, "from": sib}
        report["kardeşten güzergah"] += 1


def build(gtfs_zip, index, cache_path):
    vfile = cache_path + ".v"
    fresh = (os.path.exists(cache_path) and os.path.getmtime(cache_path) > os.path.getmtime(gtfs_zip)
             and os.path.exists(vfile) and open(vfile).read() == BUILD_VERSION)
    if fresh:
        with open(cache_path) as f:
            return json.load(f)
    z = zipfile.ZipFile(gtfs_zip)
    with z.open("routes.txt") as f:
        code_of = {r["route_id"]: r["route_code"] for r in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))}
    with z.open("stops.txt") as f:
        stops = {r["stop_id"]: (r["stop_code"], r["stop_name"], float(r["stop_lat"]), float(r["stop_lon"]))
                 for r in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig"))}
    trip_of = first_trip_per_route(z)
    wanted = set(trip_of.values())
    seq = collections.defaultdict(list)
    with z.open("stop_times.txt") as f:
        for r in csv.DictReader(io.TextIOWrapper(f, "utf-8-sig")):
            if r["trip_id"] in wanted:
                seq[r["trip_id"]].append((int(r["stop_sequence"]), r["stop_id"]))
    routes = {r.code: r for r in index.routes}
    out, report = {}, collections.Counter()
    for rid, tid in trip_of.items():
        code = code_of.get(rid)
        route = routes.get(code)
        if route is None:
            report["geometrisi yok"] += 1
            continue
        m_prev, items = 0.0, []
        for gseq, sid in sorted(seq[tid]):
            sc, name, lat, lon = stops[sid]
            x, y = to_xy(lon, lat)
            p = project_first(route, x, y, m_prev - 20, route.length, MAX_STOP_DIST)
            if p is None:
                report["güzergahtan uzak durak"] += 1
                continue
            items.append([sc, name, round(p[1], 1), round(p[0], 1), sid, gseq])
            m_prev = p[1]
            report["durak"] += 1
        out[code] = {"line": route.line, "length": round(route.length, 1), "stops": items}
        report["güzergah"] += 1
    synthesize_siblings(out, routes, stops, report)
    os.makedirs(os.path.dirname(cache_path), exist_ok=True)
    with open(cache_path, "w") as f:
        json.dump(out, f, ensure_ascii=False)
    with open(vfile, "w") as f:
        f.write(BUILD_VERSION)
    print("durak dizileri:", dict(report))
    return out

