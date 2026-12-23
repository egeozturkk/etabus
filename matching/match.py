"""Bir araç izinin hangi hat(lar)la uyumlu olduğunu bulur.

İz en yeniden geriye doğru açıklanır: son ayak bir güzergah varyantıyla, ondan önceki ayak (hat
sonunda dönüş) aynı hattın başka bir varyantıyla. Hattın puanı açıkladığı yol uzunluğudur.
"""
import math
from dataclasses import dataclass, field

from .routes import RouteIndex, near_items

MIN_STEP = 30.0  # m; daha kısa yer değişimleri durma sayılır


@dataclass
class MatchResult:
    n_points: int
    path_len: float = 0.0
    scores: dict = field(default_factory=dict)  # hat -> açıklanan yol (m)
    lines: list = field(default_factory=list)  # en iyiye yakın hatlar, puan sırasıyla
    routes: dict = field(default_factory=dict)  # hat -> son ayağı en uzun açıklayan güzergah (rota indeksi)
    variants: dict = field(default_factory=dict)  # hat -> [(rota indeksi, son ayağın başladığı nokta)], iyiden kötüye

    @property
    def status(self):
        if not self.lines:
            return "none"
        return "unique" if len(self.lines) == 1 else "ambiguous"


def moving_points(track, t0, t1):
    pts = []
    for t, x, y in track:
        if t < t0 or t > t1:
            continue
        if pts and math.hypot(x - pts[-1][1], y - pts[-1][2]) < MIN_STEP:
            continue
        pts.append((t, x, y))
    return pts


def _best_suffix(m, end, min_cover, back_ratio, min_pts=5):
    """[s, end) aralığını açıklayan en küçük s. m[i] = ölçü ya da None (kapsanmıyor).

    Kapsanmayan noktalar (GPS sapması) `min_cover` oranına kadar tolere edilir; ilk `min_pts`
    noktada erken kesilmez, yoksa sondaki tek bir sapma bütün izi düşürür.
    """
    best = end
    covered = fwd = back = 0.0
    last = None
    for i in range(end - 1, -1, -1):
        if m[i] is not None:
            covered += 1
            if last is not None:  # geriye yürüyoruz: m[i] <= last olmalı
                fwd += max(0.0, last - m[i])
                back += max(0.0, m[i] - last)
            last = m[i]
        n = end - i
        ok_dir = back <= back_ratio * max(fwd, 1.0) + 50.0
        if covered / n >= min_cover and ok_dir and m[i] is not None:
            best = i
        elif n >= min_pts and (covered / n < min_cover - 0.2 or back > back_ratio * max(fwd, 1.0) + 300.0):
            break
    return best


def match(index: RouteIndex, pts, min_cover=0.85, back_ratio=0.25, margin=0.9,
          min_explained=300.0, near=None) -> MatchResult:
    """`near`: noktalarla hizalı, önceden hesaplanmış `index.near` sonuçları (toplu değerlendirmede hız için)."""
    n = len(pts)
    res = MatchResult(n)
    if n < 2:
        return res
    step = [0.0] + [math.hypot(b[1] - a[1], b[2] - a[2]) for a, b in zip(pts, pts[1:])]
    cum = [0.0]
    for s in step[1:]:
        cum.append(cum[-1] + s)
    res.path_len = cum[-1]
    per_route: dict[int, list] = {}
    for i, (_, x, y) in enumerate(pts):
        for ri, m in near_items(near[i] if near is not None else index.near(x, y)):
            per_route.setdefault(ri, [None] * n)[i] = m
    by_line: dict[str, list] = {}
    for ri, m in per_route.items():
        by_line.setdefault(index.routes[ri].line, []).append((ri, m))
    for line, rms in by_line.items():
        # Son ayak, sonra bir önceki ayak (aynı hattın herhangi bir varyantı).
        suffixes = sorted((_best_suffix(m, n, min_cover, back_ratio), ri) for ri, m in rms)
        s1, r1 = suffixes[0]
        if s1 >= n - 1:
            continue
        s2 = min(_best_suffix(m, s1 + 1, min_cover, back_ratio) for _, m in rms) if s1 > 0 else s1
        explained = cum[-1] - cum[min(s1, s2)]
        if explained >= min_explained:
            res.scores[line] = explained
            res.routes[line] = r1
            res.variants[line] = [(ri, x) for x, ri in suffixes if x < n - 1]
    if res.scores:
        best = max(res.scores.values())
        res.lines = sorted((l for l, v in res.scores.items() if v >= margin * best),
                           key=lambda l: -res.scores[l])
    return res


def decide(res: MatchResult, history: dict, active: set | None = None, garage_pool: set | None = None,
           geo_lines: set | None = None, min_geo_m=3000.0, min_days=2) -> tuple[str | None, str]:
    """Etiket kararı: (hat ya da None, gerekçe). 2026-10-13 ölçümü: %77 etiket, %97,9 isabet.

    - Geometri tek hat bırakıyorsa ve en az `min_geo_m` iz açıklıyorsa: o hat.
    - Birden çok hat kalıyorsa ve araç bunlardan yalnız birinde son günlerde en az `min_days` gün
      çalışmışsa: o hat.
    - Aksi halde karar yok ("tarifeye göre").
    Aracın garajı biliniyorsa adaylar garajın hat havuzuyla sınırlanır.
    Aracın geçmişinde geometrisi olmayan (GeoJSON'da bulunmayan) bir hat varsa, sadece geometriye
    dayanan karar verilmez: araç o hatta olabilir ve geometri bunu göremez.
    Kalkış ipucu ve bugünkü etiket burada kural olarak kullanılmaz (2026-10-16 ölçümü: isabeti düşürdüler);
    score.py'deki modelin girdisidir ve model kararı veto eder.
    """
    lines = [l for l in res.lines if (active is None or l in active)
             and (not garage_pool or l in garage_pool)]
    if len(lines) == 1:
        if res.scores[lines[0]] < min_geo_m:
            return None, "geometri kısa"
        if geo_lines is not None and lines[0] not in history and any(l not in geo_lines for l in history):
            return None, "geçmişte geometrisiz hat"
        return lines[0], "geometri"
    known = [l for l in lines if history.get(l, 0) >= min_days]
    if len(known) == 1:
        return known[0], "geometri+geçmiş"
    return None, "belirsiz" if lines else "aday yok"
