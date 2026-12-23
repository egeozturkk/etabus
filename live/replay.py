"""Kaydedilmiş bir günü dakika dakika canlı motordan geçirip tahminleri o günün durak geçişleriyle ölçer.

Doğru cevap: görev arşivinden çıkarılmış durak geçişleri (passing/; o gün için ertesi sabah bilinir). Motor
arşivi görmez; etiket, güzergah ve sefer başı izden çıkar. Tahmin, motorun o anda bildiği her şeyle yapılır.

    python3 -m live replay --date 2026-10-15 --train-passings <13, 14 Ekim> --sample 0.2 --start 6 --end 22
"""
import bisect
import collections
import csv
import gzip
import json
import logging
import os
import statistics
import zlib
from datetime import date, datetime, timedelta

from eta.segments import Table
from eta.zones import load_stop_xy
from matching.departure import Schedule
from matching.fleet import IST, load_garages
from matching.badrec import BAD_RECORD, Skipped, not_task, opt_str
from matching.history import active_lines, archive_path, garage_pools, load_archive_day, vehicle_history
from matching.routes import load_routes
from matching.score import Model
from passing.stops import build

from .engine import METROBUS, METROBUS_LINES, Engine
from .evidence import LineEvidence
from .trips import Schedule as TripSchedule, assign, norm_code, reject_reason, same_trip

HORIZONS = [(0, 5), (5, 10), (10, 20), (20, 40), (40, 60)]
MATCH_DUMP = None  # --match-dump: sefer eşleşmesi özellikleri ve arşivden doğruluk (yayın kuralı öğrenmek için)
RESID_DUMP = None  # --resid-dump: (tahmin anı, gösterilen kalan süre, gerçek − tahmin) belirsizlik tablosu için
COVERAGE_DUMP = None  # --coverage-dump: seferdeki araçların etiket durumu (kapsama analizi)

log = logging.getLogger("live")


def load_context(a, index):
    fleet_path = os.path.join(a.raw, "fleet", f"{a.date}.jsonl.gz")
    garage_of = load_garages(fleet_path)
    # Dünün aktif hatları; dünün arşivi henüz gelmediyse (gece yarısı ile 04:30 arası) en yakın mevcut gün.
    prev = None
    for back in range(1, 4):
        prev = archive_path(a.archive, (date.fromisoformat(a.date) - timedelta(days=back)).strftime("%Y%m%d"))
        if prev:
            break
    return {
        "history": vehicle_history(a.archive, a.date, 7),
        "vehicle_codes": vehicle_history(a.archive, a.date, 7, key="SGUZERGAHKODU"),
        "garage_of": garage_of,
        "pools": garage_pools(a.archive, a.date, garage_of, 7),
        "active": active_lines(prev) if prev else None,
        "geo_lines": {r.line for r in index.routes},
        "schedule": Schedule(a.archive, a.date),
        "model": Model.load(a.model) if a.model else None,
        "veto": a.veto,
        "stop_xy": load_stop_xy(a.gtfs),  # yönlü bölge düzeltmesi
        # Hat çağrısı kanıtı: canlıda toplayıcının eşleme dosyası, tekrar oynatmada günün ham hat çağrıları.
        "evidence": LineEvidence(
            map_path=getattr(a, "live_map", None),
            raw_path=None if getattr(a, "live_map", None) else (
                getattr(a, "line_positions", None) or os.path.join(a.raw, "line_positions", f"{a.date}.jsonl.gz")),
            metrobus_lines=METROBUS_LINES) if not getattr(a, "no_evidence", False) else None,
    }


_TS_PREFIX = '{"fetched_at_utc":"'


def snapshots(path, since=None):
    """(fetched, payload) sırayla. `since` (datetime) öncesi satırlar JSON'a çözülmeden atlanır (satır ~1 MB;
    akşam ısınmasında günün tamamını çözmek ısınma süresinin büyük kısmıydı)."""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            if since is not None and line.startswith(_TS_PREFIX):
                try:
                    if datetime.fromisoformat(line[len(_TS_PREFIX):line.index('"', len(_TS_PREFIX))]) < since:
                        continue
                except ValueError:
                    pass
            try:
                rec = json.loads(line)
            except ValueError:
                break
            if rec.get("ok") and isinstance(rec.get("payload"), list):
                yield datetime.fromisoformat(rec["fetched_at_utc"]), rec["payload"]


