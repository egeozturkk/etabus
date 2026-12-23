"""Günlük öz-ölçüm: canlı yayıncının kaydettiği tahminler ertesi sabah o günün gerçek durak geçişleriyle
(arşivden; passing/) ve sefer eşleşmeleri arşivdeki planlı başlamalarla karşılaştırılır.

Kayıt (yayıncı, 10 dk'da bir):
- data/derived/live_log/<tarih>_matches.csv.gz: her tahminli araç için eşleşme.
- data/derived/live_log/<tarih>_preds.csv.gz: araçların sabit %25'i için sonraki 60 dk'daki durak tahminleri.
- data/derived/live_log/<tarih>_deps.csv.gz: yayınlanan kalkış gecikmeleri (henüz kalkmamış seferler).
- data/derived/live_log/<tarih>_gbm.csv.gz: aynı örnekte Seviye 3 LightGBM gölge tahmini ve girdileri
  (eta.gbm_live; yayınlanmıyor).
- data/derived/live_log/<tarih>_depshadow.csv.gz: gölge kalkış modeli (5 dk'da bir, planlı kalkışı 20 dk içindeki
  her sefer): model tahmini, o anki yayın ve model girdileri (eta dep-label bunları eğitim verisine çevirir).

Rapor: data/derived/reports/<tarih>.txt ve data/derived/reports/daily.csv (gün başına tek satır); konum boşluğu
filtresinin payı ve filtreli/filtresiz "doğrulandı" ayrıca reports/daily_gap.csv; yayınlanan tahminlerde saatlik
kaçırtma ve kaçırtma uyarıları ayrıca reports/daily_early.csv.

    python3 -m live selfcheck --date 2026-10-17
"""
import bisect
import collections
import csv
import gzip
import logging
import os
import statistics
import zlib
from datetime import datetime

from eta.asym import tolerances  # kaçırtma ölçütü: 10 dk'ya kadar −1/+3, uzun ufukta en fazla −3/+5 dk
from matching.badrec import BAD_RECORD, Skipped, opt_str
from matching.fleet import IST

from .replay import archive_tasks, truth
from .trips import same_trip

LOG_EVERY = 600  # sn
log = logging.getLogger("live")
PRED_SHARE = 0.25
PRED_HORIZON = 3600
HORIZONS = [(0, 5), (5, 10), (10, 20), (20, 40), (40, 60)]
MATCH_FIELDS = ["now", "vehicle", "line", "route", "dep", "dep_source", "trip", "trip_route", "planned", "published",
                "block"]  # block: blokla doğrulama kararı (agree / conflict / boş)
PRED_FIELDS = ["now", "vehicle", "line", "route", "stop", "t", "published", "t_raw"]  # t_raw: Seviye 3 öncesi
DEP_FIELDS = ["now", "trip", "route", "planned", "dep", "vehicle"]
GBM_FIELDS = ["now", "vehicle", "line", "route", "stop", "t_raw", "t", "t_gbm", "published"]  # + eta.gbm_live.LOG_FEATURES
SHADOW_FIELDS = ["now", "trip", "route", "planned", "model_delay", "published_delay"]  # + eta.depgbm.FEATURES
DEP_OK = 150  # sn; tahmini kalkış arşivdeki gerçek başlangıca bu kadar yakınsa "kalkış doğru"
SHADOW_PUBLISH = 120  # sn; model bu gecikmeden itibaren yayınlardı (live.serve.DEP_PUBLISH_DELAY)
# Geçişlerin bu payı uzun konum boşluğu (filo çağrıları kaçınca) yüzünden gerçek sayılmıyorsa raporun başında uyarı.
# 13 Eki–15 Kas: iyi günler %1–4 (en çok %4,1), filo zaman aşımı günleri %10–24 ("doğrulandı" 4–6 puan düşük),
# kötü günler %34–50 (%82 → %43–47). %8 iyi günlerin en yükseğinin iki katı; gözlenen her aşan gün bir filo sorunu.
GAP_WARN = 0.08
GAP_SUMMARY = "daily_gap.csv"  # bu sayıların gün başına özeti (daily.csv'ye girmez: write_gap_summary)
GAP_FIELDS = ["date", "gap_share", "verified", "verified_nogap", "passings", "passings_gap", "preds", "preds_verified",
              "preds_verified_nogap"]
# Yayınlanan tahminlerde kaçırtma (otobüs söylenenden erken toleransından fazla erken) bu eşikleri aşınca raporun
# başında uyarı. Günlük (daily.csv win_early): 9–13 Kasım %4,3–6,3; 14–17 Kasım (pazar, ara tatil) %7,5–13,9.
# Saatlik (tahmin anının saati, İstanbul): normal hafta içinde en kötü saat 15–16 %9–11; 16–17 Kasım ara tatilinde
# %24–32. Az örnekli saatte gürültü uyarı üretmesin diye en az EARLY_HOUR_MIN_N doğrulanan yayınlanan tahmin.
EARLY_WARN = 0.08
EARLY_HOUR_WARN = 0.15
EARLY_HOUR_MIN_N = 5000
EARLY_HOUR_SHOW_N = 20  # rapordaki saatlik satırda bundan az örnekli saat gösterilmez
EARLY_SUMMARY = "daily_early.csv"  # gün başına özet (daily.csv'ye girmez: write_day_row)
EARLY_FIELDS = ["date", "win_early", "early_warn", "hour_max", "hour_max_early", "hour_max_n", "hours_warn", "hourly"]


