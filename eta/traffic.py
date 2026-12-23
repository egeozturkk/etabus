"""İBB şehir geneli trafik indeksi (TKM TrafficIndexHistory, 5 dk adım) — ETA girdisi.

Toplayıcı her çekimde son 24 saati alır (data/raw/traffic_index/<gün>.jsonl.gz; yanıt XML metni). Zaman damgası
İstanbul saati, en yeni nokta çekimden ~5 dk geride. Bir anda bilinen değer = o ana kadar yapılmış çekimlerdeki en
yeni nokta (çekim saatte bir ise 1 saate kadar bayat olabilir: `known_at`), ya da her 5 dk çekilseydi bilinecek
olan (`at`, LAG gecikmeli).

1 yıllık arşivde (scripts/analysis/traffic_index_effect.py) hafta içi zirvede indeks sapması ile sefer süresi
sapması korelasyonu 0,70: +10 puan → +%4.
"""
import bisect
import gzip
import json
import os
import re
from datetime import datetime

from matching.fleet import IST

LAG = 300  # sn; en yeni nokta çekimden bu kadar geride
_PT = re.compile(r"<TrafficIndex>(-?[\d.]+)</TrafficIndex><TrafficIndexDate>([^<]+)</TrafficIndexDate>")


def _parse(payload):
    if isinstance(payload, list):  # ileride JSON gelirse
        for x in payload:
            yield x.get("TrafficIndexDate"), x.get("TrafficIndex")
        return
    for v, d in _PT.findall(payload or ""):
        yield d, v


class TrafficIndex:
    def __init__(self):
        self.series = {}  # slot epoch → indeks
        self.fetches = []  # [(çekim epoch, o çekimdeki en yeni slot)]

    def load(self, raw_dir, days):
        for day in days:
            path = os.path.join(raw_dir, f"{day}.jsonl.gz")
            if not os.path.exists(path):
                continue
            with gzip.open(path, "rt", encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        break
                    if not r.get("ok"):
                        continue
                    newest = None
                    for d, v in _parse(r.get("payload")):
                        try:
                            t = datetime.fromisoformat(d[:19]).replace(tzinfo=IST).timestamp()
                            self.series[t] = float(v)
                        except (TypeError, ValueError):
                            continue
                        newest = t if newest is None else max(newest, t)
                    if newest is not None:
                        self.fetches.append((datetime.fromisoformat(r["fetched_at_utc"]).timestamp(), newest))
        self.fetches.sort()
        self._slots = sorted(self.series)
        return self

    def at(self, now, ago=0):
        """5 dk'da bir çekilseydi `now - ago` anında bilinen değer (LAG gecikmeli)."""
        i = bisect.bisect_right(self._slots, now - ago - LAG) - 1
        if i < 0 or now - ago - self._slots[i] > 1800:
            return None
        return self.series[self._slots[i]]

    def known_at(self, now):
        """Bugünkü toplama sıklığıyla (çekimler) `now` anında bilinen en yeni değer ve yaşı (sn)."""
        i = bisect.bisect_right(self.fetches, (now, float("inf"))) - 1
        if i < 0:
            return None, None
        slot = self.fetches[i][1]
        return self.series.get(slot), now - slot


def typical(ti, before_day):
    """(gün tipi, gün içi 5 dk dilim) → `before_day`dan önceki günlerdeki medyan indeks."""
    import collections
    import statistics
    from .priors import day_type
    g = collections.defaultdict(list)
    for t, v in ti.series.items():
        lt = datetime.fromtimestamp(t, IST)
        if lt.date().isoformat() < before_day:
            g[(day_type(lt.date()), lt.hour * 12 + lt.minute // 5)].append(v)
    return {k: statistics.median(v) for k, v in g.items() if len(v) >= 2}