def sampled(k, share):
    # str(): metin olmayan KapiNo burada düşürmez, Engine.ingest sayıp atlar
    return share >= 1 or zlib.crc32(str(k).encode()) % 1000 < share * 1000


def truth(path, gapped=None):
    """(kapı no, durak) → [(geçiş, hat, güzergah)] sıralı. Uzun konum boşluğundan ara değerle bulunan geçişler
    (eta.segments.MAX_GAP) gerçek varış sayılmaz. gapped (defaultdict(list)) verilirse bu geçişlerin saatleri aynı
    okumada oraya yazılır: (kapı no, durak) → [geçiş] sıralı (öz-ölçüm: filtreye takılan pay, filtresiz doğrulama)."""
    from eta.segments import MAX_GAP
    out = collections.defaultdict(list)
    with gzip.open(path, "rt", newline="") as f:
        for r in csv.DictReader(f):
            if int(r.get("gap") or 0) > MAX_GAP:
                if gapped is not None:
                    gapped[(r["vehicle"], r["stop"])].append(int(r["t"]))
                continue
            out[(r["vehicle"], r["stop"])].append((int(r["t"]), r["line"], r["route"]))
    for v in out.values():
        v.sort()
    if gapped:
        for v in gapped.values():
            v.sort()
    return out


def coverage_rows(eng, out, matched, tasks, now):
    """Arşive göre o an seferde olan her araç: etiket durumu, gerekçe ve hattın özellikleri (kapsama analizi)."""
    c = eng.ctx
    if not hasattr(eng, "_route_codes"):
        eng._route_codes = {r.code for r in eng.index.routes}
    for veh_id, lst in tasks.items():
        cur = [x for x in lst if x[0] <= now <= x[1]]
        if not cur:
            continue
        start, end, code, planned = cur[-1]
        line = code.split("_")[0]
        veh = eng.v.get(veh_id)
        last_age = now - veh.pts[-1][0] if veh and veh.pts else None
        n_win = sum(1 for p in veh.pts if p[0] >= now - 3600) if veh else 0
        if veh is None or last_age is None:
            state = "konum yok"
        elif last_age > 600:
            state = "konum bayat"
        elif veh.label is None:
            state = "etiketsiz: " + (veh.why or "?")
        elif veh.label != line and not (veh.label == METROBUS and line in METROBUS_LINES):
            state = "yanlış hat"
        elif veh_id not in out:
            state = "etiket doğru, tahmin yok: " + (getattr(veh, "skip", None) or "?")
        else:
            state = "tahmin var"
        m = matched.get(veh_id)
        h = c["history"].get(veh_id, {})
        pool = c["pools"].get(c["garage_of"].get(veh_id))
        COVERAGE_DUMP.append({
            "now": int(now), "vehicle": veh_id, "line": line, "route": norm_code(code), "state": state,
            "label": veh.label if veh else "", "since_start": int(now - start), "to_end": int(end - now),
            "last_age": int(last_age) if last_age is not None else "", "n_window": n_win,
            "line_geo": int(line in c["geo_lines"]) if c.get("geo_lines") is not None else "",
            "route_geo": int(norm_code(code) in eng._route_codes),
            "line_active": int(line in c["active"]) if c.get("active") is not None else "",
            "in_pool": int(line in pool) if pool else "", "hist_days": h.get(line, 0),
            "hist_lines": len(h), "trip": m[0] if m else "",
            "eng_code": veh.trip.code if veh and veh.trip else "",
            "track_m": int(veh.trip.track[-1][1]) if veh and veh.trip and veh.trip.track else "",
            "route_len": int(eng.index.routes[veh.trip.ri].length) if veh and veh.trip else "",
            "trip_done": int(veh.trip.done) if veh and veh.trip else "",
            "on_route": int(veh.trip.on_route) if veh and veh.trip else "",
            "cands": " ".join(f"{l}:{m}" for l, m in (getattr(veh, "cands", None) or [])) if veh else ""})


