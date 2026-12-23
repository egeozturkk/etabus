"""Eşleştiriciyi aynı günün görev arşiviyle ölçer: bütün araçlar, gün boyu, eşit aralıklı anlar.

Her araç için `step` dakikada bir an seçilir. O anda arşivde aktif bir görev varsa gerçek hat odur.
Yoksa araç seferde değildir (mola, boş gidiş, garaj); bu anlarda verilen etiket "hayalet" sayılır.
"""
import bisect
import collections
import json
import logging
import os
import re
from datetime import datetime, timedelta, timezone

from .fleet import IST, load_garages, load_tracks
from .badrec import Skipped, opt_str
from .history import active_lines, archive_path, garage_pools, load_archive_day, vehicle_history
from .departure import Schedule, cue_lines
from .match import MIN_STEP, decide, match
from .score import Model, candidates, features

log = logging.getLogger(__name__)
TODAY_MEMORY = 4 * 3600  # sn; bugün geometriyle alınan etiket bu kadar süre girdi olarak kullanılır
from .patterns import group_of

MS = re.compile(r"/Date\((-?\d+)\)/")


def _ts(v):
    m = MS.match(v or "")
    return int(m.group(1)) / 1000 if m else None


def load_tasks(path):
    """KapiNo -> [(başlangıç, bitiş, hat, durum)]; atanmamış (B) ve iptal (I) hariç."""
    from .history import task_windows
    out = collections.defaultdict(list)
    skipped = Skipped()
    # Hat kodu pencere kurulmadan denetlenir (eksik ya da metin/boş olmayan hat bozuk; komşu görevin bitişine sınır
    # olmasın): sıralamada metinle karşılaştırılamaz.
    for r, a, b, _fix in task_windows(load_archive_day(path), skipped=skipped,
                                      valid=lambda r: opt_str(r["SHATKODU"])):
        out[r["SKAPINUMARA"]].append((a, b, r["SHATKODU"], r.get("SGOREVDURUM")))
    skipped.report(log, path)
    for v in out.values():
        v.sort()
    return out


def fetch_range(path):
    """Filo kaydının ilk ve son çekim zamanı (konum zamanları bayat olabileceği için bunlar kullanılır)."""
    import gzip
    import json
    first = last = None
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            try:
                t = datetime.fromisoformat(json.loads(line)["fetched_at_utc"]).timestamp()
            except ValueError:
                break
            first = first or t
            last = t
    return first, last


def moving_all(track):
    pts = []
    for t, x, y in track:
        if pts and (x - pts[-1][1]) ** 2 + (y - pts[-1][2]) ** 2 < MIN_STEP ** 2:
            continue
        pts.append((t, x, y))
    return pts


