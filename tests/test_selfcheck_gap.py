"""Öz-ölçüm: uzun konum boşluğu filtresine takılan geçiş payı, filtreli/filtresiz "doğrulandı", ayrı özet daily_gap.csv
(daily.csv biçimi değişmez: önceki sürüme geri dönüş bozulmasın)."""
import collections
import contextlib
import csv
import gzip
import io
import json
import os
import shutil
import tempfile
import unittest
from unittest import mock

from live import replay, selfcheck

DAY = "2026-11-12"
BASE = 1_794_474_000  # 2026-11-12 12:00 İstanbul
NEW_COLS = ["gap_share", "verified", "verified_nogap"]  # daily.csv'ye girmez, daily_gap.csv'de
PAS_FIELDS = ["task", "line", "route", "vehicle", "seq", "stop", "m", "t", "gap"]


def build(d, gapped_every):
    """400 tahmin, her biri kendi (araç, durak) çiftinde; gerçek geçiş 0–60 dk ileride. Her `gapped_every`. çiftin
    geçişi uzun boşluklu (gap 301). Ayrıca 10 tahminin yalnız pencere dışında (now + 7200 sn sonrası) uzun boşluklu
    geçişi, 10 tahminin hiç geçişi yok. → (beklenen doğrulandı, beklenen filtresiz, geçiş sayısı, boşluklu sayısı,
    tahmin sayısı)"""
    for sub in ("passings", "log", "archive"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    pas, preds = [], []
    ok = nogap = n_gap = 0
    for i in range(400):
        v, s, actual = f"V{i}", f"S{i}", BASE + 9 * i
        gap = 301 if i % gapped_every == 0 else 300  # 300 sınırda: filtreye takılmaz
        pas.append(["1", "L", "L_G_D0", v, "1", s, "0", actual, gap])
        preds.append([BASE, v, "L", "L_G_D0", s, actual + (i % 7 - 3) * 20, i % 2, actual])
        n_gap += gap > 300
        ok += gap <= 300
        nogap += 1
    for i in range(10):  # boşluklu geçiş var ama pencere dışında: filtresiz de doğrulanmaz
        pas.append(["1", "L", "L_G_D0", f"W{i}", "1", "S", "0", BASE + 7300, 400])
        preds.append([BASE, f"W{i}", "L", "L_G_D0", "S", BASE + 600, 1, BASE + 600])
        n_gap += 1
    for i in range(10):  # hiç geçiş yok
        preds.append([BASE, f"X{i}", "L", "L_G_D0", "S", BASE + 600, 1, BASE + 600])
    # Aynı çiftte biri iyi biri boşluklu iki geçiş: filtreli doğrulamada iyi geçiş kullanılır
    pas.append(["1", "L", "L_G_D0", "V1", "1", "S1", "0", BASE + 5, 900])
    n_gap += 1
    with gzip.open(os.path.join(d, "passings", f"{DAY}.csv.gz"), "wt", newline="") as f:
        w = csv.writer(f)
        w.writerow(PAS_FIELDS)
        w.writerows(pas)
    with gzip.open(os.path.join(d, "log", f"{DAY}_preds.csv.gz"), "wt", newline="") as f:
        w = csv.writer(f)
        w.writerow(selfcheck.PRED_FIELDS)
        w.writerows(preds)
    with gzip.open(os.path.join(d, "log", f"{DAY}_matches.csv.gz"), "wt") as f:
        f.write(",".join(selfcheck.MATCH_FIELDS) + "\n")
    with gzip.open(os.path.join(d, "archive", "20261112.json.gz"), "wt") as f:
        json.dump([], f)
    return ok, nogap, len(pas), n_gap, len(preds)


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def p(self, *parts):
        return os.path.join(self.dir, *parts)

    def run_eval(self, rep="rep", truth=None):
        """→ (rapor metni, daily.csv satırları, daily_gap.csv satırları ya da None)"""
        with contextlib.ExitStack() as st:
            st.enter_context(mock.patch("builtins.print"))
            if truth:
                st.enter_context(mock.patch.object(selfcheck, "truth", truth))
            selfcheck.evaluate(DAY, self.p("log"), self.p("passings"), [self.p("archive")], self.p(rep))
        with open(self.p(rep, f"{DAY}.txt")) as f:
            text = f.read()
        with open(self.p(rep, "daily.csv"), newline="") as f:
            rows = list(csv.DictReader(f))
        gap = None
        if os.path.exists(self.p(rep, "daily_gap.csv")):
            with open(self.p(rep, "daily_gap.csv"), newline="") as f:
                gap = list(csv.DictReader(f))
        return text, rows, gap


class TruthGapped(Base):
    def test_same_filtered_result_and_gapped_times(self):
        build(self.dir, 5)
        path = self.p("passings", f"{DAY}.csv.gz")
        plain = replay.truth(path)
        gapped = collections.defaultdict(list)
        self.assertEqual(replay.truth(path, gapped), plain)
        self.assertEqual(gapped[("V1", "S1")], [BASE + 5])
        self.assertEqual(plain[("V1", "S1")], [(BASE + 9, "L", "L_G_D0")])
        self.assertEqual(gapped[("V0", "S0")], [BASE])
        self.assertNotIn(("V0", "S0"), plain)
        self.assertNotIn(("V2", "S2"), gapped)  # gap == 300 filtreye takılmaz
        with gzip.open(path, "rt") as f:
            total = sum(1 for _ in f) - 1
        self.assertEqual(sum(map(len, gapped.values())) + sum(map(len, plain.values())), total)


class Report(Base):
    def test_shares_and_warning(self):
        ok, nogap, n_pas, n_gap, n_pred = build(self.dir, 5)  # %20'den fazlası boşluklu
        text, rows, gap = self.run_eval()
        lines = text.splitlines()
        self.assertTrue(lines[1].startswith("UYARI: uzun konum boşluğu (> 300 sn"), lines[1])
        self.assertIn(f"%{100 * n_gap / n_pas:.1f}", lines[1])
        self.assertIn(f"({n_gap}/{n_pas}); doğrulandı %{100 * ok / n_pred:.1f}, bu filtre olmasaydı "
                      f"%{100 * nogap / n_pred:.1f}", text)
        self.assertIn(f"{n_pred} tahmin, %{100 * ok / n_pred:.0f} doğrulandı", text)  # eski satır aynı
        self.assertEqual(gap, [{"date": DAY, "gap_share": str(round(n_gap / n_pas, 3)),
                                "verified": str(round(ok / n_pred, 3)), "verified_nogap": str(round(nogap / n_pred, 3)),
                                "passings": str(n_pas), "passings_gap": str(n_gap), "preds": str(n_pred),
                                "preds_verified": str(ok), "preds_verified_nogap": str(nogap)}])
        self.assertLess(ok, nogap)
        self.assertFalse(set(rows[0]) & set(NEW_COLS))  # daily.csv'ye sütun eklenmedi

    def test_no_warning_below_threshold(self):
        _, _, n_pas, n_gap, _ = build(self.dir, 50)
        self.assertLess(n_gap / n_pas, selfcheck.GAP_WARN)
        text, _, gap = self.run_eval()
        self.assertNotIn("UYARI", text)
        self.assertIn("konum boşluğu > 300 sn olan geçişler", text)
        self.assertEqual(gap[0]["gap_share"], str(round(n_gap / n_pas, 3)))

    def test_threshold(self):
        _, _, n_pas, n_gap, _ = build(self.dir, 5)
        for warn, expect in ((n_gap / n_pas, True), (n_gap / n_pas + 1e-9, False)):
            with mock.patch.object(selfcheck, "GAP_WARN", warn):
                text, _, _ = self.run_eval()
            self.assertEqual("UYARI" in text, expect, warn)

    def test_rerun_with_empty_passings_replaces_row(self):
        """Dolu ölçümden sonra boş geçiş dosyasıyla yeniden ölçüm: o günün satırı tek kalır ve güncellenir (sayaçlar
        sıfır, tanımsız oran boş, tanımlı oran 0); rapor metninde yeni satır yok."""
        _, _, _, _, n_pred = build(self.dir, 5)
        _, _, gap = self.run_eval()
        self.assertNotEqual(gap[0]["gap_share"], "")
        with gzip.open(self.p("passings", f"{DAY}.csv.gz"), "wt") as f:
            f.write(",".join(PAS_FIELDS) + "\n")
        text, _, gap = self.run_eval()
        self.assertNotIn("UYARI", text)
        self.assertNotIn("konum boşluğu", text)
        self.assertEqual(gap, [{"date": DAY, "gap_share": "", "verified": "0.0", "verified_nogap": "0.0",
                                "passings": "0", "passings_gap": "0", "preds": str(n_pred), "preds_verified": "0",
                                "preds_verified_nogap": "0"}])
        with gzip.open(self.p("log", f"{DAY}_preds.csv.gz"), "wt") as f:  # tahmin de yok: oranlar boş
            f.write(",".join(selfcheck.PRED_FIELDS) + "\n")
        _, _, gap = self.run_eval()
        self.assertEqual(len(gap), 1)
        self.assertEqual([gap[0][k] for k in ("gap_share", "verified", "verified_nogap", "passings", "preds")],
                         ["", "", "", "0", "0"])

    def test_existing_metrics_unchanged(self):
        """Yeni sayım kapatılınca (truth boşluklu geçişleri bildirmez) rapor, yeni iki satır dışında, aynı; daily.csv
        bayt bayt aynı: mevcut ölçüler yeni koddan etkilenmiyor."""
        build(self.dir, 5)
        text, _, _ = self.run_eval("a")
        text0, _, _ = self.run_eval("b", truth=lambda path, gapped=None: replay.truth(path))
        strip = [x for x in text.splitlines() if not x.startswith(("UYARI:", "  konum boşluğu"))]
        self.assertEqual(strip, [x for x in text0.splitlines() if not x.startswith("  konum boşluğu")])
        self.assertGreater(len(strip), 10)  # ufuk satırları üretildi
        with open(self.p("a", "daily.csv"), "rb") as f, open(self.p("b", "daily.csv"), "rb") as g:
            self.assertEqual(f.read(), g.read())


class GapSummary(Base):
    def test_one_row_per_day_and_other_days_kept(self):
        build(self.dir, 5)
        os.makedirs(self.p("rep"))
        with open(self.p("rep", "daily_gap.csv"), "w", newline="") as f:  # sonraki sürümden bilinmeyen sütun
            f.write("date,gap_share,future\r\n2026-11-10,0.5,x\r\n2026-11-12,0.9,y\r\n")
        for _ in range(2):
            _, _, gap = self.run_eval()
            self.assertEqual([r["date"] for r in gap], ["2026-11-10", DAY])
            self.assertEqual((gap[0]["gap_share"], gap[0]["future"], gap[0]["verified"]), ("0.5", "x", ""))
            self.assertNotEqual(gap[1]["gap_share"], "0.9")
            self.assertEqual(gap[1]["future"], "")
        self.assertEqual(sorted(os.listdir(self.p("rep"))), [f"{DAY}.txt", "daily.csv", "daily_early.csv",
                                                             "daily_gap.csv"])  # daily_early.csv: E1

    def test_failure_keeps_report_and_daily(self):
        build(self.dir, 5)
        os.makedirs(self.p("rep"))
        with open(self.p("rep", "daily_gap.csv"), "w") as f:
            f.write("date,gap_share\n2026-11-10,0.5\n")
        real = selfcheck._write_atomic

        def write(path, fn):
            if path.endswith("daily_gap.csv"):
                fn(io.StringIO())  # içerik kurulur, yazım düşer
                raise OSError("disk dolu")
            real(path, fn)
        with mock.patch.object(selfcheck, "_write_atomic", write), self.assertLogs("live", "ERROR") as cm:
            text, rows, gap = self.run_eval()
        self.assertIn("daily_gap.csv yazılamadı", cm.output[0])
        self.assertIn("UYARI", text)
        self.assertEqual(rows[0]["date"], DAY)
        self.assertEqual(gap, [{"date": "2026-11-10", "gap_share": "0.5"}])  # eski dosya yerinde


if __name__ == "__main__":
    unittest.main()