def replay(a):
    global MATCH_DUMP, RESID_DUMP, COVERAGE_DUMP
    MATCH_DUMP = [] if a.match_dump else None
    RESID_DUMP = [] if a.resid_dump else None
    COVERAGE_DUMP = [] if a.coverage_dump else None
    index = load_routes(a.routes, a.cache)
    route_stops = build(a.gtfs, index, os.path.join(a.cache, "route_stops.json"))
    if getattr(a, "table", None):
        table = Table.load(a.table)  # canlıdaki gibi hazır tablo (gece işi: eta build-table)
    else:
        table = Table()
        for p in a.train_passings:
            table.add_file(p)
        table.finalize()
    eng = Engine(index, route_stops, table, load_context(a, index))
    trips = TripSchedule(a.gtfs_trips, a.cache)
    tasks = archive_tasks(archive_path(a.archive, a.date.replace("-", "")))
    preds = []
    tm = collections.Counter()
    deppred, dep_rows = None, []
    if a.departures:
        import glob
        from .departures import DeparturePredictor, blocks, learn, reference_day
        files = [f for f in sorted(glob.glob(os.path.join(a.archive[0], "*.json.gz")))
                 if os.path.basename(f)[:8] < a.date.replace("-", "")][-21:]
        stats, city_lay = learn(files)
        ref = reference_day(datetime.strptime(a.date, "%Y-%m-%d").date()).strftime("%Y%m%d")
        if getattr(a, "dep_model", None):
            import pickle
            from eta.trees import Model
            from .departures import ModelDeparturePredictor
            with open(a.dep_hist, "rb") as f:
                h = pickle.load(f)["hist"]
            deppred = ModelDeparturePredictor(trips, route_stops, blocks(archive_path(a.archive, ref)),
                                              Model(a.dep_model), h)
        else:
            deppred = DeparturePredictor(trips, route_stops, blocks(archive_path(a.archive, ref)), stats, city_lay,
                                         eng.ctx["stop_xy"])
    tm["_sch_obj"] = trips
    last_eval = 0
    n = 0
    for fetched, payload in snapshots(os.path.join(a.raw, "fleet", f"{a.date}.jsonl.gz")):
        h = fetched.astimezone(IST).hour
        if h < a.start - 1 or h >= a.end:  # bir saat önceden ısınma
            continue
        # sözlük olmayan kayıt motora gider; Engine.ingest onu sayıp atlar
        payload = [r for r in payload if not isinstance(r, dict) or r.get("KapiNo") and sampled(r["KapiNo"], a.sample)]
        out = eng.step(fetched, payload)
        n += 1
        now = fetched.timestamp()
        if h >= a.start and now - last_eval >= a.every * 60:
            last_eval = now
            matched = assign(trips, {k: (v[1], v[5], v[4]) for k, v in out.items() if v[4] is not None})
            check_trips(out, matched, tasks, now, tm)
            if COVERAGE_DUMP is not None:
                coverage_rows(eng, out, matched, tasks, now)
            for k, m in matched.items():
                eng.prefer(k, m[3])
            if deppred:
                trusted = {k for k, m in matched.items() if reject_reason(m, out[k][4], out[k][6], out[k][1]) is None}
                for tid, (planned, dep, veh, sd, code, raw) in deppred.predict(out, matched, now, eng.v,
                                                                               trusted).items():
                    dep_rows.append((now, code, planned, dep, veh is not None, raw,
                                     dict(getattr(deppred, "last_x", {}).get(tid, {}))))
            for k, (line, code, pred, t_anchor, _dep, _vs, _src, _passed) in out.items():
                for seq, stop, t in pred:
                    preds.append((k, line, stop, now, t, now - t_anchor, eng.obs.city, code))
        if n % 60 == 0:
            print(f"  {fetched.astimezone(IST):%H:%M}  araç {len(out)}  {dict(eng.stats)}", flush=True)
    tm.pop("_sch_obj")
    if MATCH_DUMP is not None and a.match_dump:
        with open(a.match_dump, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(MATCH_DUMP[0].keys()))
            w.writeheader()
            w.writerows(MATCH_DUMP)
        print(f"eşleşme kaydı: {len(MATCH_DUMP)} satır → {a.match_dump}")
    for key in sorted({k[1:].rsplit(" ", 1)[0] for k in tm if k.startswith("~")}):
        n, ok = tm.pop(f"~{key} toplam"), tm.pop(f"~{key} doğru", 0)
        print(f"  {key:28} {n:5}  doğru sefer %{100 * ok / n:.0f}")
    report(preds, truth(a.truth), frozenset(c for c, v in route_stops.items() if v.get("from")))
    if deppred:
        if a.dep_dump:
            import pickle
            with open(a.dep_dump, "wb") as f:
                pickle.dump(dep_rows, f)
        if getattr(a, "dep_model", None):
            report_model_departures(dep_rows, archive_path(a.archive, a.date.replace("-", "")))
        else:
            report_departures(dep_rows, archive_path(a.archive, a.date.replace("-", "")), deppred.stats)
    if COVERAGE_DUMP:
        with gzip.open(a.coverage_dump, "wt", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(COVERAGE_DUMP[0].keys()))
            w.writeheader()
            w.writerows(COVERAGE_DUMP)
        print(f"kapsama kaydı: {len(COVERAGE_DUMP)} satır → {a.coverage_dump}")
    if RESID_DUMP is not None:
        with open(a.resid_dump, "w", newline="") as f:
            w = csv.writer(f)
            w.writerow(["now", "shown", "resid"])
            w.writerows(RESID_DUMP)
        print(f"hata kaydı: {len(RESID_DUMP)} satır → {a.resid_dump}")
    print("\nsefer eşleştirme:", dict(tm),
          f"— eşleşen araçların %{100 * tm['doğru sefer'] / max(tm['eşleşti'], 1):.1f}'i doğru sefer")