def evaluate(a, index):
    day = a.date.replace("-", "")
    fleet_path = os.path.join(a.raw, "fleet", f"{a.date}.jsonl.gz")
    tracks = load_tracks(fleet_path)
    tasks = load_tasks(archive_path(a.archive, day))
    hist = vehicle_history(a.archive, a.date, a.history_days)
    garage_of = load_garages(fleet_path)
    pools = garage_pools(a.archive, a.date, garage_of, a.history_days)
    prev = archive_path(a.archive, (datetime.strptime(day, "%Y%m%d") - timedelta(days=1)).strftime("%Y%m%d"))
    active = active_lines(prev)
    ops = {}
    from .patterns import operators
    ops = operators(fleet_path)
    schedule = Schedule(a.archive, a.date)
    model = Model.load(a.model) if a.model else None
    if schedule:
        print(f"planlı kalkış: {schedule.n_days} gün, {len(schedule.slots)} güzergah")
    t_first, t_last = fetch_range(fleet_path)
    geo_lines = {r.line for r in index.routes}
    print(f"filo {len(tracks)} araç, {datetime.fromtimestamp(t_first, IST):%H:%M}–"
          f"{datetime.fromtimestamp(t_last, IST):%H:%M}; arşivde {len(tasks)} araç")

    dump = open(a.dump, "w") if a.dump else None  # model eğitimi için aday özellikleri
    stats = collections.defaultdict(collections.Counter)  # anahtar -> sayaçlar
    W = a.window * 60
    vehicles = sorted(set(tracks) & set(tasks))
    if a.sample < 1:
        vehicles = vehicles[:: int(round(1 / a.sample))]
    for vi, k in enumerate(vehicles):
        pts = moving_all(tracks[k])
        if len(pts) < 2:
            continue
        times = [p[0] for p in pts]
        near = [index.near(x, y) for _, x, y in pts]
        byday = {d: hist[k].most_common(1)[0][0] for d in ["_"]} if k in hist else {}
        grp = group_of(k, {**{str(i): l for i, (_, _, l, _) in enumerate(tasks[k])}}, ops) or "?"
        h = hist.get(k, {})
        pool = pools.get(garage_of.get(k))
        tk = tasks[k]
        starts = [t[0] for t in tk]
        t = (t_first // (a.step * 60) + 1) * a.step * 60 + W  # tam pencere olan ilk an
        recent = []  # son kararlar (tutarlılık şartı için)
        today = None  # (hat, zaman): bugün sadece geometriyle verilen son etiket
        while t <= t_last:
            j1 = bisect.bisect_right(times, t)
            j0 = bisect.bisect_left(times, t - W)
            i = bisect.bisect_right(starts, t) - 1
            cur = tk[i] if i >= 0 and tk[i][0] <= t <= tk[i][1] else None
            # Seferler arası: önceki ve sonraki görevin hattı (90 dk içinde)
            nb = set()
            if cur is None:
                if i >= 0 and t - tk[i][1] <= 5400:
                    nb.add(tk[i][2])
                if i + 1 < len(tk) and tk[i + 1][0] - t <= 5400:
                    nb.add(tk[i + 1][2])
            hour = datetime.fromtimestamp(t, IST).hour
            keys = ["toplam", f"grup:{grp}", f"saat:{hour:02d}"]
            if cur:
                mins = (t - cur[0]) / 60
                keys.append("sefer dk:" + ("00-10" if mins < 10 else "10-20" if mins < 20 else "20-40" if mins < 40 else "40+"))
            n = j1 - j0
            if n < a.min_points:
                outcome = "az hareket"
                recent = []
            else:
                r = match(index, pts[j0:j1], near=near[j0:j1])
                dep = cue_lines(index, schedule, pts[j0:j1], near[j0:j1]) if schedule else None
                tl = today[0] if today and t - today[1] <= TODAY_MEMORY else None
                line, why = decide(r, h, active, pool, geo_lines)
                base = (line, why)
                if why == "geometri":
                    today = (line, t)
                feats = features(r, candidates(r, active), h, pool, tl, dep, geo_lines) if model or dump else None
                if model and line:
                    x = dict(feats).get(line)
                    if x is None or model.prob(x) < a.veto:
                        line, why = None, "model veto"
                if dump:
                    dump.write(json.dumps({"k": k, "t": t, "truth": cur[2] if cur else None, "nb": sorted(nb),
                                           "base": base, "c": feats}, ensure_ascii=False) + "\n")
                recent = (recent + [line])[-a.confirm:]
                if a.confirm > 1 and (len(recent) < a.confirm or len(set(recent)) > 1):
                    line, why = None, "tutarsız"
                if cur is None:
                    if not line:
                        outcome = "seferde değil: sustu"
                    elif line in nb:
                        outcome = "seferde değil: komşu seferin hattı"
                    else:
                        outcome = "seferde değil: başka hat (hayalet)"
                elif line is None:
                    outcome = "karar yok"
                else:
                    outcome = "doğru" if line == cur[2] else "yanlış"
                    stats[f"neden:{why}"][outcome] += 1
                    stats[f"neden:{why}"]["seferde"] += 1
                    if outcome == "yanlış":
                        prev_line = tk[i - 1][2] if i > 0 else None
                        stats["karışan"][f"{cur[2]}→{line} ({why})"] += 1
                        stats["yanlış türü"]["önceki seferin hattı" if line == prev_line else
                                             ("geçmişte var" if line in h else "diğer")] += 1
            if cur is not None or n >= a.min_points:
                for kk in keys:
                    stats[kk][outcome] += 1
                    stats[kk]["seferde" if cur else "seferde değil"] += 1
            t += a.step * 60
        if a.verbose and vi % 500 == 0:
            print(f"  {vi}/{len(vehicles)} araç")
    if dump:
        dump.close()
    report(stats)
    return stats


def report(stats):
    def line(name, c):
        on = c["seferde"]
        lab = c["doğru"] + c["yanlış"]
        ghost_base = (c["seferde değil: başka hat (hayalet)"] + c["seferde değil: komşu seferin hattı"]
                      + c["seferde değil: sustu"])
        return (f"  {name:16} seferde {on:6} | etiket %{100 * lab / max(on, 1):4.0f}  isabet "
                f"%{100 * c['doğru'] / max(lab, 1):5.1f}  yanlış %{100 * c['yanlış'] / max(on, 1):4.1f}  "
                f"az hareket %{100 * c['az hareket'] / max(on + ghost_base, 1):3.0f} | sefer dışı {ghost_base:5}: "
                f"komşu hat %{100 * c['seferde değil: komşu seferin hattı'] / max(ghost_base, 1):3.0f}  "
                f"hayalet %{100 * c['seferde değil: başka hat (hayalet)'] / max(ghost_base, 1):3.0f}")
    print(line("toplam", stats["toplam"]))
    print("  yanlış türü:", dict(stats["yanlış türü"]))
    print("  en sık karışan (gerçek→tahmin):", stats["karışan"].most_common(25))
    for prefix in ("neden:", "grup:", "sefer dk:", "saat:"):
        print()
        for k in sorted(x for x in stats if x.startswith(prefix)):
            print(line(k[len(prefix):], stats[k]))
