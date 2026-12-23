"""Kalkış ipucu: araç bir güzergahın başından planlı bir kalkış saatinde ayrıldıysa o hat güçlü adaydır.

Planlı kalkışlar önceki günlerin görev arşivinden (DTPLANLANANBASLANGICZAMANI) güzergah × gün tipi olarak
öğrenilir; değerlendirilen günün arşivi kullanılmaz (sızıntı olmasın). Canlıda aynı bilgi
PlanlananSeferSaati servisinden de alınabilir.
"""
import bisect
import collections
import logging
import re
from datetime import date, datetime, timedelta

from .badrec import BAD_RECORD, Skipped
from .fleet import IST
from .history import archive_path, load_archive_day
from .routes import near_get, near_items

MS = re.compile(r"/Date\((-?\d+)\)/")
START_ZONE = 200.0  # m; güzergahın ilk bu kadarı "kalkış bölgesi"
LEFT_AT = 300.0  # m; güzergah üzerinde bu kadar ilerlediyse kalkmış say
MIN_DWELL = 180  # sn; güzergah başında en az bu kadar beklemiş olmalı (geçen araç kalkış sayılmasın)
EARLY, LATE = 3, 8  # dk; gerçek kalkış planlıdan en fazla bu kadar erken / geç

log = logging.getLogger(__name__)


def day_type(d: date) -> str:
    """O gün çalışan tarife (I/C/P): tatillerde gün tipinden farklı (gtfsprep.service_day; 29 Ekim cumartesi)."""
    from gtfsprep.service_day import service_type
    return service_type(d)


class Schedule:
    """Güzergah kodu → planlı kalkış dakikaları (gün başından, İstanbul saati)."""

    def __init__(self, archive_dirs, day: str, days: int = 21, min_days: int = 2):
        d0 = date.fromisoformat(day)
        want = day_type(d0)
        seen = collections.defaultdict(collections.Counter)  # kod → dakika → kaç günde
        n_days = 0
        for k in range(1, days + 1):
            d = d0 - timedelta(days=k)
            if day_type(d) != want:
                continue
            p = archive_path(archive_dirs, d.strftime("%Y%m%d"))
            if not p:
                continue
            n_days += 1
            day_slots = set()
            skipped = Skipped()
            rows = load_archive_day(p)
            used = 0
            for r in rows:
                # Bozuk kayıt (sözlük değil, zaman metin değil/taşar, güzergah kodu anahtar olamaz) yalnız kendisi
                # atlanır.
                try:
                    m = MS.match(r.get("DTPLANLANANBASLANGICZAMANI") or "")
                    if not m or not r.get("SGUZERGAHKODU"):
                        continue
                    t = datetime.fromtimestamp(int(m.group(1)) / 1000, IST)
                    day_slots.add((r["SGUZERGAHKODU"], t.hour * 60 + t.minute))
                    used += 1
                except BAD_RECORD:
                    skipped.add(r)
            # Aday: bütün kayıtlar (planlı saat iptal/atanmamışta da var); çoğu kullanılamıyorsa ERROR.
            skipped.tally(rows, used, lambda r: False)
            skipped.report(log, p)
            for code, minute in day_slots:
                seen[code][minute] += 1
        need = min(min_days, n_days)
        self.n_days = n_days
        self.slots = {c: sorted(m for m, n in cnt.items() if n >= need) for c, cnt in seen.items()}

    def count_in_hour(self, code: str, t: float) -> int:
        """Güzergahın o saatteki planlı kalkış sayısı (varyant seçiminde öncelik)."""
        lst = self.slots.get(code)
        if not lst:
            return 0
        h = datetime.fromtimestamp(t, IST).hour * 60
        return bisect.bisect_left(lst, h + 60) - bisect.bisect_left(lst, h)

    def matches(self, code: str, t: float) -> bool:
        lst = self.slots.get(code)
        if not lst:
            return False
        dt = datetime.fromtimestamp(t, IST)
        m = dt.hour * 60 + dt.minute + dt.second / 60
        i = bisect.bisect_left(lst, m - LATE)
        return i < len(lst) and lst[i] <= m + EARLY


def departures(index, pts, near):
    """Penceredeki güzergah başı kalkışları: [(çıkış zamanı, rota indeksi)], en yeniden eskiye.

    Araç bir varyantın ilk START_ZONE metresinde en az MIN_DWELL beklemişse (hareketli noktalar arasında
    boşluk) ve sonraki noktalarda aynı varyant üzerinde ilerleyip LEFT_AT'ı geçiyorsa kalkış sayılır.
    Birçok varyant başka güzergahların ortasından başladığı için bekleme şartı olmadan geçen her araç
    "kalkmış" görünür. Zaman: başlangıç bölgesinden çıktığı ilk nokta.
    """
    out = []
    n = len(pts)
    for i in range(n - 1):
        if pts[i + 1][0] - pts[i][0] < MIN_DWELL:
            continue
        for ri, m in near_items(near[i]):
            if m > START_ZONE:
                continue
            last, t_exit = m, None
            for k in range(i + 1, n):
                p = near_get(near[k], ri)
                if p is None or p < last - 50:
                    break
                last = p
                if t_exit is None and last > START_ZONE:
                    t_exit = pts[k][0]
                if last >= LEFT_AT:
                    out.append((t_exit, ri))
                    break
    out.sort(reverse=True)
    return out


def cue_lines(index, schedule: Schedule, pts, near) -> set:
    """Penceredeki son kalkışın planlı bir kalkışa uyduğu hatlar."""
    deps = departures(index, pts, near)
    if not deps:
        return set()
    t_last = deps[0][0]
    lines = set()
    for t, ri in deps:
        if t < t_last - 180:  # sadece en son kalkış (aynı anda birden çok varyant başı olabilir)
            break
        r = index.routes[ri]
        if schedule.matches(r.code, t - 60):  # çıkış noktası kalkıştan ~1 dk sonra görülür
            lines.add(r.line)
    return lines