def archive_tasks(path):
    """kapı no → [(başlama, bitiş, güzergah, planlı başlama)] (bozuk/eksik zamanlar matching.history.task_windows
    ile düzeltilmiş ya da atılmış)."""
    from matching.history import _date_ms, task_windows
    out = collections.defaultdict(list)
    skipped = Skipped()
    # Güzergah pencere kurulmadan denetlenir (eksik ya da metin/boş olmayan güzergah bozuk; komşu görevin bitişine
    # sınır olmasın): sıralamada metinle karşılaştırılamaz.
    for r, a, b, _fix in task_windows(load_archive_day(path), skipped=skipped,
                                      valid=lambda r: opt_str(r["SGUZERGAHKODU"])):
        out[r["SKAPINUMARA"]].append((a, b, r["SGUZERGAHKODU"], _date_ms(r.get("DTPLANLANANBASLANGICZAMANI"))))
    skipped.report(log, path)
    for v in out.values():
        v.sort()
    return out


def check_trips(out, matched, tasks, now, c):
    """Eşleşen GTFS seferinin planlı kalkışı, arşivde o anki görevin planlı başlamasına ±2 dk mı?"""
    for k, v in out.items():
        c["tahminli araç"] += 1
        if v[4] is None:
            c["kalkış bilinmiyor"] += 1
            continue
        cur = [x for x in tasks.get(k, []) if x[0] - 300 <= now <= x[1] + 120]
        if k not in matched:
            c["eşleşmedi"] += 1
            if not c.get("_sch"):
                pass
            code, dep = v[1], v[4]
            cands = c["_sch_obj"].candidates(code, dep) if "_sch_obj" in c else None
            if cands is None:
                pass
            elif code not in c["_sch_obj"].by_code:
                c["  eşleşmedi: güzergahın planlı seferi yok"] += 1
            elif not cands:
                c["  eşleşmedi: ±15 dk içinde planlı sefer yok"] += 1
            else:
                c["  eşleşmedi: sefer başka araca gitti"] += 1
            if cur and cur[-1][2] != code:
                tc = cur[-1][2]
                c["  eşleşmedi: (güzergah da yanlış)"] += 1
                c["    gerçek güzergah aday varyantlardan" if tc in dict(v[5]) else
                  "    gerçek güzergah aynı hattın başka varyantı" if tc.split("_")[0] == v[0] else
                  "    gerçek güzergah başka hat"] += 1
                c["    gerçek güzergahın planlı seferi var (±15 dk)"] += bool(c["_sch_obj"].candidates(tc, v[4]))
            continue
        c["eşleşti"] += 1
        if not cur:
            c["  arşivde o an görev yok"] += 1
            continue
        start, _, code, planned = cur[-1]
        ok = same_trip(code, planned, matched[k][3], matched[k][2])
        c["doğru sefer" if ok else "yanlış sefer"] += 1
        if MATCH_DUMP is not None:
            info = matched[k][4]
            MATCH_DUMP.append({"now": int(now), "vehicle": k, "ok": int(ok), "d1": int(info["d1"]),
                               "d2": int(info["d2"]), "headway": int(info["headway"]), "source": v[6] or "",
                               "variant_changed": int(matched[k][3] != v[1]),
                               "variant_extra": dict(v[5]).get(matched[k][3], 0),
                               "line": v[0], "arch_code": code, "arch_planned": int(planned or 0),
                               "matched_code": matched[k][3], "matched_planned": int(matched[k][2])})
        d = abs(matched[k][2] - v[4]) / 60
        db = "<1" if d < 1 else "1-3" if d < 3 else "3-6" if d < 6 else "6-15"
        for key in (f"fark {db} dk", f"kaynak {v[6]}", f"varyant {'aynı' if matched[k][3] == v[1] else 'değişti'}"):
            c["~" + key + " doğru"] += ok
            c["~" + key + " toplam"] += 1
        if not ok:
            if norm_code(code).split("_")[:2] != norm_code(matched[k][3]).split("_")[:2]:
                c["  yanlış: güzergah farklı"] += 1
            elif abs(v[4] - start) > 300:
                c["  yanlış: tahmini kalkış gerçekten 5+ dk sapmış"] += 1
            else:
                c["  yanlış: kalkış doğru, GTFS'te o saat yok/başka sefer"] += 1