class LiveLog:
    def __init__(self, out_dir):
        self.out_dir = out_dir
        self.last = 0
        os.makedirs(out_dir, exist_ok=True)

    def _append(self, kind, day, fields, rows):
        path = os.path.join(self.out_dir, f"{day}_{kind}.csv.gz")
        new = not os.path.exists(path)
        if not new:  # gün ortasında sütun eklendiyse o günün dosyası eski başlıkla sürer
            with gzip.open(path, "rt", newline="") as f:
                n = len(next(csv.reader(f), fields))
            rows = [r[:n] for r in rows]
        with gzip.open(path, "at", newline="") as f:  # çok üyeli gzip, gzip.open ile okunur
            w = csv.writer(f)
            if new:
                w.writerow(fields)
            w.writerows(rows)

    def maybe_write(self, now, out, matched, published, deps=(), raw=None, gbm=None, judged=None, level2=None):
        """out: motor çıktısı (yayınlanan, düzeltilmiş); matched: assign() sonucu; published: yayınlanan kapı
        noları; deps: yayınlanan kalkış gecikmeleri [(trip_id, güzergah, planlı, tahmini kalkış, bloktaki araç)];
        raw: Seviye 3 düzeltmesi öncesi motor çıktısı (gece işi düzeltmeyi bundan öğrenir); gbm: gölge LightGBM
        (eta.gbm_live.LiveGBM, güzergah → durak dizisi, live.engine.LiveObs)."""
        if now - self.last < LOG_EVERY:
            return
        self.last = now
        day = datetime.fromtimestamp(now, IST).date().isoformat()
        mrows, prows, grows = [], [], []
        for k, v in out.items():
            line, code, pred, _, dep, _, src, _ = v
            m = matched.get(k)
            pub = int(k in published)
            mrows.append([int(now), k, line, code, int(dep) if dep else "", src or "",
                          m[0] if m else "", m[3] if m else "", int(m[2]) if m else "", pub, (judged or {}).get(k, "")])
            if zlib.crc32(k.encode()) % 1000 < PRED_SHARE * 1000:
                rp = raw[k][2] if raw and k in raw else pred
                for (_, stop, t), (_, _, tr) in zip(pred, rp):
                    if t - now <= PRED_HORIZON:
                        prows.append([int(now), k, line, code, stop, int(t), pub, int(tr)])
                src = level2 if level2 is not None else raw  # gölge kaydı: girdiler ve t_raw motorun Seviye 2 çıktısından
                if gbm and src and k in src and code in gbm[1]:
                    shown_t = {seq: t for seq, _, t in pred}
                    from eta.gbm_live import LOG_FEATURES
                    for seq, stop, tr, tg, f in gbm[0].rows(src[k], gbm[1][code]["stops"], gbm[2], now, PRED_HORIZON):
                        if tr - now <= PRED_HORIZON and seq in shown_t:
                            vals = (f.get(c, "") for c in LOG_FEATURES)
                            grows.append([int(now), k, line, code, stop, int(tr), int(shown_t[seq]), int(tg), pub] +
                                         ["" if v != v else v for v in vals])
        self._append("matches", day, MATCH_FIELDS, mrows)
        self._append("preds", day, PRED_FIELDS, prows)
        if deps:
            self._append("deps", day, DEP_FIELDS, [[int(now), *d] for d in deps])
        if grows:
            from eta.gbm_live import LOG_FEATURES
            self._append("gbm", day, GBM_FIELDS + LOG_FEATURES, grows)


    def write_shadow(self, now, rows):
        from eta.depgbm import FEATURES
        if rows:
            day = datetime.fromtimestamp(now, IST).date().isoformat()
            self._append("depshadow", day, SHADOW_FIELDS + FEATURES, rows)


