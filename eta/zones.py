"""Yönlü bölge: segmentin orta noktasının düştüğü ZONE_M'lik kare × gidiş yönü (8 yön).

Şehir oranı bütün şehre tek sayı uyguluyor; bölge oranı aynı yönde aynı bölgede akan trafiği ayırır (bir
yakada sıkışma varken diğeri rahat olabilir; karşı yönler farklı davranır).
"""
import csv
import io
import math
import zipfile

from matching.geo import to_xy

ZONE_M = 2000.0


def load_stop_xy(gtfs_zip):
    """durak kodu → (x, y) (İETT GTFS'i)."""
    z = zipfile.ZipFile(gtfs_zip)
    out = {}
    for r in csv.DictReader(io.TextIOWrapper(z.open("stops.txt"), "utf-8-sig")):
        try:
            out[r["stop_code"]] = to_xy(float(r["stop_lon"]), float(r["stop_lat"]))
        except (ValueError, KeyError):
            pass
    return out


def zone_of(stop_xy, a, b):
    pa, pb = stop_xy.get(a), stop_xy.get(b)
    if not pa or not pb:
        return None
    mx, my = (pa[0] + pb[0]) / 2, (pa[1] + pb[1]) / 2
    ang = math.atan2(pb[1] - pa[1], pb[0] - pa[0])
    d8 = int(((ang + math.pi) / (2 * math.pi)) * 8 + 0.5) % 8
    return int(math.floor(mx / ZONE_M)), int(math.floor(my / ZONE_M)), d8