def report(preds, tr, synthetic=frozenset()):
    """synthetic: durak dizisi kardeş varyanttan üretilmiş güzergahlar (passing.stops.synthesize_siblings);
    bunların hatası ayrıca da yazılır."""
    errs = collections.defaultdict(list)
    c = collections.Counter()
    diag = collections.defaultdict(list)
    for k, line, stop, now, t, age, city, code in preds:
        lst = tr.get((k, stop))
        c["tahmin"] += 1
        if not lst:
            c["araç o durağı hiç geçmedi"] += 1
            continue
        i = bisect.bisect_left(lst, (now - 60,))
        if i >= len(lst) or lst[i][0] > now + 7200:
            c["2 saat içinde geçmedi"] += 1
            continue
        actual, true_line, true_route = lst[i]
        c["doğrulandı"] += 1
        if RESID_DUMP is not None:
            RESID_DUMP.append((int(now), int(t - now), int(actual - t)))
        c["hat doğru" if true_line == line else "hat yanlış"] += 1
        c["güzergah doğru" if true_route == code else "güzergah yanlış"] += 1
        h = (actual - now) / 60
        for lo, hi in HORIZONS:
            if lo <= h < hi:
                errs[f"{lo:02d}-{hi:02d} dk"].append(t - actual)
                errs[("kardeşten" if code in synthetic else "GTFS", lo, hi)].append(t - actual)
                if line == METROBUS:
                    errs[("Metrobüs grubu", lo, hi)].append(t - actual)
        if t > now + 60:
            diag[f"gerçek/tahmin süre oranı, ufuk {[lo for lo, hi in HORIZONS if lo <= h < hi][:1]}"].append(
                60 * (actual - now) / (t - now))
        if 10 <= h < 20:
            ab = "<2" if age < 120 else "2-5" if age < 300 else "5+"
            diag[f"son konum yaşı {ab} dk"].append(t - actual)
            diag[f"şehir oranı {round(city, 1)}"].append(t - actual)
            diag["güzergah " + ("doğru" if true_route == code else "yanlış")].append(t - actual)
    print("\ntahminler:", dict(c))
    print("10–20 dk ufkunda sapma (medyan, dk):",
          {k: (len(v), round(statistics.median(v) / 60, 1)) for k, v in sorted(diag.items())})
    for lo, hi in HORIZONS:
        e = errs.get(f"{lo:02d}-{hi:02d} dk")
        if e and len(e) > 20:
            ab = [abs(x) for x in e]
            q = statistics.quantiles(ab, n=10)
            print(f"  {lo:02d}-{hi:02d} dk  n {len(e):7}  ort. mutlak {statistics.mean(ab) / 60:4.1f} dk  "
                  f"medyan {statistics.median(ab) / 60:4.1f}  p90 {q[8] / 60:4.1f}  "
                  f"sapma ort. {statistics.mean(e) / 60:+4.1f} medyan {statistics.median(e) / 60:+4.1f}")
    if synthetic:
        print("güzergahın durak dizisine göre ort. mutlak hata (dk):")
        for src in ("GTFS", "kardeşten", "Metrobüs grubu"):
            print(f"  {src:9}", "  ".join(
                f"{lo:02d}-{hi:02d}: {statistics.mean(abs(x) for x in errs[(src, lo, hi)]) / 60:4.1f} (n {len(errs[(src, lo, hi)])})"
                for lo, hi in HORIZONS if len(errs.get((src, lo, hi), [])) > 20))


