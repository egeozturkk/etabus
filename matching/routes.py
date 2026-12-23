"""İETT Hat Güzergahları GeoJSON'undan ızgara indeksli güzergah kümesi.

Önbellek: data/derived/routes.pkl (kaynak dosya değişirse yeniden üretilir).
"""
import json
import logging
import math
import os
import pickle
from array import array

from .geo import seg_dist, simplify, to_xy

log = logging.getLogger(__name__)

CELL = 100.0  # m
CACHE_VERSION = 2  # 2: kompakt indeks
SIMPLIFY_TOL = 5.0  # m


class _Pts:
    """Güzergah noktalarının (x, y) demeti gibi okunan görünümü; noktalar tek bir double dizisinde."""
    __slots__ = ("xy",)

    def __init__(self, xy):
        self.xy = xy

    def __len__(self):
        return len(self.xy) // 2

    def __getitem__(self, i):
        if isinstance(i, slice):
            return [self[j] for j in range(*i.indices(len(self)))]
        if i < 0:
            i += len(self)
        return self.xy[2 * i], self.xy[2 * i + 1]

    def __iter__(self):
        xy = self.xy
        return ((xy[i], xy[i + 1]) for i in range(0, len(xy), 2))


class Route:
    __slots__ = ("code", "line", "direction", "name", "xy", "cum", "length")

    def __init__(self, code, line, direction, name, pts):
        self.code, self.line, self.direction, self.name = code, line, direction, name
        self.xy = array("d", (v for p in pts for v in p))
        cum = [0.0]
        for (ax, ay), (bx, by) in zip(pts, list(pts)[1:]):
            cum.append(cum[-1] + math.hypot(bx - ax, by - ay))
        self.cum = array("d", cum)
        self.length = cum[-1]

    @property
    def pts(self):
        return _Pts(self.xy)


class RouteIndex:
    """Izgara: hücre → paketlenmiş (rota indeksi, parça indeksi) dizisi. Hücre başına sözlük ve rota başına
    hücre tablosu tutulmadığı için 7.401 güzergah ~1,4 GB yerine birkaç yüz MB tutar."""

    def __init__(self, routes: list[Route], tol: float):
        self.routes = routes
        self.tol = tol
        grid: dict[int, list[int]] = {}
        for ri, r in enumerate(routes):
            xy = r.xy
            for i in range(len(xy) // 2 - 1):
                ax, ay, bx, by = xy[2 * i], xy[2 * i + 1], xy[2 * i + 2], xy[2 * i + 3]
                for c in _cells_near(ax, ay, bx, by, tol):
                    grid.setdefault(c, []).append((ri << SEG_BITS) | i)
        self.grid = {c: array("Q", v) for c, v in grid.items()}

    def near(self, x, y):
        """Noktaya `tol` içinde olan güzergahlar: {rota indeksi: (uzaklık, ölçü)}."""
        out = {}
        cell = self.grid.get(cell_of(x, y))
        if not cell:
            return out
        routes, tol, mask = self.routes, self.tol, (1 << SEG_BITS) - 1
        for packed in cell:
            ri, i = packed >> SEG_BITS, packed & mask
            r = routes[ri]
            xy = r.xy
            d, t = seg_dist(x, y, xy[2 * i], xy[2 * i + 1], xy[2 * i + 2], xy[2 * i + 3])
            if d <= tol:
                best = out.get(ri)
                if best is None or d < best[0]:
                    out[ri] = (d, r.cum[i] + t * (r.cum[i + 1] - r.cum[i]))
        return out


    def near_compact(self, x, y):
        """`near` sonucunun kompakt biçimi: (rota indeksleri, ölçüler) iki dizi. Canlı motor her iz noktası için
        bunu tutar; sözlük biçimi yoğun yerlerde nokta başına ~12 KB, bu ~1 KB."""
        d = self.near(x, y)
        return array("I", d.keys()), array("f", (m for _, m in d.values()))


def near_items(n):
    """`near` ya da `near_compact` sonucundan (rota indeksi, ölçü) çiftleri."""
    if isinstance(n, dict):
        return ((ri, m) for ri, (_, m) in n.items())
    return zip(n[0], n[1])


def near_get(n, ri):
    """Rotanın ölçüsü ya da None (her iki biçim için)."""
    if isinstance(n, dict):
        p = n.get(ri)
        return None if p is None else p[1]
    for r, m in zip(n[0], n[1]):
        if r == ri:
            return m
    return None


SEG_BITS = 24
_OFF = 1 << 20


def cell_of(x, y):
    """Hücre anahtarı tek tamsayı (demet yerine; milyonlarca anahtarda bellek farkı büyük)."""
    return ((int(math.floor(x / CELL)) + _OFF) << 21) | (int(math.floor(y / CELL)) + _OFF)


def _cells_near(ax, ay, bx, by, pad):
    x0, x1 = min(ax, bx) - pad, max(ax, bx) + pad
    y0, y1 = min(ay, by) - pad, max(ay, by) + pad
    for cx in range(int(math.floor(x0 / CELL)), int(math.floor(x1 / CELL)) + 1):
        for cy in range(int(math.floor(y0 / CELL)), int(math.floor(y1 / CELL)) + 1):
            # Hücre merkezi parçaya çok uzaksa atla (çapraz parçalarda gereksiz hücre olmasın).
            mx, my = (cx + 0.5) * CELL, (cy + 0.5) * CELL
            if seg_dist(mx, my, ax, ay, bx, by)[0] <= pad + CELL * 0.71:
                yield ((cx + _OFF) << 21) | (cy + _OFF)


def load_routes(geojson_path: str, cache_dir: str, tol: float = 60.0) -> RouteIndex:
    cache = os.path.join(cache_dir, "routes.pkl")
    src_mtime = os.path.getmtime(geojson_path)
    if os.path.exists(cache):
        try:
            with open(cache, "rb") as f:
                d = pickle.load(f)
        except Exception:  # eski sürümün önbelleği yeni sınıflarla açılmayabilir
            d = {}
        if d.get("src_mtime") == src_mtime and d.get("tol") == tol and d.get("version") == CACHE_VERSION:
            return d["index"]
    log.info("güzergah önbelleği üretiliyor: %s", geojson_path)
    with open(geojson_path, encoding="utf-8") as f:
        gj = json.load(f)
    routes = []
    for ft in gj["features"]:
        p = ft["properties"]
        g = ft.get("geometry") or {}
        if g.get("type") == "LineString":
            parts = [g["coordinates"]]
        elif g.get("type") == "MultiLineString":
            parts = [sum(g["coordinates"], [])]
        else:
            continue
        pts = simplify([to_xy(c[0], c[1]) for c in parts[0]], SIMPLIFY_TOL)
        if len(pts) < 2:
            continue
        routes.append(Route(p.get("GUZERGAH_KODU"), p.get("HAT_KODU"), p.get("YON"),
                            (p.get("GUZERGAH_ADI") or "").strip(), pts))
    del gj
    index = RouteIndex(routes, tol)
    os.makedirs(cache_dir, exist_ok=True)
    with open(cache, "wb") as f:
        pickle.dump({"src_mtime": src_mtime, "tol": tol, "version": CACHE_VERSION, "index": index}, f,
                    pickle.HIGHEST_PROTOCOL)
    return index
