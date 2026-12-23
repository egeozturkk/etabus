"""Görev arşivi + filo izleri → durak geçiş zamanları.

Her görev için aracın [başlangıç, bitiş] aralığındaki konumları güzergaha izdüşürülür (ölçü ileri doğru
ilerler; güzergah kendi üstünden geçse de yanlış kola atlamaz). Durak ölçüsü s için geçiş zamanı: aracın
ölçüsü s'yi aştığı ardışık iki konum arasında doğrusal ara değer. Durakta beklediyse s'den önceki son konum
alınır, yani geçiş zamanı duraktan ayrılış anına yakındır.

Çıktı satırı: tarih, görev, hat, güzergah, kapı no, durak sırası, durak kodu, ölçü (m), geçiş (epoch sn),
aralık (sn; ara değerin dayandığı iki konum arası, büyükse belirsiz).
"""
import collections
import logging
import re

from matching.badrec import Skipped, UnusableInput, opt_str
from matching.history import task_windows

from .stops import project_forward

MS = re.compile(r"/Date\((-?\d+)\)/")
TOL = 80.0  # m; izdüşüm için güzergaha en fazla uzaklık
MAX_SPEED = 30.0  # m/sn; bir sonraki konum için ileri arama penceresi
BACK = 50.0  # m; GPS gürültüsüyle geriye kayma payı
PAD = 120  # sn; görev aralığının iki yanına eklenen süre

log = logging.getLogger(__name__)


def ts(v):
    m = MS.match(v or "")
    return int(m.group(1)) / 1000 if m else None


def project_track(route, pts):
    """[(t, ölçü)] ileri doğru; izdüşmeyen noktalar atlanır. İlk nokta güzergahın ilk yarısında aranır."""
    out = []
    for t, x, y in pts:
        if not out:
            p = project_forward(route, x, y, 0.0, route.length * 0.5, TOL)
        else:
            t0, m0 = out[-1]
            p = project_forward(route, x, y, m0 - BACK, m0 + MAX_SPEED * max(t - t0, 1.0) + 300.0, TOL)
        if p is None:
            continue
        m = p[1] if not out else max(p[1], out[-1][1])  # küçük geri kaymaları yok say
        out.append((t, m))
    return out


def passings(track, stops):
    """[(durak sırası, durak kodu, ölçü, geçiş zamanı, aralık)]"""
    out = []
    i = 0
    n = len(track)
    for seq, st in enumerate(stops):
        code, s = st[0], st[2]
        if n < 2 or s < track[0][1] or s > track[-1][1]:
            continue
        while i + 1 < n and track[i + 1][1] <= s:
            i += 1
        if i + 1 >= n:
            continue
        (t1, m1), (t2, m2) = track[i], track[i + 1]
        if m2 <= m1:
            continue
        t = t1 + (s - m1) / (m2 - m1) * (t2 - t1)
        out.append((seq, code, s, round(t), round(t2 - t1)))
    return out


def run_day(tasks, tracks, routes, route_stops):
    """tasks: arşiv kayıtları; tracks: kapı no → [(t, x, y)]. Satırlar ve sayaçlar döner.
    Bozuk kayıt (sözlük değil, zaman/kapı no bozuk, güzergah kodu metin değil, hat kodu yok ya da metin değil) pencere
    kurulmadan atlanır: sayaç "bozuk kayıt" ve gün başına tek özet log satırı. Güzergahı boş görev geçerlidir
    (durak dizisi yok) ve eskisi gibi komşu görevin bitişine sınır olur. Dolu girdide hiçbir görev kullanılamazsa
    (ör. alan adları değişti) UnusableInput: boş çıktı yayımlanmasın."""
    rows, c = [], collections.Counter()
    skipped = Skipped()
    c["görev"] = sum(1 for r in tasks if isinstance(r, dict) and r.get("SGOREVDURUM") not in ("I", "B"))
    for r, a, b, fix in task_windows(tasks, skipped=skipped, valid=_valid):
        code, k, line = r.get("SGUZERGAHKODU"), r.get("SKAPINUMARA"), r["SHATKODU"]
        rs, route = route_stops.get(code), routes.get(code)
        if fix:
            c["düzeltilen: " + fix] += 1
        if not rs or route is None:
            c["durak dizisi yok"] += 1
            continue
        if k not in tracks:
            c["iz yok"] += 1
            continue
        pts = [p for p in tracks[k] if a - PAD <= p[0] <= b + PAD]
        tr = project_track(route, pts)
        if len(tr) < 3:
            c["izdüşüm yok"] += 1
            continue
        ps = passings(tr, rs["stops"])
        if not ps:
            c["geçiş yok"] += 1
            continue
        c["işlenen görev"] += 1
        c["durak"] += len(rs["stops"])
        c["geçiş"] += len(ps)
        gid = r.get("NARSIVGOREVID") or r.get("ID")
        for seq, sc, s, t, gap in ps:
            rows.append((gid, line, code, k, seq, sc, s, t, gap))
    if skipped.n:
        c["bozuk kayıt"] = skipped.n
    if skipped.report(log, "geçiş hesabı"):
        raise UnusableInput(f"görev arşivinin {skipped.seen} aday kaydının hiçbiri kullanılamadı")
    return rows, c


def _valid(r):
    """run_day'in pencereden sonra kullandığı alanlar var ve boş ya da metin: güzergah (None/boş geçerli: durak dizisi
    yok; alanın kendisi yoksa şema hatası, bozuk) ve hat kodu."""
    return opt_str(r["SGUZERGAHKODU"]) and opt_str(r["SHATKODU"])