def actual_departures(archive_file):
    """(hat, yön) → [(planlı, gerçek kalkış)] arşivden."""
    import re
    ms = re.compile(r"/Date\((-?\d+)\)/")

    def ts(v):
        m = ms.match(v or "")
        return int(m.group(1)) / 1000 if m else None
    idx = collections.defaultdict(list)
    skipped = Skipped()
    rows = load_archive_day(archive_file)
    for r in rows:
        # Bozuk kayıt (sözlük değil, zaman metin değil/taşar, güzergah yok/metin değil) yalnız kendisi atlanır.
        try:
            a, p = ts(r.get("DTBASLAMAZAMANI")), ts(r.get("DTPLANLANANBASLANGICZAMANI"))
            if not (a and p and r.get("SGOREVDURUM") not in ("I", "B")):
                continue
            key = tuple(norm_code(r["SGUZERGAHKODU"]).split("_")[:2])
        except BAD_RECORD:
            skipped.add(r)
            continue
        idx[key].append((p, a))
    skipped.tally(rows, sum(map(len, idx.values())), not_task)
    skipped.report(log, archive_file)
    for v in idx.values():
        v.sort()
    return idx


def find_actual(idx, code, planned):
    """Aynı hat ve yönde planlısı ±2 dk olan görevin gerçek kalkışı (yoksa None)."""
    lst = idx.get(tuple(norm_code(code).split("_")[:2]))
    if not lst:
        return None
    i = bisect.bisect_left(lst, (planned - 120,))
    cand = [x for x in lst[i:i + 3] if abs(x[0] - planned) <= 120]
    return min(cand, key=lambda x: abs(x[0] - planned))[1] if cand else None