def shadow_report(path, idx):
    """Gölge kalkış modeli: planlı / şimdiki yayın (blok kuralı) / model yayınlasaydı, planlı kalkışa kalan süreye
    göre; ayrıca modelin yayınlayacağı (≥ SHADOW_PUBLISH) seferlerde kaçırtan. → (satırlar, özet)"""
    from .replay import find_actual
    e, gone = collections.defaultdict(list), 0
    for r in read(path):
        now, planned = int(r["now"]), int(r["planned"])
        actual = find_actual(idx, r["route"], planned)
        if actual is None:
            continue
        if actual < now:
            gone += 1
            continue
        md = int(r["model_delay"])
        pd = int(r["published_delay"] or 0)
        mp = md if md >= SHADOW_PUBLISH else 0
        row = (0 - (actual - planned), pd - (actual - planned), mp - (actual - planned))
        b = min(int((planned - now) // 300), 3) * 5
        e[("hepsi", b)].append(row)
        e[("hepsi", None)].append(row)
        if md >= SHADOW_PUBLISH:
            e[("model yayınlar", b)].append(row)
            e[("model yayınlar", None)].append(row)

    def fmt(v):
        return " | ".join(f"{statistics.mean(abs(x[j]) for x in v) / 60:4.2f}" for j in range(3)) + "   " + \
            " | ".join(f"%{100 * sum(x[j] > 180 for x in v) / len(v):2.0f}" for j in range(3))
    lines = ["\nKalkış modeli (gölge, yayınlanmıyor): ort. mutlak hata dk planlı | blok kuralı yayını | model; "
             "kaçırtan % (söylenenden 3+ dk erken kalktı) aynı sırayla"]
    for g in ("hepsi", "model yayınlar"):
        for b in (0, 5, 10, 15, None):
            v = e.get((g, b))
            if v and len(v) >= 20:
                lbl = "toplam" if b is None else f"{b:2}-{b + 5:2} dk"
                lines.append(f"  {g:14} {lbl:8} n {len(v):6}  {fmt(v)}")
    lines.append(f"  zaten kalkmış seferler (tahmin gereksizdi): {gone}")
    a, p = e.get(("hepsi", None), []), e.get(("model yayınlar", None), [])
    summary = {}
    if a:
        summary = {"depm_n": len(a), "depm_mae_planned": round(statistics.mean(abs(x[0]) for x in a) / 60, 2),
                   "depm_mae_block": round(statistics.mean(abs(x[1]) for x in a) / 60, 2),
                   "depm_mae": round(statistics.mean(abs(x[2]) for x in a) / 60, 2),
                   "depm_pub_n": len(p), "depm_pub_miss": round(sum(x[2] > 180 for x in p) / len(p), 3) if p else ""}
    return lines, summary


OPEN_TASK_MAX = 3 * 3600  # sn; bitişi olmayan görev (T/YK) en fazla bu kadar sürmüş sayılır


def day_tasks(archive_dirs, day):
    """Ölçüm için görevler: o günün ve önceki günün arşivi (gece yarısını geçen seferler önceki günde; önceden
    00–01'deki yayınlar "görev yok" sayılıyordu: 22 Ekim'de 2.143'ün ~960'ı) ve bitişi olmayan görevler
    (task_windows bitişi bilinmeyen son görevi atar; 22 Ekim'de "görev yok"un ~570'i aslında yayınladığımız
    seferdi). → (kapı no → [(başlama, bitiş, güzergah, planlı)], kapı no → [(başlama, güzergah, planlı)])"""
    from matching.history import _date_ms, archive_path, load_archive_day
    from datetime import date, timedelta
    d = date.fromisoformat(day)
    tasks, opens = collections.defaultdict(list), collections.defaultdict(list)
    for dd in (d - timedelta(days=1), d):
        path = archive_path(archive_dirs, dd.strftime("%Y%m%d"))
        if not path or not os.path.exists(path):
            continue
        for k, v in archive_tasks(path).items():
            tasks[k] += v
        skipped = Skipped()
        for r in load_archive_day(path):
            # Bozuk kayıt (sözlük değil, zaman metin değil/taşar, kapı no/güzergah yok, kapı no anahtar olamaz,
            # güzergah metin/boş değil: current_task sıralamasında metinle karşılaştırılamaz) yalnız kendisi atlanır;
            # opens değişmeden önce denetlenir.
            try:
                if r.get("SGOREVDURUM") in ("I", "B") or _date_ms(r.get("DTBITISZAMANI")):
                    continue
                a, p = _date_ms(r.get("DTBASLAMAZAMANI")), _date_ms(r.get("DTPLANLANANBASLANGICZAMANI"))
                if not (a and p and abs(a - p) <= 3 * 3600):
                    continue
                k, code = r["SKAPINUMARA"], r["SGUZERGAHKODU"]
                hash(k)
                if not opt_str(code):
                    raise TypeError("SGUZERGAHKODU metin değil")
            except BAD_RECORD:
                skipped.add(r)
                continue
            opens[k].append((a, code, p))
        skipped.report(log, path)
    for v in tasks.values():
        v.sort()
    return tasks, opens


def coverage(tasks, opens, matches_path):
    """Kapsam: kayıt anlarında (10 dk) arşive göre seferde olan otobüslerin kaçına tahmin ürettik (durak ekranı,
    arrivals.json) ve kaçını yayınladık (rota motoru, GTFS-RT). Veri gelmeyen saatlerde (İBB engeli) kayıt anı yok:
    bu saatler ayrıca "kayıt yok" diye sayılır. → (saat → [seferde, tahminli, yayınlanan], kayıt anı olan saatler)"""
    by_now = collections.defaultdict(lambda: (set(), set()))
    for r in read(matches_path):
        pred, pub = by_now[int(r["now"])]
        pred.add(r["vehicle"])
        if r["published"] == "1":
            pub.add(r["vehicle"])
    vehicles = set(tasks) | set(opens)
    hours = collections.defaultdict(lambda: [0, 0, 0])
    for now, (pred, pub) in by_now.items():
        h = datetime.fromtimestamp(now, IST).hour
        for v in vehicles:
            if current_task(tasks, opens, v, now) is not None:
                c = hours[h]
                c[0] += 1
                c[1] += v in pred
                c[2] += v in pub
    return hours


def current_task(tasks, opens, vehicle, now):
    """Aracın `now` anındaki görevi (başlama, bitiş ya da None, güzergah, planlı) ya da None."""
    T = tasks.get(vehicle, [])
    cur = [x for x in T if x[0] - 300 <= now <= x[1] + 120]
    if cur:
        return cur[-1]
    for a, code, p in sorted(opens.get(vehicle, []), reverse=True):
        if a - 300 <= now <= a + OPEN_TASK_MAX and not any(a < x[0] <= now for x in T):
            return a, None, code, p
    return None


GBM_MIN = 600  # sn; karma: gösterilen süre bundan uzunsa LightGBM, değilse yayındaki

# Sektör ölçütü: Transit + Swiftly "ETA Accuracy Benchmark" (2024; MobilityData). Kova gerçek kalan süreye göre;
# tahmin, otobüs [tahmin − erken, tahmin + geç] içinde gelirse doğru. Erken gelme üç kat sıkı: otobüsü kaçırtır.
# Puan dört kovanın düz ortalaması. 15–30 dk bizim uzantımız (MBTA'nın 12–30 dk −4/+6 bandı), puana katılmaz.
BENCH = [(0, 3, 30, 90), (3, 6, 60, 150), (6, 10, 60, 210), (10, 15, 90, 270)]  # (dk, dk, erken sn, geç sn)
BENCH_EXT = (15, 30, 240, 360)


def bench(pairs):
    """pairs: [(gerçek kalan sn, tahmin − gerçek sn)] → ({(lo, hi): (n, doğru oranı, erken gelme oranı)}, puan)."""
    c = collections.defaultdict(lambda: [0, 0, 0])
    for rem, err in pairs:
        for lo, hi, early, late in BENCH + [BENCH_EXT]:
            if lo * 60 <= rem < hi * 60:
                k = c[(lo, hi)]
                k[0] += 1
                k[1] += -late <= err <= early  # err > early: otobüs söylenenden erken geldi
                k[2] += err > early
                break
    out = {k: (v[0], v[1] / v[0], v[2] / v[0]) for k, v in c.items() if v[0]}
    main = [out[(lo, hi)][1] for lo, hi, *_ in BENCH if (lo, hi) in out]
    return out, (sum(main) / len(main) if len(main) == len(BENCH) else None)




def window_lines(groups):
    """groups: {ad: [(gerçek kalan sn, tahmin − gerçek sn)]} → (satırlar, özet). Pencere gösterilen süreye göre
    (eta.asym.tolerances); kaçırttı: otobüs söylenenden erken toleransından fazla erken geldi."""
    lines, summary = [], {}
    for name, pairs in groups.items():
        if not pairs:
            continue
        parts = []
        tot = [0, 0, 0]
        for lo, hi in HORIZONS:
            v = [(e, tolerances(rem + e)) for rem, e in pairs if lo * 60 <= rem < hi * 60]
            if len(v) < 20:
                continue
            ok = sum(-tl <= e <= te for e, (te, tl) in v)
            early = sum(e > te for e, (te, tl) in v)
            tot[0] += len(v)
            tot[1] += ok
            tot[2] += early
            parts.append(f"{lo}-{hi} dk %{100 * ok / len(v):.0f}/%{100 * early / len(v):.0f}")
        if tot[0]:
            lines.append(f"  {name:24} doğru %{100 * tot[1] / tot[0]:.1f}  kaçırttı %{100 * tot[2] / tot[0]:.1f}"
                         f"  3 dk'dan geç %{100 * (tot[0] - tot[1] - tot[2]) / tot[0]:.1f}   (doğru/kaçırttı) " + "  ".join(parts))
            if name == "yayınlanan":
                summary.update(win_ok=round(tot[1] / tot[0], 3), win_early=round(tot[2] / tot[0], 3))
    return lines, summary


def bench_line(name, res, score):
    parts = [f"{lo}-{hi} dk %{100 * res[(lo, hi)][1]:.0f} (erken %{100 * res[(lo, hi)][2]:.0f})"
             for lo, hi, *_ in BENCH + [BENCH_EXT] if (lo, hi) in res]
    return f"  {name:22} puan %{100 * score:.1f}  " + "  ".join(parts) if score is not None else f"  {name:22} -"


def gbm_report(path, tr):
    """Gölge LightGBM: aynı tahminlerde Seviye 2 (t_raw) / yayındaki (t, kaçırtma düzeltmeli) / LightGBM / karma, gerçek
    ufka göre ort. mutlak hata ve sektör ölçütü. → (satırlar, özet)"""
    e = collections.defaultdict(list)
    bp = collections.defaultdict(list)
    for r in read(path):
        now = int(r["now"])
        lst = tr.get((r["vehicle"], r["stop"]))
        if not lst:
            continue
        i = bisect.bisect_left(lst, (now - 60,))
        if i >= len(lst) or lst[i][0] > now + 7200:
            continue
        actual = lst[i][0]
        t, tg = int(r["t"]), int(r["t_gbm"])
        h = (actual - now) / 60
        for j, x in enumerate((int(r["t_raw"]), t, tg, tg if t - now >= GBM_MIN else t)):
            bp[j].append((actual - now, x - actual))
        for lo, hi in HORIZONS:
            if lo <= h < hi:
                e[(lo, hi)].append((int(r["t_raw"]) - actual, t - actual, tg - actual,
                                    (tg if t - now >= GBM_MIN else t) - actual))
    lines = ["\nSeviye 3 LightGBM (5 Kasım 19:45'ten beri yayında): ort. mutlak hata dk, aynı tahminlerde "
             "Seviye 2 | yayındaki (kaçırtma düzeltmeli) | LightGBM (düzeltmesiz) | karma (10+ dk LightGBM)"]
    summary = {}
    for (lo, hi), v in sorted(e.items()):
        if len(v) < 20:
            continue
        m = [statistics.mean(abs(x[j]) for x in v) / 60 for j in range(4)]
        lines.append(f"  {lo:02d}-{hi:02d} dk  n {len(v):7}  " + " | ".join(f"{x:4.2f}" for x in m))
        summary[f"gbm_pub_{lo}_{hi}"] = round(m[1], 2)
        summary[f"gbm_mae_{lo}_{hi}"] = round(m[2], 2)
    lines.append("  sektör ölçütü (aynı tahminler):")
    for j, name in enumerate(("Seviye 2", "yayındaki", "LightGBM", "karma")):
        res, score = bench(bp[j])
        lines.append("  " + bench_line(name, res, score))
        if score is not None and j in (1, 2):
            summary["gbm_bench_" + ("pub" if j == 1 else "gbm")] = round(score, 3)
    return lines, summary


def read(path):
    with gzip.open(path, "rt", newline="") as f:
        yield from csv.DictReader(f)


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


def evaluate(day, log_dir, passings_dir, archive_dirs, report_dir):
    from matching.history import archive_path
    from eta.segments import MAX_GAP
    lines = [f"Canlı öz-ölçüm {day}"]
    gapped = collections.defaultdict(list)  # uzun konum boşluklu geçişler: tr'ye girmez, filtresiz doğrulama için
    tr = truth(os.path.join(passings_dir, f"{day}.csv.gz"), gapped)
    n_gap = sum(len(v) for v in gapped.values())
    n_pas = n_gap + sum(len(v) for v in tr.values())
    gap_share = n_gap / n_pas if n_pas else None
    if gap_share is not None and gap_share >= GAP_WARN:
        lines.append(f"UYARI: uzun konum boşluğu (> {MAX_GAP} sn, eksik filo verisi) yüzünden gerçek sayılmayan geçiş payı "
                     f"%{100 * gap_share:.1f}; bu günün örneği eksik, başka günlerle karşılaştırma güvenilmez.")
    warn_at = len(lines)  # kaçırtma uyarıları (aşağıda hesaplanır) başlığın altına, konum boşluğu uyarısından sonra
    tasks, opens = day_tasks(archive_dirs, day)

    # 1) Durak tahminleri
    errs = collections.defaultdict(list)
    bpairs = collections.defaultdict(list)
    c = collections.Counter()
    hourly = collections.defaultdict(lambda: [0, 0])  # tahmin anının saati → [yayınlanan doğrulanan, kaçırttı]
    for r in read(os.path.join(log_dir, f"{day}_preds.csv.gz")):
        now, t = int(r["now"]), int(r["t"])
        c["tahmin"] += 1
        key = (r["vehicle"], r["stop"])
        actual = verified_actual(tr.get(key), now)
        if actual is None:
            g = gapped.get(key)  # filtre olmasaydı doğrulanır mıydı
            if g:
                j = bisect.bisect_left(g, now - 60)
                c["doğrulandı (filtresiz)"] += j < len(g) and g[j] <= now + 7200
            continue
        c["doğrulandı"] += 1
        c["doğrulandı (filtresiz)"] += 1
        h = (actual - now) / 60
        bpairs["hepsi"].append((actual - now, t - actual))
        if r["published"] == "1":
            bpairs["yayınlanan"].append((actual - now, t - actual))
            count_hour(hourly, now, t, actual)
            if r.get("t_raw"):
                bpairs["yayınlanan, düzeltmesiz"].append((actual - now, int(r["t_raw"]) - actual))
        for lo, hi in HORIZONS:
            if lo <= h < hi:
                for grp in ("hepsi", "yayınlanan" if r["published"] == "1" else "yayınlanmayan"):
                    errs[(grp, lo, hi)].append(t - actual)
    del gapped  # aşağıdaki bölümlerde (1c'deki sıralı tahmin listesi) belleği tepeye eklemesin
    lines.append(f"\nDurak tahminleri (araçların %{int(PRED_SHARE * 100)}'i): {c['tahmin']} tahmin, "
                 f"%{100 * c['doğrulandı'] / max(c['tahmin'], 1):.0f} doğrulandı")
    summary = {"date": day}
    if gap_share is not None:
        verified = c["doğrulandı"] / max(c["tahmin"], 1)
        verified_nogap = c["doğrulandı (filtresiz)"] / max(c["tahmin"], 1)
        lines.append(f"  konum boşluğu > {MAX_GAP} sn olan geçişler (gerçek sayılmaz): %{100 * gap_share:.1f} "
                     f"({n_gap}/{n_pas}); doğrulandı %{100 * verified:.1f}, bu filtre olmasaydı %{100 * verified_nogap:.1f}")

    def ratio(a, b):  # tanımsız oran (0/0) boş kalır, 0 ile karışmaz
        return round(a / b, 3) if b else ""
    # Boş günde de yazılır: aynı gün yeniden ölçülünce önceki ölçümün satırı kalmasın
    gap_row = {"date": day, "gap_share": ratio(n_gap, n_pas), "verified": ratio(c["doğrulandı"], c["tahmin"]),
               "verified_nogap": ratio(c["doğrulandı (filtresiz)"], c["tahmin"]), "passings": n_pas,
               "passings_gap": n_gap, "preds": c["tahmin"], "preds_verified": c["doğrulandı"],
               "preds_verified_nogap": c["doğrulandı (filtresiz)"]}
    for grp in ("hepsi", "yayınlanan", "yayınlanmayan"):
        for lo, hi in HORIZONS:
            e = errs.get((grp, lo, hi))
            if not e or len(e) < 20:
                continue
            ab = [abs(x) for x in e]
            q = statistics.quantiles(ab, n=10)
            lines.append(f"  {grp:13} {lo:02d}-{hi:02d} dk  n {len(e):7}  ort. mutlak {statistics.mean(ab) / 60:4.1f} dk"
                         f"  p90 {q[8] / 60:4.1f}  sapma medyan {statistics.median(e) / 60:+4.1f}")
            if grp == "hepsi":
                summary[f"mae_{lo}_{hi}"] = round(statistics.mean(ab) / 60, 2)
                summary[f"p90_{lo}_{hi}"] = round(q[8] / 60, 2)
    lines.append("\nKaçırtma ölçütü (doğru: otobüs söylenenden en fazla 1 dk erken, 3 dk geç — gösterilen süre 10 dk'yı "
                 "geçince %10'u, en fazla −3/+5 dk; kaçırttı: erken toleransından fazla erken; düzeltmesiz: aynı tahminlerin "
                 "Seviye 2 hâli)")
    wl, ws = window_lines({k: bpairs[k] for k in ("yayınlanan", "yayınlanan, düzeltmesiz")})
    lines += wl
    summary.update(ws)
    hl, warns, early_row = early_lines(day, ws.get("win_early"), hourly)
    lines += hl
    lines[warn_at:warn_at] = warns
    lines.append("\nSektör ölçütü (Transit + Swiftly ETA Accuracy Benchmark; gerçek kalan süreye göre doğru tahmin oranı, "
                 "parantezde söylenenden erken gelen; 15-30 dk bizim uzantımız, puana katılmaz)")
    for grp in ("hepsi", "yayınlanan"):
        res, score = bench(bpairs[grp])
        lines.append(bench_line(grp, res, score))
        if score is not None:
            pre = "bench" if grp == "yayınlanan" else "bench_all"
            summary[f"{pre}_score"] = round(score, 3)
            for (lo, hi), (n, ok, early) in res.items():
                summary[f"{pre}_{lo}_{hi}"] = round(ok, 3)

    # 1c) Kararlılık: aynı araç-durak için 10 dk arayla iki yayında gösterilen varış saatinin değişimi
    prev, jit = {}, collections.defaultdict(list)
    for r in sorted(read(os.path.join(log_dir, f"{day}_preds.csv.gz")), key=lambda r: int(r["now"])):
        if r["published"] != "1":
            continue
        now, t = int(r["now"]), int(r["t"])
        k = (r["vehicle"], r["stop"])
        p = prev.get(k)
        if p and LOG_EVERY - 100 <= now - p[0] <= LOG_EVERY + 100 and p[1] - p[0] >= 600:
            h = (p[1] - p[0]) / 60
            jit["10-20" if h < 20 else "20-40" if h < 40 else "40-60"].append((t - p[1]) / 60)
        prev[k] = (now, t)
    if jit:
        lines.append("\nKararlılık (yayınlanan; 10 dk sonraki tahminde gösterilen varış saatinin değişimi, + = daha geç): " +
                     "  ".join(f"{b} dk: medyan {statistics.median(v):+.1f}, 2 dk'dan fazla geç %{100 * sum(x > 2 for x in v) / len(v):.0f}"
                               f" / erken %{100 * sum(x < -2 for x in v) / len(v):.0f}" for b, v in sorted(jit.items())))
        allv = [x for v in jit.values() for x in v]
        summary.update(jit_late=round(sum(x > 2 for x in allv) / len(allv), 3),
                       jit_early=round(sum(x < -2 for x in allv) / len(allv), 3))

    # 2) Sefer eşleşmeleri
    m = collections.Counter()
    for r in read(os.path.join(log_dir, f"{day}_matches.csv.gz")):
        now = int(r["now"])
        if r["line"] == "Metrobüs":  # grup etiketi tasarım gereği sefere bağlanmaz: oranlara katılmaz
            m["Metrobüs grubu"] += 1
            continue
        m["araç×an"] += 1
        if not r["trip"]:
            continue
        m["eşleşti"] += 1
        pub = r["published"] == "1"
        m["yayınlandı"] += pub
        cur = current_task(tasks, opens, r["vehicle"], now)
        if not cur:
            m["arşivde görev yok" + (" (yayınlanan)" if pub else "")] += 1
            continue
        start, _, code, planned = cur
        ok = same_trip(code, planned, r["trip_route"], int(r["planned"]))
        # Otobüs kendi seferinden çok geç çıkınca saati tutan sonraki planlı sefere bağlanır; arşiv asıl seferine
        # yazar. Kalkış doğruysa fiziksel otobüs ve durak tahminleri doğrudur, sadece sefer etiketi farklıdır
        # (22 Ekim: yayınlanan aynı hat-yön yanlışlarının %61'i).
        dep_ok = ok or (r["dep"] != "" and abs(int(r["dep"]) - start) <= DEP_OK
                        and code.split("_")[:2] == r["trip_route"].split("_")[:2])
        m["doğru"] += ok
        m["kalkış doğru"] += dep_ok
        m["kontrol"] += 1
        if pub:
            m["doğru (yayınlanan)"] += ok
            m["kalkış doğru (yayınlanan)"] += dep_ok
            m["kontrol (yayınlanan)"] += 1
            if r.get("block"):
                m[f"blok {r['block']} kontrol"] += 1
                m[f"blok {r['block']} doğru"] += ok
    lines.append(f"\nSefer eşleşmeleri: {m['araç×an']} araç×an (Metrobüs grubu hariç; grup {m['Metrobüs grubu']}), "
                 f"eşleşen %{100 * m['eşleşti'] / max(m['araç×an'], 1):.0f},"
                 f" yayınlanan %{100 * m['yayınlandı'] / max(m['araç×an'], 1):.0f}")
    lines.append(f"  doğru sefer: hepsi %{100 * m['doğru'] / max(m['kontrol'], 1):.1f}, yayınlanan "
                 f"%{100 * m['doğru (yayınlanan)'] / max(m['kontrol (yayınlanan)'], 1):.1f}; sefer ya da kalkışı doğru: "
                 f"hepsi %{100 * m['kalkış doğru'] / max(m['kontrol'], 1):.1f}, yayınlanan "
                 f"%{100 * m['kalkış doğru (yayınlanan)'] / max(m['kontrol (yayınlanan)'], 1):.1f}; "
                 f"yayınlanan ama arşivde o an görev yok: {m['arşivde görev yok (yayınlanan)']}")
    if m["blok agree kontrol"]:
        lines.append(f"  blokla doğrulanan yayınlar: {m['blok agree kontrol']} araç×an, doğru sefer "
                     f"%{100 * m['blok agree doğru'] / m['blok agree kontrol']:.1f}")
        summary["block_agree_ok"] = round(m["blok agree doğru"] / m["blok agree kontrol"], 3)
    summary.update({"match_rate": round(m["eşleşti"] / max(m["araç×an"], 1), 3),
                    "publish_rate": round(m["yayınlandı"] / max(m["araç×an"], 1), 3),
                    "trip_ok": round(m["doğru"] / max(m["kontrol"], 1), 3),
                    "trip_ok_published": round(m["doğru (yayınlanan)"] / max(m["kontrol (yayınlanan)"], 1), 3),
                    "dep_ok_published": round(m["kalkış doğru (yayınlanan)"] / max(m["kontrol (yayınlanan)"], 1), 3),
                    "published_ghost": m["arşivde görev yok (yayınlanan)"]})

    # 2b) Kapsam
    hours = coverage(tasks, opens, os.path.join(log_dir, f"{day}_matches.csv.gz"))
    tot = [sum(c[i] for c in hours.values()) for i in range(3)]
    if tot[0]:
        missing = [h for h in range(24) if h not in hours]
        lines.append(f"\nKapsam (arşive göre seferde olan otobüsler, kayıt anlarında): durak ekranında tahmin "
                     f"%{100 * tot[1] / tot[0]:.0f}, rota motoruna yayın %{100 * tot[2] / tot[0]:.0f}; "
                     f"kayıt olmayan saatler (veri yok): {', '.join(f'{h:02d}' for h in missing) or '-'}")
        lines.append("  saat: " + "  ".join(f"{h:02d} %{100 * c[1] / c[0]:.0f}/%{100 * c[2] / c[0]:.0f}"
                                           for h, c in sorted(hours.items()) if c[0]))
        summary.update(cov_board=round(tot[1] / tot[0], 3), cov_route=round(tot[2] / tot[0], 3),
                       cov_hours=24 - len(missing))

    # 3) Kalkış gecikmeleri (henüz kalkmamış seferler)
    dpath = os.path.join(log_dir, f"{day}_deps.csv.gz")
    if os.path.exists(dpath):
        from .replay import actual_departures, find_actual
        idx = actual_departures(archive_path(archive_dirs, day.replace("-", "")))
        e, on = [], []
        for r in read(dpath):
            now, planned, dep = int(r["now"]), int(r["planned"]), int(r["dep"])
            actual = find_actual(idx, r["route"], planned)
            if actual is not None and actual >= now:
                (e if dep > planned else on).append((dep - actual, planned - actual))
        if on:  # aracı izlenen, zamanında yayınlanan seferler (DEP_PUBLISH_ONTIME)
            lines.append(f"\nZamanında yayınlanan kalkışlar (aracı izleniyor, tarife saati): {len(on)} doğrulanan, ort. mutlak "
                         f"{statistics.mean(abs(x[0]) for x in on) / 60:.1f} dk, 3+ dk erken kalkan "
                         f"%{100 * sum(x[0] > 180 for x in on) / len(on):.0f}")
            summary.update(dep_ontime_n=len(on), dep_ontime_miss=round(sum(x[0] > 180 for x in on) / len(on), 3))
        if e:
            mae = [statistics.mean(abs(x[j]) for x in e) / 60 for j in (0, 1)]
            miss = [sum(x[j] > 180 for x in e) / len(e) for j in (0, 1)]
            lines.append(f"\nKalkış gecikmeleri: {len(e)} doğrulanan, ort. mutlak {mae[0]:.1f} dk (planlı {mae[1]:.1f}),"
                         f" 3+ dk geç söylenen %{100 * miss[0]:.0f} (planlı %{100 * miss[1]:.0f})")
            summary.update({"dep_n": len(e), "dep_mae": round(mae[0], 2), "dep_mae_planned": round(mae[1], 2),
                            "dep_miss": round(miss[0], 3)})

    # 1b) Gölge Seviye 3 LightGBM
    gpath = os.path.join(log_dir, f"{day}_gbm.csv.gz")
    if os.path.exists(gpath):
        gl, gs = gbm_report(gpath, tr)
        lines += gl
        summary.update(gs)

    # 4) Gölge kalkış modeli
    spath = os.path.join(log_dir, f"{day}_depshadow.csv.gz")
    if os.path.exists(spath):
        from .replay import actual_departures
        sl, ss = shadow_report(spath, actual_departures(archive_path(archive_dirs, day.replace("-", ""))))
        lines += sl
        summary.update(ss)

    text = "\n".join(lines)
    os.makedirs(report_dir, exist_ok=True)
    daily = os.path.join(report_dir, "daily.csv")
    cols = ["date"] + [f"{k}_{lo}_{hi}" for lo, hi in HORIZONS for k in ("mae", "p90")] + \
        ["match_rate", "publish_rate", "trip_ok", "trip_ok_published", "published_ghost", "dep_n", "dep_mae",
         "dep_mae_planned", "dep_miss", "depm_n", "depm_mae_planned", "depm_mae_block", "depm_mae", "depm_pub_n",
         "depm_pub_miss", "dep_ok_published", "bench_score", "bench_all_score", "win_ok", "win_early", "cov_board", "cov_route", "cov_hours", "dep_ontime_n", "dep_ontime_miss", "jit_late",
         "jit_early", "block_agree_ok"] + \
        [f"bench_{lo}_{hi}" for lo, hi, *_ in BENCH + [BENCH_EXT]] + ["gbm_bench_pub", "gbm_bench_gbm"] + \
        [f"gbm_{k}_{lo}_{hi}" for lo, hi in HORIZONS for k in ("pub", "mae")]
    rows = [r for r in csv.DictReader(open(daily))] if os.path.exists(daily) else []
    rows = [r for r in rows if r["date"] != day] + [{k: summary.get(k, "") for k in cols}]

    def write_daily(f):  # oku-değiştir-yaz: yarıda ölürse bütün geçmiş kaybolmasın
        w = csv.DictWriter(f, fieldnames=cols, restval="")
        w.writeheader()
        w.writerows(sorted(rows, key=lambda r: r["date"]))
    _write_atomic(daily, write_daily)
    # Günlük rapor en son: gece işi bu dosyayı "adım tamam" sayıyor, özet satırı yazılmadan görünmemeli
    _write_atomic(os.path.join(report_dir, f"{day}.txt"), lambda f: f.write(text + "\n"))
    try:
        write_gap_summary(report_dir, gap_row)
    except Exception:  # ek özet: düşerse rapor ve daily.csv yazılmış kalır, öz-ölçüm düşmez
        log.exception("%s yazılamadı (%s)", GAP_SUMMARY, day)
    try:
        write_day_row(report_dir, EARLY_SUMMARY, EARLY_FIELDS, early_row)
    except Exception:  # aynı: ek özet öz-ölçümü düşürmez
        log.exception("%s yazılamadı (%s)", EARLY_SUMMARY, day)
    print(text)


def verified_actual(lst, now):
    """truth() listesinde tahmin anından sonraki ilk gerçek geçiş (now − 60 … now + 7200 sn) ya da None."""
    i = bisect.bisect_left(lst, (now - 60,)) if lst else 0
    if not lst or i >= len(lst) or lst[i][0] > now + 7200:
        return None
    return lst[i][0]


def count_hour(hourly, now, t, actual):
    """Yayınlanan, doğrulanan tahmin → saatlik kaçırtma sayacı (tahmin anının saati, İstanbul). window_lines ile aynı
    ölçüt (0–60 dk, eta.asym.tolerances). Saati hesaplanamayan (datetime aralığı dışı) zaman damgası yalnız bu
    sayımdan düşer; günlük raporun geri kalanı etkilenmez."""
    if not 0 <= actual - now < 60 * HORIZONS[-1][1]:
        return
    try:
        hour = datetime.fromtimestamp(now, IST).hour
    except (ValueError, OverflowError, OSError):
        return
    hc = hourly[hour]
    hc[0] += 1
    hc[1] += t - actual > tolerances(t - now)[0]


def early_only(day, log_dir, passings_dir, report_dir):
    """Yalnız daily_early.csv satırı (gece işi telafisi: rapor var, ek özetin satırı yazılamamış). evaluate ile aynı
    tahminler ve ölçüt; geçişler ve tahmin kaydı birer kez okunur, rapor/daily.csv/daily_gap.csv'ye dokunulmaz.
    → özet satırı"""
    tr = truth(os.path.join(passings_dir, f"{day}.csv.gz"))
    pairs, hourly = [], collections.defaultdict(lambda: [0, 0])
    for r in read(os.path.join(log_dir, f"{day}_preds.csv.gz")):
        if r["published"] != "1":
            continue
        now, t = int(r["now"]), int(r["t"])
        actual = verified_actual(tr.get((r["vehicle"], r["stop"])), now)
        if actual is None:
            continue
        pairs.append((actual - now, t - actual))
        count_hour(hourly, now, t, actual)
    _, ws = window_lines({"yayınlanan": pairs})
    _, _, row = early_lines(day, ws.get("win_early"), hourly)
    os.makedirs(report_dir, exist_ok=True)
    write_day_row(report_dir, EARLY_SUMMARY, EARLY_FIELDS, row)
    return row


def early_lines(day, win_early, hourly):
    """Yayınlanan tahminlerde kaçırtma: saatlik rapor satırı, eşik uyarıları (EARLY_WARN, EARLY_HOUR_WARN) ve
    daily_early.csv satırı. win_early: window_lines'ın günlük değeri (daily.csv'deki); hourly: saat → [n, kaçırttı].
    → (rapor satırları, uyarı satırları, özet satırı)"""
    lines, warns = [], []
    shown = [(h, n, e / n) for h, (n, e) in sorted(hourly.items()) if n >= EARLY_HOUR_SHOW_N]
    if shown:
        lines.append("  saat başına (yayınlanan, tahmin anı; kaçırttı %, n): " +
                     "  ".join(f"{h:02d} %{100 * r:.1f} ({n})" for h, n, r in shown))
    if win_early is not None and win_early >= EARLY_WARN:
        warns.append(f"UYARI: yayınlanan tahminlerde kaçırtma %{100 * win_early:.1f} (eşik %{100 * EARLY_WARN:.0f}); "
                     "otobüs söylenenden erken geliyor: düzeltme tablosu ve takvim (okul tatili, gün tipi) "
                     "kontrol edilmeli.")
    over = [(h, n, r) for h, n, r in shown if n >= EARLY_HOUR_MIN_N and r >= EARLY_HOUR_WARN]
    if over:
        warns.append(f"UYARI: saatlik kaçırtma %{100 * EARLY_HOUR_WARN:.0f} ve üstü (n ≥ {EARLY_HOUR_MIN_N}): " +
                     ", ".join(f"{h:02d} %{100 * r:.1f} (n {n})" for h, n, r in over) + ".")
    big = [x for x in shown if x[1] >= EARLY_HOUR_MIN_N]
    worst = max(big, key=lambda x: x[2]) if big else None
    row = {"date": day, "win_early": "" if win_early is None else win_early, "early_warn": int(bool(warns)),
           "hour_max": f"{worst[0]:02d}" if worst else "", "hour_max_early": round(worst[2], 3) if worst else "",
           "hour_max_n": worst[1] if worst else "", "hours_warn": " ".join(f"{h:02d}" for h, _, _ in over),
           "hourly": " ".join(f"{h:02d}:{n}:{e}" for h, (n, e) in sorted(hourly.items()) if n)}
    return lines, warns, row


def write_gap_summary(report_dir, row):
    """Konum boşluğu filtresinin günlük payı ve filtreli/filtresiz "doğrulandı": reports/daily_gap.csv, gün başına
    tek satır (aynı gün yeniden yazılır). daily.csv'ye sütun eklenmez: önceki sürüme geri dönülünce eski kod
    bilmediği sütunda düşerdi. Bu dosyada bilinmeyen sütunlar (sonraki sürümler) korunur."""
    write_day_row(report_dir, GAP_SUMMARY, GAP_FIELDS, row)


def write_day_row(report_dir, name, base_fields, row):
    """reports/<name>: gün başına tek satır, atomik (aynı gün yeniden yazılır, bilinmeyen sütunlar korunur). Dosya
    okunamıyorsa (geçersiz UTF-8, bozuk CSV, başlıkta date yok) <name>.bozuk-<zaman> adıyla kenara alınır (içeriği
    aynen kalır) ve yeni dosya bu satırla kurulur; diğer günlerin satırlarını gece işi telafisi yeniden yazar."""
    path = os.path.join(report_dir, name)
    fields, rows = list(base_fields), []
    if os.path.exists(path):
        try:
            with open(path, newline="", encoding="utf-8") as f:
                rd = csv.DictReader(f, strict=True)
                if rd.fieldnames is not None and "date" not in rd.fieldnames:
                    raise csv.Error(f"başlıkta date yok: {','.join(rd.fieldnames)}")
                old = [k for k in rd.fieldnames or [] if k not in fields]
                rows = [r for r in rd if r.get("date") != row["date"]]
            fields += old
        except (UnicodeDecodeError, csv.Error) as e:
            stamp = datetime.now(IST).strftime("%Y%m%d%H%M%S")
            bad, k = f"{path}.bozuk-{stamp}", 1
            while os.path.lexists(bad):
                k += 1
                bad = f"{path}.bozuk-{stamp}-{k}"
            os.replace(path, bad)
            log.warning("%s okunamadı (%s): %s olarak kenara alındı, yeniden kuruluyor", path, e, bad)
            rows = []

    def write(f):
        w = csv.DictWriter(f, fieldnames=fields, restval="", extrasaction="ignore")
        w.writeheader()
        w.writerows(sorted(rows + [row], key=lambda r: r.get("date") or ""))
    _write_atomic(path, write)


def main(argv=None):
    """python3 -m live.selfcheck --early-only --date D: yalnız daily_early.csv satırı (scripts/vm/nightly.py telafisi).
    Tam öz-ölçüm: python3 -m live selfcheck."""
    import argparse
    p = argparse.ArgumentParser(description=main.__doc__)
    p.add_argument("--early-only", action="store_true")
    p.add_argument("--date", required=True)
    p.add_argument("--log-dir", default="data/derived/live_log")
    p.add_argument("--passings", default="data/derived/passings")
    p.add_argument("--reports", default="data/derived/reports")
    a = p.parse_args(argv)
    if not a.early_only:
        p.error("yalnız --early-only (tam öz-ölçüm: python3 -m live selfcheck)")
    row = early_only(a.date, a.log_dir, a.passings, a.reports)
    print(f"{a.date}: {EARLY_SUMMARY} satırı yazıldı (kaçırtma {row['win_early']}, uyarı {row['early_warn']})")


if __name__ == "__main__":
    main()
