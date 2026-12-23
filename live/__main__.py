"""Canlı tahmin.

    python3 -m live replay --date 2026-10-15 --sample 0.2 --start 7 --end 10
    python3 -m live serve                                   # canlı (VM)
    python3 -m live serve --replay 2026-10-15 --start 8 --shift-days 7   # MOTIS ile deneme
    python3 -m live selfcheck --date 2026-10-17            # dünün canlı tahminlerini ölç (gece işi)
"""
import argparse
import logging

P = "data/derived/passings"


def main():
    p = argparse.ArgumentParser(prog="live")
    sub = p.add_subparsers(dest="cmd", required=True)
    r = sub.add_parser("replay", help="kaydedilmiş günü canlı motordan geçir, durak geçişleriyle ölç")
    r.add_argument("--date", required=True)
    r.add_argument("--truth", help="o günün durak geçişleri (varsayılan: passings/<tarih>.csv.gz)")
    r.add_argument("--sample", type=float, default=0.2, help="araçların bu kadarı (hız için)")
    r.add_argument("--start", type=int, default=7, help="ölçüm başlangıç saati (bir saat önceden ısınır)")
    r.add_argument("--end", type=int, default=10)
    r.add_argument("--every", type=int, default=5, help="dk; tahminler bu aralıkla kaydedilir")
    r.add_argument("--match-dump", help="sefer eşleşmesi özelliklerini ve doğruluğunu bu CSV'ye yaz")
    r.add_argument("--resid-dump", help="doğrulanan tahminlerin hatalarını bu CSV'ye yaz (belirsizlik tablosu)")
    r.add_argument("--table", help="hazır segment tablosu (verilmezse --train-passings'ten kurulur)")
    r.add_argument("--departures", action="store_true", help="henüz kalkmamış seferlerin kalkış tahminini de ölç")
    r.add_argument("--coverage-dump", help="seferdeki araçların etiket durumunu bu CSV.gz'ye yaz (kapsama analizi)")
    r.add_argument("--dep-model", help="kalkış modeli (eta dep-train --save); verilirse blok kuralı yerine")
    r.add_argument("--dep-hist", help="kalkış geçmiş tablosu (eta dep-history)")
    r.add_argument("--dep-dump", help="kalkış tahmini satırlarını bu pickle'a yaz (çevrimdışı analiz)")
    v = sub.add_parser("serve", help="GTFS-RT TripUpdates yayıncısı (canlı ya da kayıtlı günle deneme)")
    from .serve import add_args
    add_args(v)
    c = sub.add_parser("selfcheck", help="dünün canlı tahminlerini gerçek durak geçişleriyle ölç")
    c.add_argument("--date", required=True)
    c.add_argument("--log-dir", default="data/derived/live_log")
    c.add_argument("--passings", default=P)
    c.add_argument("--archive", nargs="+", default=["data/archive", "data/archive_tasks"])
    c.add_argument("--reports", default="data/derived/reports")
    h = sub.add_parser("hold-rates", help="hat başına geç biten seferden sonra aynı aracın sıradaki seferi yapma oranı")
    h.add_argument("--archive", nargs="+", default=["data/archive"])
    h.add_argument("--day", help="YYYY-MM-DD (varsayılan bugün, İstanbul); önceki günlerden hesaplanır")
    h.add_argument("--out", default="data/derived/hold_rates.json")
    for x in (r, v):
        x.add_argument("--train-passings", nargs="+", default=[f"{P}/2026-10-13.csv.gz", f"{P}/2026-10-14.csv.gz"])
        x.add_argument("--raw", default="data/vm/raw")
        x.add_argument("--archive", nargs="+", default=["data/archive", "data/archive_tasks"])
        x.add_argument("--line-positions", help="tekrar oynatmada hat çağrısı kaydı (yoksa <raw>/line_positions/<gün>)")
        x.add_argument("--no-evidence", action="store_true", help="hat çağrısı kanıtını kullanma (karşılaştırma)")
        x.add_argument("--routes", default="data/static/iett_hat_guzergahlari.geojson")
        x.add_argument("--gtfs", default="data/gtfs/iett.gtfs.zip", help="durak dizileri (İBB GTFS)")
        x.add_argument("--gtfs-trips", default="data/gtfs/iett_planned.gtfs.zip",
                       help="sefer eşleştirme ve GTFS-RT için seferler (gtfsprep.planned çıktısı)")
        x.add_argument("--cache", default="data/derived")
        x.add_argument("--model", default="matching/label_model.json")
        x.add_argument("--veto", type=float, default=0.4)
    a = p.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    if a.cmd == "selfcheck":
        from .selfcheck import evaluate
        evaluate(a.date, a.log_dir, a.passings, a.archive, a.reports)
        return
    if a.cmd == "hold-rates":
        from datetime import date, datetime, timedelta, timezone
        from collector.state import write_json_atomic
        from .departures import hold_rates
        day = date.fromisoformat(a.day) if a.day else datetime.now(timezone(timedelta(hours=3))).date()
        lines = hold_rates(a.archive, day)
        write_json_atomic(a.out, {"day": day.isoformat(), "lines": lines})
        n = sum(v[0] for v in lines.values())
        print(f"{day}: {len(lines)} hat, {n} geç çift, aynı araç %{100 * sum(v[1] for v in lines.values()) / max(n, 1):.0f}"
              f" → {a.out}")
        return
    if a.cmd == "serve":
        from .serve import serve
        serve(a)
        return
    a.truth = a.truth or f"{P}/{a.date}.csv.gz"
    from .replay import replay
    replay(a)


if __name__ == "__main__":
    main()
