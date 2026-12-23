"""Küçük kalıcı durum dosyaları (atomik yazma)."""
import json
import os
import threading


def write_json_atomic(path: str, obj, indent=1):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(obj, f, ensure_ascii=False, indent=indent)
    os.replace(tmp, path)


def read_json(path: str, default):
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (FileNotFoundError, ValueError):
        return default


class StreamState:
    """Akış başına kalıcı durum (son başarı, yapılan günler, rotasyon konumu...)."""

    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._data = read_json(path, {})

    def get(self, stream: str) -> dict:
        with self._lock:
            return dict(self._data.get(stream, {}))

    def update(self, stream: str, **kv):
        with self._lock:
            self._data.setdefault(stream, {}).update(kv)
            write_json_atomic(self.path, self._data)


class VehicleLineMap:
    """kapino -> (hatkodu, guzergahkodu, yon, görülme zamanı). Hat bazlı çağrılardan beslenir."""

    def __init__(self, path: str):
        self.path = path
        self.data = read_json(path, {})

    def update(self, rows, seen_at_utc: str) -> int:
        n = 0
        for r in rows if isinstance(rows, list) else []:
            k = r.get("kapino")
            if not k:
                continue
            self.data[k] = {
                "hatkodu": r.get("hatkodu"),
                "guzergahkodu": r.get("guzergahkodu"),
                "yon": r.get("yon"),
                "son_konum_zamani": r.get("son_konum_zamani"),
                "seen_at_utc": seen_at_utc,
            }
            n += 1
        if n:
            write_json_atomic(self.path, self.data)
        return n
