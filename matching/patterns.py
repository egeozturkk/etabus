"""Araç→hat düzeni: çok günlük görev arşivinden tahmin yöntemlerinin doğruluğu ve döngü taraması.

    python3 -m matching patterns --fleet data/vm/raw/fleet/2026-10-13.jsonl.gz
"""
import collections
import gzip
import json
import logging
import os
import re
import statistics
from datetime import date, timedelta

from .badrec import BAD_RECORD, Skipped
from .history import archive_path, load_archive_day

log = logging.getLogger(__name__)


def main_lines(archive_dirs, days: list[str]) -> dict[str, dict[str, str]]:
    """KapiNo -> {gün: o gün en çok görev yaptığı hat}. İptal/atanmamış görevler sayılmaz."""
    out: dict[str, dict[str, str]] = collections.defaultdict(dict)
    for d in days:
        p = archive_path(archive_dirs, d)
        if not p:
            continue
        cnt: dict[str, collections.Counter] = collections.defaultdict(collections.Counter)
        skipped = Skipped()
        for r in load_archive_day(p):
            # Bozuk kayıt (sözlük değil, hat yok, kapı no/hat anahtar olamaz) yalnız kendisi atlanır.
            try:
                k = r.get("SKAPINUMARA")
                if not k or r.get("SGOREVDURUM") in ("I", "B"):
                    continue
                kv = (k, r["SHATKODU"])
                hash(kv)
            except BAD_RECORD:
                skipped.add(r)
                continue
            cnt[k][kv[1]] += 1
        skipped.report(log, p)
        for k, c in cnt.items():
            out[k][d] = c.most_common(1)[0][0]
    return out


def operators(fleet_path: str) -> dict[str, str]:
    with gzip.open(fleet_path, "rt", encoding="utf-8") as f:
        payload = json.loads(f.readline())["payload"]
    out, skipped = {}, Skipped()
    for v in payload:
        try:
            if v.get("KapiNo"):
                out[v["KapiNo"]] = v.get("Operator") or ""
        except BAD_RECORD:
            skipped.add(v)
    skipped.report(log, fleet_path, "filo")
    return out


def group_of(kapino, byday, ops):
    if sum(l.startswith("34") for l in byday.values()) >= len(byday) / 2:
        return "metrobüs"
    op = ops.get(kapino)
    if op is None:
        return None
    return "İETT" if op == "İETT" else "özel"


def analyze(archive_dirs, fleet_path, start: str, end: str, min_history=21):
    d0, d1 = date.fromisoformat(start), date.fromisoformat(end)
    days = [(d0 + timedelta(days=i)).strftime("%Y%m%d") for i in range((d1 - d0).days + 1)]
    days = [d for d in days if archive_path(archive_dirs, d)]
    print(f"arşiv: {len(days)} gün ({days[0]}–{days[-1]})")
    main = main_lines(archive_dirs, days)
    ops = operators(fleet_path)
    groups = {k: group_of(k, b, ops) for k, b in main.items()}
    idx = {d: i for i, d in enumerate(days)}

    # 1) Tahmin yöntemleri (en az `min_history` günlük geçmişi olan günler için)
    preds = collections.defaultdict(collections.Counter)
    for k, byday in main.items():
        g = groups[k]
        if not g:
            continue
        for d, truth in byday.items():
            i = idx[d]
            if i < min_history:
                continue
            past = [(days[j], byday[days[j]]) for j in range(i - min_history, i) if days[j] in byday]
            if not past:
                continue
            lines = [l for _, l in past]
            wd = date.fromisoformat(f"{d[:4]}-{d[4:6]}-{d[6:]}").weekday()
            same_wd = [l for dd, l in past
                       if date.fromisoformat(f"{dd[:4]}-{dd[4:6]}-{dd[6:]}").weekday() == wd]
            cands = {
                "dün": byday.get(days[i - 1]),
                "7 gün önce": byday.get(days[i - 7]) if i >= 7 else None,
                "14 gün önce": byday.get(days[i - 14]) if i >= 14 else None,
                "son 7 günün en sık hattı": _mode([byday[days[j]] for j in range(max(0, i - 7), i) if days[j] in byday]),
                f"son {min_history} günün en sık hattı": _mode(lines),
                "aynı haftagününün en sık hattı": _mode(same_wd),
            }
            c = preds[g]
            c["n"] += 1
            for name, p in cands.items():
                c[name] += p == truth
            c[f"son {min_history} günde yapılmış"] += truth in set(lines)
    for g in ("özel", "İETT", "metrobüs"):
        c = preds.get(g)
        if not c:
            continue
        print(f"\n{g} ({c['n']} araç-gün)")
        for name, v in c.items():
            if name != "n":
                print(f"  {name:32} %{100 * v / c['n']:5.1f}")

    # 2) Döngü taraması: gecikme L gün için aynı hat oranı
    print("\naynı hat oranı, gün gecikmesine göre (döngü varsa tepe görünür):")
    lags = list(range(1, min(29, len(days))))
    print("  gecikme  " + " ".join(f"{L:>4}" for L in lags))
    for g in ("özel", "İETT", "metrobüs"):
        row = []
        for L in lags:
            n = s = 0
            for k, byday in main.items():
                if groups[k] != g:
                    continue
                for d, l in byday.items():
                    i = idx[d]
                    if i >= L and days[i - L] in byday:
                        n += 1
                        s += byday[days[i - L]] == l
            row.append(100 * s / n if n else float("nan"))
        print(f"  {g:8} " + " ".join(f"{v:4.0f}" for v in row))


def _mode(xs):
    return collections.Counter(xs).most_common(1)[0][0] if xs else None
