"""Bir yıllık görev arşivinden önbilgi: gün tipi oranları ve kalkış gecikmesi dağılımı.

Dakikalık konum (dolayısıyla segment süreleri) sadece 13 Ekim 2026'dan beri var; görev arşivi ise bir yıl
geriye sefer düzeyinde süre veriyor. Segment tablosunda bir gün tipi için veri yokken hafta içi süresi buradaki
oranla ölçeklenir (ör. bir hattın Cumartesi 08:00 seferleri hafta içinin %85'i sürüyorsa).

- Süre oranı: hat × gün tipi × saat için medyan sefer süresinin hafta içine oranı. Güzergah düzeyinde
  hesaplanıp hatta toplanır; az veride şehir geneline düşer.
- Kalkış gecikmesi: güzergah × gün tipi × saat için gerçek − planlı başlama (p10/p50/p90, sn).

Gün tipi: H hafta içi, C cumartesi, P pazar ve resmî tatil/dinî bayram (ref/takvim.csv).

    python3 -m eta build-priors --archive data/archive --out data/derived/priors.pkl
"""
import collections
import csv
import glob
import logging
import os
import pickle
import re
import statistics
from array import array
from datetime import date, datetime, timedelta

from matching.fleet import IST
from matching.badrec import BAD_RECORD, Skipped, not_task, opt_str
from matching.history import load_archive_day

MS = re.compile(r"/Date\((-?\d+)\)/")
MIN_N = 8
log = logging.getLogger(__name__)


def holidays(path="ref/takvim.csv"):
    out = set()
    if not os.path.exists(path):
        return out
    for r in csv.DictReader(open(path)):
        if r["tur"] in ("resmi_tatil", "dini_bayram"):
            a, b = date.fromisoformat(r["baslangic"]), date.fromisoformat(r["bitis"])
            for i in range((b - a).days + 1):
                out.add(a + timedelta(days=i))
    return out


_HOLIDAYS = None


def day_type(d: date) -> str:
    """H hafta içi, C cumartesi, P pazar ya da resmî tatil/dinî bayram."""
    global _HOLIDAYS
    if _HOLIDAYS is None:
        _HOLIDAYS = holidays()
    if d in _HOLIDAYS or d.weekday() == 6:
        return "P"
    return "C" if d.weekday() == 5 else "H"


def _ts(v):
    m = MS.match(v or "")
    return int(m.group(1)) / 1000 if m else None


def build(archive_dir, days=365, end=None):
    files = sorted(glob.glob(os.path.join(archive_dir, "*.json.gz")))
    if end:
        files = [f for f in files if os.path.basename(f)[:8] <= end]
    files = files[-days:]
    dur = collections.defaultdict(lambda: array("H"))  # (güzergah, gün tipi, saat) → süre sn
    delay = collections.defaultdict(lambda: array("h"))  # (güzergah, gün tipi, saat) → gecikme sn
    line_of = {}
    for f in files:
        skipped = Skipped()
        rows = load_archive_day(f)
        used = 0
        for r in rows:
            # Bozuk kayıt (sözlük değil, zaman metin değil/taşar, güzergah ya da hat kodu metin değil) yalnız kendisi
            # atlanır; bütün alanlar ortak durum (line_of, dur, delay) değişmeden önce denetlenir.
            try:
                if r.get("SGOREVDURUM") in ("I", "B"):
                    continue
                a, b, p = _ts(r.get("DTBASLAMAZAMANI")), _ts(r.get("DTBITISZAMANI")), \
                    _ts(r.get("DTPLANLANANBASLANGICZAMANI"))
                code = r.get("SGUZERGAHKODU")
                if not code or a is None:
                    continue
                line = r["SHATKODU"]  # alan yoksa bozuk (şema değişti); None geçerli
                if not isinstance(code, str) or not opt_str(line):
                    raise TypeError("güzergah/hat kodu metin değil")
                ref = p or a
                lt = datetime.fromtimestamp(ref, IST)
                key = (code, day_type(lt.date()), lt.hour)
            except BAD_RECORD:
                skipped.add(r)
                continue
            used += 1
            line_of[code] = line
            if b is not None and 300 < b - a < 4 * 3600:
                dur[key].append(int(b - a))
            if p is not None and abs(a - p) < 3600:
                delay[key].append(int(a - p))
        skipped.tally(rows, used, not_task)
        skipped.report(log, f)
    # Güzergah oranları → hat oranı (gözlem sayısıyla ağırlıklı medyan) → şehir oranı
    med = {k: (statistics.median(v), len(v)) for k, v in dur.items() if len(v) >= MIN_N}
    line_r = collections.defaultdict(list)
    city_r = collections.defaultdict(list)
    for (code, dtp, h), (m, n) in med.items():
        if dtp == "H":
            continue
        base = med.get((code, "H", h))
        if base:
            r = m / base[0]
            line_r[(line_of[code], dtp, h)].append((r, min(n, base[1])))
            city_r[(dtp, h)].append((r, min(n, base[1])))

    def wmed(lst):
        lst = sorted(lst)
        total, acc = sum(w for _, w in lst), 0
        for r, w in lst:
            acc += w
            if acc >= total / 2:
                return r
    ratio = {k: round(wmed(v), 4) for k, v in line_r.items() if sum(w for _, w in v) >= MIN_N}
    city = {k: round(wmed(v), 4) for k, v in city_r.items()}
    dly = {}
    for k, v in delay.items():
        if len(v) >= MIN_N:
            q = statistics.quantiles(v, n=10)
            dly[k] = (int(q[0]), int(statistics.median(v)), int(q[8]))
    return {"ratio": ratio, "city_ratio": city, "delay": dly,
            "days": len(files), "range": (os.path.basename(files[0])[:8], os.path.basename(files[-1])[:8])}


def save(priors, path):
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        pickle.dump(priors, f, pickle.HIGHEST_PROTOCOL)
    os.replace(tmp, path)


def load(path):
    with open(path, "rb") as f:
        return pickle.load(f)
