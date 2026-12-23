"""Geçmiş günlerin görev arşivini (ibb360 GetIettArsivGorev_json) tek seferlik çeker.

Her gün data/archive/YYYYMMDD.json.gz olarak saklanır (yanıttaki JSON listesi). Var olan gün atlanır.
ibb360, SeferGerceklesme'nin saatlik bütçesini kullanmaz; yine de istekler `--interval` arayla atılır
ve ilk hatada ya da limit işaretinde durulur.

    python3 scripts/backfill_archive.py --data-dir data --days 56 [--probe]
"""
import argparse
import datetime as dt
import gzip
import json
import logging
import os
import sys
import time

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

from collector.budget import Budget  # noqa: E402
from collector.http import LimitExceeded  # noqa: E402
from collector.soap import SoapClient  # noqa: E402
from collector.timeutil import IST, now_utc  # noqa: E402

log = logging.getLogger("backfill")


def main():
    p = argparse.ArgumentParser()
    p.add_argument("--data-dir", default="data")
    p.add_argument("--base-url", default="https://api.ibb.gov.tr/iett")
    p.add_argument("--days", type=int, default=56, help="dünden geriye kaç gün")
    p.add_argument("--interval", type=float, default=120)
    p.add_argument("--probe", action="store_true", help="sadece en eski günü dene")
    p.add_argument("--date", action="append", help="belirli gün(ler), YYYYMMDD; --days yerine")
    p.add_argument("--start", help="aralık başı YYYYMMDD (--end ile); --days yerine")
    p.add_argument("--end", help="aralık sonu YYYYMMDD (dahil)")
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")

    out_dir = os.path.join(a.data_dir, "archive")
    os.makedirs(out_dir, exist_ok=True)
    state_dir = os.path.join(a.data_dir, "state")
    # ibb360 bütçesiz; ayrı dosya, toplayıcının bütçe dosyasına dokunmamak için.
    budget = Budget(os.path.join(state_dir, "backfill_budget.json"), 0)
    soap = SoapClient(a.base_url, state_dir, budget, timeout=180,
                      fallback_wsdl_dir=os.path.join(REPO, "docs", "wsdl"))
    today = now_utc().astimezone(IST).date()
    if a.start and a.end:
        s0, s1 = (dt.datetime.strptime(x, "%Y%m%d").date() for x in (a.start, a.end))
        a.date = [(s0 + dt.timedelta(days=i)).strftime("%Y%m%d") for i in range((s1 - s0).days + 1)]
    dates = a.date or [(today - dt.timedelta(days=k)).strftime("%Y%m%d") for k in range(a.days, 0, -1)]
    if a.probe:
        dates = dates[:1]
    calls = 0
    for d in dates:
        path = os.path.join(out_dir, f"{d}.json.gz")
        if os.path.exists(path):
            continue
        if calls:
            time.sleep(a.interval)
        calls += 1
        t0 = time.time()
        try:
            rows = soap.call("ibb360", "GetIettArsivGorev_json", d)
        except LimitExceeded as e:
            log.error("limit işareti, duruluyor: %s", e)
            return 2
        except Exception as e:  # noqa: BLE001 — tek seferlik betik: ilk hatada dur
            log.error("%s: %s; duruluyor", d, e)
            return 1
        n = len(rows) if isinstance(rows, list) else 0
        log.info("%s: %d kayıt (%.0f sn)", d, n, time.time() - t0)
        if not n:
            continue  # boş günü kaydetme; tekrar denenebilsin
        tmp = path + ".tmp"
        with gzip.open(tmp, "wt", encoding="utf-8") as f:
            json.dump(rows, f, ensure_ascii=False)
        os.replace(tmp, path)
    log.info("bitti: %d istek", calls)
    return 0


if __name__ == "__main__":
    sys.exit(main())
