"""ETA.

    python3 -m eta build-priors                     # 1 yıllık arşivden gün tipi oranları (ayda bir yeter)
    python3 -m eta build-table                      # gece: son 28 günün geçişlerinden tablo
    python3 -m eta build-uncertainty                # gece: son 14 günün canlı hatalarından p10/p50/p90
    python3 -m eta build-correction                 # gece: son 14 günün canlı hatalarından Seviye 3 düzeltme

    python3 -m eta bench --label base               # sabit günlerde Seviye 1/2 karnesi (eta/bench.py)
    python3 -m eta bench-compare data/derived/bench/base.json data/derived/bench/aday.json

    python3 -m eta evaluate --train data/derived/passings/2026-10-13.csv.gz data/derived/passings/2026-10-14.csv.gz \
        --test data/derived/passings/2026-10-15.csv.gz
"""
import argparse
import os

from .evaluate import evaluate


def main():
    p = argparse.ArgumentParser(prog="eta")
    sub = p.add_subparsers(dest="cmd", required=True)
    e = sub.add_parser("evaluate", help="Seviye 1 segment tablosunu eğit, test gününde ölç")
    e.add_argument("--train", nargs="+", required=True)
    e.add_argument("--test", required=True)
    e.add_argument("--city-mode", default="sum", choices=["sum", "wmedian", "logmean"],
                   help="şehir oranının hesabı (eta/live.py ratio_of)")
    e.add_argument("--zones", nargs="?", const="data/gtfs/iett.gtfs.zip",
                   help="yönlü bölge düzeltmesi (durak koordinatları için İETT GTFS)")
    e.add_argument("--incomplete", action="store_true", help="henüz bitmemiş segmentlerden alt sınır")
    bn = sub.add_parser("bench", help="sabit günlerde Seviye 1/2 karnesi (ref/eta_bench.json; eta/bench.py)")
    bn.add_argument("--label", required=True, help="çalıştırmanın adı (karşılaştırmada görünür)")
    bn.add_argument("--out", help="karne JSON (varsayılan data/derived/bench/<label>.json)")
    bn.add_argument("--passings", default="data/derived/passings")
    bn.add_argument("--sets", nargs="+", default=["tune"], choices=["tune", "holdout", "new"],
                    help="ölçülecek gün kümeleri; holdout'a sadece karar öncesi bak")
    bn.add_argument("--rolling", type=int, default=0, help="'new' kümesi: listede olmayan en yeni N gün")
    bn.add_argument("--days", nargs="+", help="küme yerine bu günler (YYYY-MM-DD)")
    bn.add_argument("--table-days", type=int, default=14, help="test gününden önceki kaç günle tablo")
    bn.add_argument("--priors", default="data/derived/priors.pkl")
    bn.add_argument("--gtfs", default="data/gtfs/iett.gtfs.zip", help="yönlü bölge için duraklar; '' kapatır")
    bn.add_argument("--sample", type=float, default=0.2, help="seferlerin bu kadarından başlangıç (sabit örnek)")
    bn.add_argument("--jobs", type=int, default=min(4, os.cpu_count() or 1))
    bn.add_argument("--cache", default="data/derived/bench/cache", help="test günü tabloları; '' kapatır")
    bc = sub.add_parser("bench-compare", help="iki bench karnesini aynı günlerde eşli karşılaştır")
    bc.add_argument("a", help="taban karne")
    bc.add_argument("b", help="aday karne")
    bc.add_argument("--method", default="seviye 2", choices=["hat hızı", "seviye 1", "seviye 2"])
    b = sub.add_parser("build-table",help="son N günün geçişlerinden segment tablosu kur, dosyaya yaz (gece işi)")
    b.add_argument("--passings", default="data/derived/passings")
    b.add_argument("--days", type=int, default=28)
    b.add_argument("--out", default="data/derived/segment_table.pkl")
    b.add_argument("--priors", default="data/derived/priors.pkl", help="arşiv önbilgisi (varsa tabloya gömülür)")
    q = sub.add_parser("build-priors", help="1 yıllık görev arşivinden gün tipi oranları ve kalkış gecikmesi")
    q.add_argument("--archive", default="data/archive")
    q.add_argument("--days", type=int, default=365)
    q.add_argument("--end", help="YYYYMMDD; bu günden sonrası kullanılmaz (sızıntısız ölçüm için)")
    q.add_argument("--out", default="data/derived/priors.pkl")
    s = sub.add_parser("evaluate-schedule", help="planlı tarifelerin gerçek durak geçişlerine yakınlığı")
    s.add_argument("--gtfs", nargs="+", required=True)
    s.add_argument("--passings", required=True)
    s.add_argument("--archive", nargs="+", default=["data/archive", "data/archive_tasks"])
    s.add_argument("--labels", nargs="+", help="tarifelerin kısa adları (özet sütunları için)")
    s.add_argument("--report", help="rapor dosyası")
    s.add_argument("--summary", help="gün başına bir satırlık özet CSV")
    u = sub.add_parser("build-uncertainty", help="canlı öz-ölçüm kayıtlarının hatalarından belirsizlik tablosu")
    u.add_argument("--log-dir", default="data/derived/live_log")
    u.add_argument("--passings", default="data/derived/passings")
    u.add_argument("--days", type=int, default=14)
    u.add_argument("--extra", nargs="*", default=[], help="ek hata kayıtları (live replay --resid-dump)")
    u.add_argument("--out", default="data/derived/uncertainty.pkl")
    c = sub.add_parser("build-correction", help="canlı öz-ölçüm kayıtlarından Seviye 3 düzeltme tablosu")
    c.add_argument("--log-dir", default="data/derived/live_log")
    c.add_argument("--passings", default="data/derived/passings")
    c.add_argument("--days", type=int, default=14)
    c.add_argument("--out", default="data/derived/correction.pkl")
    ab = sub.add_parser("build-asym", help="kaçırtma düzeltmesi tablosu (canlı kayıttan; eta.asym)")
    ab.add_argument("--log-dir", default="data/derived/live_log")
    ab.add_argument("--passings", default="data/derived/passings")
    ab.add_argument("--days", type=int, default=14)
    ab.add_argument("--since", help="YYYY-MM-DD: sadece bu günden sonraki kayıtlar (yayındaki tahmin değiştiyse)")
    ab.add_argument("--target-day", help="YYYY-MM-DD: tablonun kullanılacağı gün; verilirse okul günü / okul tatili "
                                         "ayrımı (eta.asym.select_days, ref/takvim.csv); verilmezse bütün günler")
    ab.add_argument("--calendar", default=None, help="takvim (varsayılan ref/takvim.csv)")
    ab.add_argument("--out", default="data/derived/asym.json")
    gf = sub.add_parser("gbm-features", help="LightGBM girdi tablosu: bir günün canlı tahmin kaydı + durak geçişleri")
    gf.add_argument("--day", required=True, help="YYYY-MM-DD")
    gf.add_argument("--log-dir", default="data/derived/live_log")
    gf.add_argument("--passings", default="data/derived/passings")
    gf.add_argument("--out-dir", default="data/derived/gbm_features")
    gf.add_argument("--traffic", default="data/raw/traffic_index", help="trafik indeksi ham kaydı (yoksa girdisiz)")
    gf.add_argument("--known-lag", type=int, help="diğer araç geçişinin bilinme gecikmesi sn (varsayılan KNOWN_LAG)")
    gf.add_argument("--live-only", action="store_true",
                    help="diğer araç süreleri sadece canlıda etiketli araçlardan (canlıda bilinebilecek kadar)")
    gl = sub.add_parser("gbm-label", help="Seviye 3 gölge kaydı (canlı girdiler) + durak geçişleri → eğitim satırları")
    gl.add_argument("--day", required=True, help="YYYY-MM-DD")
    gl.add_argument("--log-dir", default="data/derived/live_log")
    gl.add_argument("--passings", default="data/derived/passings")
    gl.add_argument("--out-dir", default="data/derived/gbm_live_features")
    gt = sub.add_parser("gbm-train", help="LightGBM Seviye 3 (ML ortamı): gün dışarıda bırakma ölçümü ve model")
    gt.add_argument("--features", default="data/derived/gbm_features")
    gt.add_argument("--test-days", type=int, default=3)
    gt.add_argument("--out", help="bütün günlerle eğitilen model (LightGBM metin biçimi)")
    gt.add_argument("--report", help="ölçüm raporu dosyası")
    gt.add_argument("--sets", nargs="+", help="sadece bu girdi kümeleri (eta.gbm.FEATURE_SETS adları)")
    gt.add_argument("--days", type=int, help="sadece en yeni bu kadar gün")
    gt.add_argument("--sample", type=float, help="her günün satırlarından alınacak pay (0–1; varsayılan hepsi)")
    db = sub.add_parser("dep-build", help="kalkış gecikmesi girdi tablosu (görev arşivinden)")
    db.add_argument("--archive", nargs="+", default=["data/archive"])
    db.add_argument("--start", required=True, help="YYYY-MM-DD")
    db.add_argument("--end", required=True, help="YYYY-MM-DD (dahil)")
    db.add_argument("--out-dir", default="data/derived/dep_features")
    dtr = sub.add_parser("dep-train", help="kalkış gecikmesi LightGBM ölçümü (ML ortamı)")
    dtr.add_argument("--features", nargs="+", default=["data/derived/dep_features"],
                     help="girdi dizinleri (arşivden: dep_features, canlı gölge kaydından: dep_live_features)")
    dtr.add_argument("--test-days", nargs="*", default=[])
    dtr.add_argument("--report", help="ölçüm raporu dosyası")
    dtr.add_argument("--save", help="ölçüm yerine son günlerle yüzde 30 dilim modeli eğitip buraya kaydet")
    dl = sub.add_parser("dep-label", help="canlı gölge kalkış kaydını gerçek kalkışlarla eğitim verisine çevir")
    dl.add_argument("--day", required=True, help="YYYY-MM-DD")
    dl.add_argument("--log-dir", default="data/derived/live_log")
    dl.add_argument("--archive", nargs="+", default=["data/archive"])
    dl.add_argument("--out-dir", default="data/derived/dep_live_features")
    dh = sub.add_parser("dep-history", help="bugün için güzergah×gün tipi×saat gecikme ve süre tablosu (canlı girdi)")
    dh.add_argument("--archive", nargs="+", default=["data/archive"])
    dh.add_argument("--day", help="YYYY-MM-DD (varsayılan bugün, İstanbul)")
    dh.add_argument("--out", default="data/derived/dep_hist.pkl")
    a = p.parse_args()
    if a.cmd == "bench":
        from .bench import bench
        bench(a.passings, a.label, a.out or os.path.join("data/derived/bench", f"{a.label}.json"), a.sets, a.rolling,
              a.table_days, a.priors or None, a.gtfs or None, a.sample, a.jobs, a.cache or None, days=a.days)
        return
    if a.cmd == "bench-compare":
        from .bench import compare
        print(compare(a.a, a.b, a.method))
        return
    if a.cmd == "dep-build":
        from datetime import date, timedelta
        from .depgbm import build as dbuild
        d0, d1 = date.fromisoformat(a.start), date.fromisoformat(a.end)
        dbuild(a.archive, [d0 + timedelta(days=i) for i in range((d1 - d0).days + 1)], a.out_dir)
        return
    if a.cmd == "dep-label":
        from matching.history import archive_path
        from .depgbm import label_shadow
        os.makedirs(a.out_dir, exist_ok=True)
        label_shadow(os.path.join(a.log_dir, f"{a.day}_depshadow.csv.gz"), archive_path(a.archive, a.day.replace("-", "")),
                     os.path.join(a.out_dir, f"{a.day}.csv.gz"))
        return
    if a.cmd == "dep-history":
        from datetime import date, datetime, timedelta, timezone
        from .depgbm import save_history
        day = date.fromisoformat(a.day) if a.day else datetime.now(timezone(timedelta(hours=3))).date()
        save_history(a.archive, day, a.out)
        return
    if a.cmd == "dep-train":
        if a.save:
            from .depgbm import train_save
            train_save(a.features, a.save)
            return
        from .depgbm import evaluate as devaluate
        text = devaluate(a.features, a.test_days)
        if a.report:
            with open(a.report, "w") as f:
                f.write(text + "\n")
        return
    if a.cmd == "gbm-features":
        from .gbm_features import write_day
        os.makedirs(a.out_dir, exist_ok=True)
        out = os.path.join(a.out_dir, f"{a.day}.csv.gz")
        if a.known_lag is not None:
            from . import gbm_features
            gbm_features.KNOWN_LAG = a.known_lag
        keep = None
        if a.live_only:
            from .gbm_features import live_labeled
            keep = live_labeled(os.path.join(a.log_dir, f"{a.day}_matches.csv.gz"))
        n = write_day(a.day, os.path.join(a.log_dir, f"{a.day}_preds.csv.gz"),
                      os.path.join(a.passings, f"{a.day}.csv.gz"), out, a.traffic, keep)
        print(f"{a.day}: {n} satır → {out}")
        return
    if a.cmd == "gbm-label":
        from .gbm_features import label_live
        os.makedirs(a.out_dir, exist_ok=True)
        out = os.path.join(a.out_dir, f"{a.day}.csv.gz")
        n = label_live(a.day, os.path.join(a.log_dir, f"{a.day}_gbm.csv.gz"), os.path.join(a.passings, f"{a.day}.csv.gz"),
                       out)
        print(f"{a.day}: {n} satır → {out}")
        return
    if a.cmd == "gbm-train":
        from .gbm import evaluate as gevaluate
        from .gbm import FEATURE_SETS
        text = gevaluate(a.features, a.test_days, a.out, {k: FEATURE_SETS[k] for k in a.sets} if a.sets else None,
                         a.days, a.sample)
        if a.report:
            with open(a.report, "w") as f:
                f.write(text + "\n")
        return
    if a.cmd == "build-correction":
        import glob
        from .correction import build as cbuild, rows_from_live_log, save as csave
        rows, used = [], []
        for lp in sorted(glob.glob(os.path.join(a.log_dir, "*_preds.csv.gz")))[-a.days:]:
            day = os.path.basename(lp)[:10]
            pp = os.path.join(a.passings, f"{day}.csv.gz")
            if os.path.exists(pp):
                rows += rows_from_live_log(lp, pp)
                used.append(day)
        tab = cbuild(rows)
        csave(tab, a.out)
        print(f"{len(rows)} tahmin ({', '.join(used) or '-'}): {len(tab)} hücre → {a.out}")
        return
    if a.cmd == "build-asym":
        import glob
        from .asym import SINCE, build as abuild, save as asave
        from .correction import rows_from_live_log
        per, used = {}, []
        for lp in sorted(glob.glob(os.path.join(a.log_dir, "*_preds.csv.gz")))[-a.days:]:
            day = os.path.basename(lp)[:10]
            pp = os.path.join(a.passings, f"{day}.csv.gz")
            if day >= max(SINCE, a.since or "") and os.path.exists(pp):
                per[day] = rows_from_live_log(lp, pp)
                used.append(day)
        sel = select_asym_days(a, per, used) if a.target_day else None
        if sel:
            used = sel["used"]
        rows = [r for d in used for r in per[d]]
        del per
        tab = abuild(rows)
        if sel:
            tab["day_selection"] = sel  # eski okuyucu (eta.asym.load) yalnız "buckets"a bakar
        asave(tab, a.out)
        print(f"{len(rows)} tahmin ({', '.join(used) or '-'}) → {a.out}")
        if sel:
            print(f"  gün seçimi: hedef {sel['target']} ({sel['target_kind']}), kural {sel['rule']}; "
                  f"dışlanan {', '.join(sel['excluded']) or '-'}" + (f"; not: {sel['note']}" if sel.get("note") else ""))
        for b in tab["buckets"]:
            print(f"  {b['lo'] // 60:2}-{b['hi'] // 60:2} dk n {b['n']:7}  " +
                  (f"×{b['f']:.2f} −{b['c']} sn  kaçırttı %{100 * b['early']:.0f}  pencere içinde %{100 * b['hit']:.0f}"
                   if "f" in b else "kaydırma yok"))
        return
    if a.cmd == "build-uncertainty":
        import glob
        from .uncertainty import build as ubuild, load_resid_csv, resid_from_live_log, save as usave
        rows = []
        logs = sorted(glob.glob(os.path.join(a.log_dir, "*_preds.csv.gz")))[-a.days:]
        used = []
        for lp in logs:
            day = os.path.basename(lp)[:10]
            pp = os.path.join(a.passings, f"{day}.csv.gz")
            if os.path.exists(pp):
                rows += resid_from_live_log(lp, pp)
                used.append(day)
        for x in a.extra:
            rows += load_resid_csv(x)
        tab = ubuild(rows)
        usave(tab, a.out)
        print(f"{len(rows)} hata ({', '.join(used) or '-'} + {len(a.extra)} ek kayıt): {len(tab)} hücre → {a.out}")
        return
    if a.cmd == "evaluate-schedule":
        from .evaluate_schedule import evaluate as evs
        evs(a.gtfs, a.passings, a.archive, a.report, a.summary, a.labels)
        return
    if a.cmd == "build-priors":
        from .priors import build, save
        pr = build(a.archive, a.days, a.end)
        save(pr, a.out)
        print(f"{pr['days']} gün {pr['range']}: hat oranı {len(pr['ratio'])}, şehir oranı {len(pr['city_ratio'])}, "
              f"kalkış gecikmesi {len(pr['delay'])} → {a.out}")
        return
    if a.cmd == "build-table":
        build_table(a)
        return
    evaluate(a.train, a.test, city_mode=a.city_mode, zones_gtfs=a.zones, incomplete=a.incomplete)


