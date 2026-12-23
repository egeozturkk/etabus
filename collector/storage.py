"""Ham kayıt: data/raw/<akış>/<YYYY-MM-DD>.jsonl.gz.

Her satır {fetched_at_utc, params, ok, payload | error}. Dosya gzip ekleme modunda yazılır
(çok üyeli gzip); `gzip.open` hepsini tek akış olarak okur.
"""
import datetime as dt
import gzip
import json
import os
import re
import threading
import time

from .timeutil import ist_date, iso_utc, now_utc


class RawWriter:
    def __init__(self, data_dir: str):
        self.root = os.path.join(data_dir, "raw")
        self._lock = threading.Lock()

    def path(self, stream: str, day: str) -> str:
        return os.path.join(self.root, stream, f"{day}.jsonl.gz")

    def write(self, stream: str, params: dict, *, payload=None, error: str | None = None,
              fetched_at=None) -> str:
        fetched_at = fetched_at or now_utc()
        rec = {"fetched_at_utc": iso_utc(fetched_at), "params": params, "ok": error is None}
        if error is None:
            rec["payload"] = payload
        else:
            rec["error"] = error
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
        path = self.path(stream, ist_date(fetched_at))
        with self._lock:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with gzip.open(path, "at", encoding="utf-8") as f:
                f.write(line)
        return path


_FETCHED_AT = re.compile(r'"fetched_at_utc":\s*"([^"]+)"')


def recent_fetch_times(data_dir: str, streams, since: float) -> list[float]:
    """Verilen akışların bugünkü/dünkü dosyalarından `since` sonrası çekim zamanları.

    Satırın tamamını JSON olarak açmadan sadece baştaki zaman damgasını okur (filo satırları ~1 MB).
    """
    days = {ist_date(dt.datetime.fromtimestamp(t, dt.timezone.utc)) for t in (since, time.time())}
    out = []
    for stream in streams:
        for day in days:
            path = os.path.join(data_dir, "raw", stream, f"{day}.jsonl.gz")
            if not os.path.exists(path):
                continue
            with gzip.open(path, "rt", encoding="utf-8") as f:
                try:
                    for line in f:
                        m = _FETCHED_AT.search(line, 0, 200)
                        if m:
                            t = dt.datetime.fromisoformat(m.group(1)).timestamp()
                            if t > since:
                                out.append(t)
                except (EOFError, gzip.BadGzipFile):
                    pass
    return out


def read_records(path: str):
    """Bir günlük dosyadaki kayıtları sırayla döndürür. Yarım kalmış son üye sessizce atlanır."""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        try:
            for line in f:
                if line.strip():
                    yield json.loads(line)
        except (EOFError, gzip.BadGzipFile):
            return
