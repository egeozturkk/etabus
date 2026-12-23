"""`stats`: bir günün ham dosyalarından özet ve bütçe doğrulaması."""
import bisect
import collections
import datetime as dt
import glob
import os

from .storage import read_records
from .timeutil import IST

BUDGETED = ("fleet", "line_positions")


def _t(rec) -> dt.datetime:
    return dt.datetime.fromisoformat(rec["fetched_at_utc"])


def max_in_window(times: list[float], window: float = 3600) -> int:
    """Herhangi bir `window` saniyelik pencerede en fazla kaç çağrı var."""
    times = sorted(times)
    best = 0
    for i, t in enumerate(times):
        j = bisect.bisect_left(times, t + window)
        best = max(best, j - i)
    return best


def summarize(data_dir: str, day: str) -> dict:
    out = {"date": day, "streams": {}}
    budget_times = []
    hourly = collections.Counter()
    for path in sorted(glob.glob(os.path.join(data_dir, "raw", "*", f"{day}.jsonl.gz"))):
        stream = os.path.basename(os.path.dirname(path))
        n = ok = 0
        first = last = None
        vehicles = set()
        positions = 0
        for rec in read_records(path):
            n += 1
            ok += rec.get("ok", False)
            t = _t(rec)
            first = t if first is None or t < first else first
            last = t if last is None or t > last else last
            if stream in BUDGETED:
                budget_times.append(t.timestamp())
                hourly[t.astimezone(IST).hour] += 1
            if stream == "fleet" and rec.get("ok") and isinstance(rec.get("payload"), list):
                positions += len(rec["payload"])
                vehicles.update(r.get("KapiNo") for r in rec["payload"])
        s = {"records": n, "ok": ok, "errors": n - ok,
             "first": first.astimezone(IST).strftime("%H:%M:%S") if first else None,
             "last": last.astimezone(IST).strftime("%H:%M:%S") if last else None}
        if stream == "fleet":
            s.update(unique_vehicles=len(vehicles - {None}), positions=positions)
        out["streams"][stream] = s
    out["sefer_gerceklesme_calls"] = len(budget_times)
    out["max_calls_in_any_60min"] = max_in_window(budget_times)
    out["calls_by_hour"] = dict(sorted(hourly.items()))
    return out


IBB_LIMIT = 100  # İETT Web Servis Kullanım Dokümanı v1.5


def print_summary(s: dict, max_per_hour: int):
    print(f"Tarih: {s['date']}")
    for name, v in s["streams"].items():
        extra = ""
        if name == "fleet":
            extra = f"  tekil araç {v['unique_vehicles']}, konum {v['positions']}"
        print(f"  {name:18} {v['records']:5} kayıt ({v['errors']} hata)  {v['first']}–{v['last']}{extra}")
    peak = s["max_calls_in_any_60min"]
    if peak > IBB_LIMIT:
        flag = f"İBB LİMİTİ ({IBB_LIMIT}) AŞILDI"
    elif peak > max_per_hour:
        flag = f"İBB limiti içinde, ama bugünkü --max-per-hour ({max_per_hour}) üstünde (sınır gün içinde değişmiş olabilir)"
    else:
        flag = "OK"
    print(f"SeferGerceklesme çağrısı: {s['sefer_gerceklesme_calls']}; "
          f"herhangi 60 dk'da en fazla {peak} (bizim sınır {max_per_hour}, İBB {IBB_LIMIT}) → {flag}")
    print("Saatlik:", " ".join(f"{h:02d}:{c}" for h, c in s["calls_by_hour"].items()))