def select_asym_days(a, per, used):
    """build-asym --target-day: okul günü / okul tatili gün seçimi (eta.asym.select_days). Seçim düşerse bütün günler
    kullanılır (tablo yine kurulur), neden meta veride ve çıktıda."""
    from datetime import date
    from .asym import CALENDAR, bucket_counts, school_calendar, select_days
    try:
        cal = school_calendar(a.calendar or CALENDAR)
        _, sel = select_days({date.fromisoformat(d): bucket_counts(per[d]) for d in used},
                             date.fromisoformat(a.target_day), cal)
        if sel["calendar"] != "ok":
            print(f"UYARI: takvim güvenilmez ya da kapsamı dışında ({a.calendar or CALENDAR}: {sel['calendar']}, "
                  f"{sel['calendar_note']}); okul tatili ayrımı yapılmıyor")
        return sel
    except Exception as e:  # seçim hatası tablo kurulumunu durdurmasın
        print(f"UYARI: gün seçimi yapılamadı ({e!r}); bütün günler kullanılıyor")
        return {"target": a.target_day, "target_kind": None, "rule": "hepsi (hata)", "note": repr(e),
                "used": list(used), "excluded": []}


def build_table(a):
    import os
    from .segments import Table
    from .table_inputs import table_files
    files = table_files(a.passings, a.days)
    t = Table()
    for f in files:
        t.add_file(f)
    t.finalize()
    if a.priors and os.path.exists(a.priors):
        from .priors import load
        t.set_priors(load(a.priors))
    tmp = a.out + ".tmp"
    t.save(tmp)
    os.replace(tmp, a.out)
    n_seg, n_slot = t.counts()
    print(f"{len(files)} gün ({os.path.basename(files[0])[:10]} – {os.path.basename(files[-1])[:10]}): "
          f"{n_seg} segment, {n_slot} segment×15dk → {a.out}")


if __name__ == "__main__":
    main()
