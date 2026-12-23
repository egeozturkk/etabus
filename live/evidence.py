"""Hat çağrısı kanıtı: GetHatOtoKonum yanıtlarından kapı no → (hat, güzergah, görülme anı).

14–20 Ekim ölçümü (26 bin taze gözlem, arşive karşı): çağrıdaki hat o an %99,7 doğru (güzergah ve yön %99),
1 saat sonra %99,0, 3 saat sonra %97,7, 6 saat sonra %96,3 — normal otobüsler gün içinde hat değiştirmiyor
(ardışık görev aynı hat %98). Metrobüs araçları değiştiriyor (%54), onlarda kanıt kısa ömürlü.

Kaynak: canlıda toplayıcının tuttuğu data/state/vehicle_line_map.json (değiştikçe yeniden okunur), tekrar
oynatmada günün ham hat çağrısı kaydı (data/raw/line_positions/<gün>.jsonl.gz; çekim anına kadar olanlar).
"""
import gzip
import json
import os
from datetime import datetime

from matching.fleet import IST

MAX_AGE = 3 * 3600  # sn
METROBUS_MAX_AGE = 1200  # sn; Metrobüs araçları gün içinde hat değiştirir
VARIANT_MAX_AGE = 1200  # sn; güzergah (yön) her seferde değişir: sadece taze kanıt varyant seçer
STALE_POSITION = 600  # sn; çağrı anında konumu bundan eski araç kanıt sayılmaz


def _ts(s):
    try:
        return datetime.strptime(s, "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST).timestamp()
    except (TypeError, ValueError):
        return None


class LineEvidence:
    def __init__(self, map_path=None, raw_path=None, metrobus_lines=frozenset()):
        self.map_path, self.metrobus = map_path, metrobus_lines
        self.obs = {}  # kapı no → (görülme anı, hat, güzergah)
        self._mtime = None
        self._raw, self._i = [], 0
        if raw_path and os.path.exists(raw_path):
            with gzip.open(raw_path, "rt", encoding="utf-8") as f:
                for line in f:
                    try:
                        r = json.loads(line)
                    except ValueError:
                        break
                    if r.get("ok") and isinstance(r.get("payload"), list):
                        self._raw.append((datetime.fromisoformat(r["fetched_at_utc"]).timestamp(), r["payload"]))
            self._raw.sort(key=lambda x: x[0])

    def add(self, kapino, line, code, t):
        cur = self.obs.get(kapino)
        if kapino and line and t is not None and (cur is None or t > cur[0]):
            self.obs[kapino] = (t, line, code)

    def refresh(self, now):
        """Tekrar oynatmada `now`a kadarki çağrılar; canlıda değiştiyse eşleme dosyası."""
        while self._i < len(self._raw) and self._raw[self._i][0] <= now:
            fetched, payload = self._raw[self._i]
            for x in payload:
                t = _ts(x.get("son_konum_zamani"))
                if t is not None and fetched - t <= STALE_POSITION:
                    self.add(x.get("kapino"), x.get("hatkodu"), x.get("guzergahkodu"), t)
            self._i += 1
        if self.map_path:
            try:
                m = os.path.getmtime(self.map_path)
                if m != self._mtime:
                    with open(self.map_path, encoding="utf-8") as f:
                        data = json.load(f)
                    self._mtime = m
                    for k, x in data.items():
                        t, seen = _ts(x.get("son_konum_zamani")), x.get("seen_at_utc")
                        if t is None or not seen or datetime.fromisoformat(seen).timestamp() - t > STALE_POSITION:
                            continue
                        self.add(k, x.get("hatkodu"), x.get("guzergahkodu"), t)
            except (OSError, ValueError):
                pass  # toplayıcı o an yazıyor olabilir: bir sonraki adımda

    def line(self, kapino, now):
        """Geçerli kanıt varsa hat."""
        o = self.obs.get(kapino)
        if o is None or o[0] > now:
            return None
        limit = METROBUS_MAX_AGE if o[1] in self.metrobus else MAX_AGE
        return o[1] if now - o[0] <= limit else None

    def variant(self, kapino, now):
        o = self.obs.get(kapino)
        return o[2] if o is not None and 0 <= now - o[0] <= VARIANT_MAX_AGE else None