def report_model_departures(rows, archive_file, publish_delay=120, lead=1200):
    """Model tahmincisi: planlı kalkışı 0–20 dk içindeki seferlerde planlı ve model hatası; yayınlanacaklarda
    (gecikme ≥ publish_delay) hata, kaçırtan ve 'zaten kalkmış' sayısı."""
    idx = actual_departures(archive_file)
    e = collections.defaultdict(list)
    gone = collections.Counter()
    for now, code, planned, dep, _paired, _raw, *_ in rows:
        if not 0 <= planned - now <= lead:
            continue
        actual = find_actual(idx, code, planned)
        if actual is None:
            continue
        pub = dep - planned >= publish_delay
        if actual < now:
            gone["yayınlanacak" if pub else "diğer"] += 1
            continue
        b = int((planned - now) // 300) * 5
        for g in ("hepsi", "yayınlanacak" if pub else None):
            if g:
                e[(g, b)].append((dep - actual, planned - actual))
    print("\nkalkış modeli: ort. mutlak hata dk model | planlı; kaçırtan % model | planlı (planlı kalkışa kalan süreye göre)")
    for g in ("hepsi", "yayınlanacak"):
        for b in range(0, lead // 60, 5):
            v = e.get((g, b))
            if not v or len(v) < 30:
                continue
            print(f"  {g:12} {b:2}-{b + 5:2} dk  n {len(v):6}  {statistics.mean(abs(x[0]) for x in v) / 60:4.2f} | "
                  f"{statistics.mean(abs(x[1]) for x in v) / 60:4.2f}   %{100 * sum(x[0] > 180 for x in v) / len(v):.0f} | "
                  f"%{100 * sum(x[1] > 180 for x in v) / len(v):.0f}")
    print(f"  zaten kalkmış ama bekleniyor: yayınlanacak {gone['yayınlanacak']}, diğer {gone['diğer']}")


def report_departures(rows, archive_file, stats):
    """Henüz kalkmamış seferlerin kalkış tahmini, arşivdeki gerçek kalkışla (aynı hat, yön, planlı ±2 dk)."""
    idx = actual_departures(archive_file)
    errs = collections.defaultdict(list)
    for now, code, planned, dep, paired, raw, *_ in rows:
        actual = find_actual(idx, code, planned)
        if actual is None:
            continue
        if actual < now:
            # Zaten kalkmış (çoğu zaman eşleşmeyen yedek araçla) ama gecikmeli diye bekleniyor: yayıncıda bu
            # satırlar "kalkmadı" demek olur. Planlı kalkışı 15 dk içindeki kaydırılmışlar sayılır.
            if paired and dep - planned > 180 and planned - now <= 900:
                errs[("kalkmış ama gecikmeli bekleniyor", "-")].append((dep - actual, planned - actual, 0, 0))
            continue
        lead = (actual - now) / 60
        b = "00-05" if lead < 5 else "05-15" if lead < 15 else "15-30" if lead < 30 else "30-60"
        line = code.split("_")[0]
        base = planned + stats.get(line, (30, 0))[0]
        e = (dep - actual, planned - actual, base - actual, raw - actual)
        for grp in ("hepsi", "blokta araç var" if paired else "blokta araç yok"):
            errs[(grp, b)].append(e)
        if paired and dep - base > 180 and planned - now <= 900:
            errs[("yayınlanacak (kaydırıldı, planlı ≤15 dk)", b)].append(e)
        if paired and raw - base > 180:
            errs[("blok geç diyor", b)].append(e)
            errs[("blok geç diyor, kaydırıldı" if dep - base > 180 else "blok geç diyor, kaydırılmadı", b)].append(e)
    print("\nkalkış tahmini (henüz kalkmamış seferler), ort. mutlak hata dk: planlı | planlı+medyan | blok | "
          "blok (oran koşulsuz)")
    for grp in ("hepsi", "blokta araç var", "blokta araç yok", "blok geç diyor", "blok geç diyor, kaydırıldı",
                "blok geç diyor, kaydırılmadı", "yayınlanacak (kaydırıldı, planlı ≤15 dk)"):
        for b in ("00-05", "05-15", "15-30", "30-60"):
            e = errs.get((grp, b))
            if not e or len(e) < 30:
                continue
            m = [statistics.mean(abs(x[j]) for x in e) / 60 for j in (1, 2, 0, 3)]
            p9 = [statistics.quantiles([abs(x[j]) for x in e], n=10)[8] / 60 for j in (1, 2, 0, 3)]
            miss = [100 * sum(x[j] > 180 for x in e) / len(e) for j in (2, 0)]  # 3+ dk geç söylendi: kaçırtır
            print(f"  {grp[:28]:28} kalkışa {b} dk  n {len(e):6}  {m[0]:5.1f} | {m[1]:5.1f} | {m[2]:5.1f} | {m[3]:5.1f}"
                  f"   (p90 {p9[0]:5.1f} | {p9[1]:5.1f} | {p9[2]:5.1f} | {p9[3]:5.1f})"
                  f"  kaçırtan %{miss[0]:.0f} → %{miss[1]:.0f}")
    e = errs.get(("kalkmış ama gecikmeli bekleniyor", "-"), [])
    pub = sum(len(errs.get(("yayınlanacak (kaydırıldı, planlı ≤15 dk)", b), [])) for b in ("00-05", "05-15", "15-30", "30-60"))
    print(f"  kalkmış ama gecikmeli bekleniyor (planlı ≤15 dk): {len(e)} satır (henüz kalkmamış yayınlanacak {pub})")
