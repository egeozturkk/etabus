"""Planlı tarifenin (canlı veri yokken MOTIS'in gösterdiği saatler) gerçek durak geçişlerine yakınlığı.

Test gününün her görevi için planlı kalkışından sefer kimliği kurulur (<güzergah>_<I|C|P>_<HHMM>), tarifedeki
durak saatleri gerçek geçişlerle karşılaştırılır:
- planlıya göre: tarifenin gösterdiği saat − gerçek geçiş (kullanıcının gördüğü);
- gerçek kalkışa göre: tarife saatleri gerçek kalkış kadar kaydırılır (kalkış gecikmesi ayrılır, yol süresi
  hatası kalır).
Ara saatleri boş tarifede (İBB şablonu) saatler zamanlı duraklar arasında durak sırasına göre doğrusal.

    python3 -m eta evaluate-schedule --gtfs eski.zip yeni.zip --passings 2026-10-15.csv.gz --archive data/archive
"""
import collections
import csv
import gzip
import io
import logging
import os
import re
import statistics
import zipfile
from datetime import datetime

from matching.fleet import IST
from matching.badrec import BAD_RECORD, Skipped, not_task
from matching.history import archive_path, load_archive_day

from gtfsprep.service_day import service_type

MS = re.compile(r"/Date\((-?\d+)\)/")
BUCKETS = [(0, 15), (15, 30), (30, 60), (60, 240)]
log = logging.getLogger(__name__)


def _ts(v):
    m = MS.match(v or "")
    return int(m.group(1)) / 1000 if m else None


def tasks(path):
    out, skipped = {}, Skipped()
    rows = load_archive_day(path)
    used = 0
    for r in rows:
        # Bozuk kayıt (sözlük değil, zaman metin değil/taşar, güzergah kodu yok) yalnız kendisi atlanır.
        try:
            if r.get("SGOREVDURUM") in ("I", "B"):
                continue
            a, p = _ts(r.get("DTBASLAMAZAMANI")), _ts(r.get("DTPLANLANANBASLANGICZAMANI"))
            if a is None or p is None:
                continue
            lt = datetime.fromtimestamp(p, IST)
            tid = f"{r['SGUZERGAHKODU']}_{service_type(lt.date())}_{lt.hour:02d}{lt.minute:02d}"
        except BAD_RECORD:
            skipped.add(r)
            continue
        out[str(r.get("NARSIVGOREVID") or r.get("ID"))] = (tid, p, a)
        used += 1
    skipped.tally(rows, used, not_task)
    skipped.report(log, path)
    return out


def schedule(gtfs, wanted):
    """trip_id → [(durak kodu, gün başından sn)] (boş saatler doğrusal doldurulmuş)."""
    z = zipfile.ZipFile(gtfs)
    code = {r["stop_id"]: r["stop_code"] for r in csv.DictReader(io.TextIOWrapper(z.open("stops.txt"), "utf-8-sig"))}
    rows = collections.defaultdict(list)
    for r in csv.DictReader(io.TextIOWrapper(z.open("stop_times.txt"), "utf-8-sig")):
        if r["trip_id"] in wanted:
            t = r["departure_time"]
            sec = None if not t else int(t[:2]) * 3600 + int(t[3:5]) * 60 + int(t[6:8])
            rows[r["trip_id"]].append((int(r["stop_sequence"]), code.get(r["stop_id"]), sec))
    out = {}
    for tid, lst in rows.items():
        lst.sort()
        times = [s for _, _, s in lst]
        known = [i for i, s in enumerate(times) if s is not None]
        for a, b in zip(known, known[1:]):
            for i in range(a + 1, b):
                times[i] = times[a] + (times[b] - times[a]) * (i - a) / (b - a)
        out[tid] = [(c, t) for (_, c, _), t in zip(lst, times) if t is not None]
    return out


def evaluate(gtfs_paths, passings_path, archive_dirs, report=None, summary=None, labels=None):
    """labels: her tarife için kısa ad (özet tablosunun sütun öneki); report/summary verilirse dosyaya yazar."""
    day = passings_path.rsplit("/", 1)[-1][:10]
    tk = tasks(archive_path(archive_dirs, day.replace("-", "")))
    trips = collections.defaultdict(list)
    with gzip.open(passings_path, "rt", newline="") as f:
        for r in csv.DictReader(f):
            if r["task"] in tk:
                trips[r["task"]].append((int(r["seq"]), r["stop"], int(r["t"])))
    wanted = {tk[t][0] for t in trips}
    midnight = datetime.fromisoformat(day).replace(tzinfo=IST).timestamp()
    lines = [f"Planlı tarife ölçümü {day}: {len(trips)} görev, {len(wanted)} sefer kimliği"]
    row = {"date": day}
    for gi, g in enumerate(gtfs_paths):
        label = labels[gi] if labels else g.rsplit("/", 1)[-1]
        sch = schedule(g, wanted)
        errs = collections.defaultdict(list)
        found = 0
        for task, ps in trips.items():
            tid, planned, actual_dep = tk[task]
            s = sch.get(tid)
            if not s:
                continue
            found += 1
            pos = {}
            for c, t in s:
                pos.setdefault(c, t)
            for _, stop, t in sorted(ps):
                if stop not in pos:
                    continue
                st = midnight + pos[stop]
                el = (t - actual_dep) / 60
                for lo, hi in BUCKETS:
                    if lo <= el < hi:
                        errs[("planlıya göre", lo, hi)].append(st - t)
                        errs[("gerçek kalkışa göre", lo, hi)].append(st - planned + actual_dep - t)
        lines.append(f"\n{label}: tarifede bulunan görev {found}/{len(trips)}")
        for kind in ("planlıya göre", "gerçek kalkışa göre"):
            for lo, hi in BUCKETS:
                e = errs.get((kind, lo, hi))
                if not e:
                    continue
                ab = [abs(x) for x in e]
                q = statistics.quantiles(ab, n=10)
                lines.append(f"  {kind:20} kalkıştan {lo:3}-{hi:<3} dk  n {len(e):8}  ort. mutlak "
                             f"{statistics.mean(ab) / 60:5.1f} dk  p90 {q[8] / 60:5.1f}  "
                             f"sapma medyan {statistics.median(e) / 60:+5.1f}")
                if kind == "planlıya göre":
                    row[f"{label}_mae_{lo}_{hi}"] = round(statistics.mean(ab) / 60, 2)
                    row[f"{label}_bias_{lo}_{hi}"] = round(statistics.median(e) / 60, 2)
    text = "\n".join(lines)
    print(text)
    if summary:
        import os
        rows = list(csv.DictReader(open(summary))) if os.path.exists(summary) else []
        rows = [r for r in rows if r["date"] != day] + [row]
        cols = list(dict.fromkeys(k for r in rows for k in r))

        def write_summary(f):  # oku-değiştir-yaz: yarıda ölürse bütün geçmiş kaybolmasın
            w = csv.DictWriter(f, fieldnames=cols)
            w.writeheader()
            w.writerows(sorted(rows, key=lambda r: r["date"]))
        _write_atomic(summary, write_summary)
    if report:  # en son: gece işi bu dosyayı "adım tamam" sayıyor, özet satırı yazılmadan görünmemeli
        _write_atomic(report, lambda f: f.write(text + "\n"))
    return row


def _write_atomic(path, write):
    """`write(f)` geçici dosyaya yazar, sonra os.replace; yarıda kalırsa eski dosya yerinde kalır."""
    tmp = path + ".tmp"
    try:
        with open(tmp, "w", newline="") as f:
            write(f)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise
