"""Öz-ölçüm kaçırtma uyarıları (E1): günlük kaçırtma ≥ EARLY_WARN ve saatlik (n ≥ EARLY_HOUR_MIN_N) kaçırtma
≥ EARLY_HOUR_WARN ise rapor başlığının altında UYARI; saatlik kırılım satırı; ayrı özet daily_early.csv. daily.csv
biçimi ve içeriği değişmez (önceki sürüme geri dönüş bozulmasın)."""
import contextlib
import csv
import gzip
import io
import json
import os
import shutil
import tempfile
import unittest
from datetime import timedelta
from unittest import mock

from live import selfcheck
from tests.test_nightly import Base as NightBase, FakeRun, TODAY, YDAY, make_data, nightly

DAY = "2026-11-12"
BASE = 1_794_474_000  # 2026-11-12 12:00 İstanbul
PAS_FIELDS = ["task", "line", "route", "vehicle", "seq", "stop", "m", "t", "gap"]
# f7d526b'deki daily.csv sütunları (E1 öncesi): değişmemeli
DAILY_COLS = ("date,mae_0_5,p90_0_5,mae_5_10,p90_5_10,mae_10_20,p90_10_20,mae_20_40,p90_20_40,mae_40_60,p90_40_60,"
              "match_rate,publish_rate,trip_ok,trip_ok_published,published_ghost,dep_n,dep_mae,dep_mae_planned,dep_miss,"
              "depm_n,depm_mae_planned,depm_mae_block,depm_mae,depm_pub_n,depm_pub_miss,dep_ok_published,bench_score,"
              "bench_all_score,win_ok,win_early,cov_board,cov_route,cov_hours,dep_ontime_n,dep_ontime_miss,jit_late,"
              "jit_early,block_agree_ok,bench_0_3,bench_3_6,bench_6_10,bench_10_15,bench_15_30,gbm_bench_pub,"
              "gbm_bench_gbm,gbm_pub_0_5,gbm_mae_0_5,gbm_pub_5_10,gbm_mae_5_10,gbm_pub_10_20,gbm_mae_10_20,gbm_pub_20_40,"
              "gbm_mae_20_40,gbm_pub_40_60,gbm_mae_40_60")


def build(d, spec, gap_every=0):
    """spec: [(saat farkı (12:00'ye göre), yayınlanan tahmin sayısı, kaçırtan sayısı)]. Her tahmin kendi (araç, durak)
    çiftinde, gerçek kalan 10 dk; kaçırtan tahminde otobüs 2 dk erken (erken tolerans 60 sn), diğerlerinde zamanında.
    Ayrıca her saat için 50 yayınlanmayan tahmin (hepsi kaçırtır: yayınlanan ölçütüne girmemeli)."""
    for sub in ("passings", "log", "archive"):
        os.makedirs(os.path.join(d, sub), exist_ok=True)
    pas, preds, k = [], [], 0
    for dh, n, early in spec:
        now = BASE + dh * 3600
        for i in range(n + 50):
            k += 1
            v, s, actual = f"V{k}", f"S{k}", now + 600
            pub = i < n
            t = actual + (120 if (i < early or not pub) else 0)
            gap = 301 if gap_every and k % gap_every == 0 else 0
            pas.append(["1", "L", "L_G_D0", v, "1", s, "0", actual, gap])
            preds.append([now, v, "L", "L_G_D0", s, t, int(pub), t])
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


class Base(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)

    def p(self, *parts):
        return os.path.join(self.dir, *parts)

    def run_eval(self, rep="rep"):
        with mock.patch("builtins.print"):
            selfcheck.evaluate(DAY, self.p("log"), self.p("passings"), [self.p("archive")], self.p(rep))
        with open(self.p(rep, f"{DAY}.txt")) as f:
            text = f.read()
        early = None
        if os.path.exists(self.p(rep, "daily_early.csv")):
            with open(self.p(rep, "daily_early.csv"), newline="") as f:
                early = list(csv.DictReader(f))
        return text, early


class Warnings(Base):
    def test_daily_and_hourly(self):
        # 12:00 5000 tahmin %20 kaçırtma (saatlik uyarı); 13:00 1000 tahmin %100 (az örnek: saatlik uyarı yok)
        build(self.dir, [(0, 5000, 1000), (1, 1000, 1000)])
        text, early = self.run_eval()
        lines = text.splitlines()
        self.assertTrue(lines[1].startswith("UYARI: yayınlanan tahminlerde kaçırtma %33.3 (eşik %8)"), lines[1])
        self.assertEqual(lines[2], "UYARI: saatlik kaçırtma %15 ve üstü (n ≥ 5000): 12 %20.0 (n 5000).")
        self.assertIn("  saat başına (yayınlanan, tahmin anı; kaçırttı %, n): 12 %20.0 (5000)  13 %100.0 (1000)", text)
        self.assertEqual(early, [{"date": DAY, "win_early": "0.333", "early_warn": "1", "hour_max": "12",
                                  "hour_max_early": "0.2", "hour_max_n": "5000", "hours_warn": "12",
                                  "hourly": "12:5000:1000 13:1000:1000"}])

    def test_thresholds(self):
        build(self.dir, [(0, 5000, 750)])  # günlük ve saatlik %15
        for patch, n_warn in (({}, 2), ({"EARLY_HOUR_WARN": 0.1501}, 1), ({"EARLY_WARN": 0.1501}, 1),
                              ({"EARLY_HOUR_MIN_N": 5001}, 1), ({"EARLY_WARN": 0.16, "EARLY_HOUR_WARN": 0.16}, 0)):
            with contextlib.ExitStack() as st:
                for k, v in patch.items():
                    st.enter_context(mock.patch.object(selfcheck, k, v))
                text, early = self.run_eval()
            self.assertEqual(text.count("UYARI"), n_warn, patch)
            self.assertEqual(early[0]["early_warn"], str(int(n_warn > 0)), patch)

    def test_below_thresholds_no_warning(self):
        build(self.dir, [(0, 5000, 300), (3, 5000, 350)])  # %6 / %7
        text, early = self.run_eval()
        self.assertNotIn("UYARI", text)
        self.assertEqual((early[0]["early_warn"], early[0]["hour_max"], early[0]["hours_warn"]), ("0", "15", ""))

    def test_gap_warning_stays_first(self):
        build(self.dir, [(0, 7000, 1400)], gap_every=5)  # 1/5'i boşluklu: ~5600 doğrulanan
        lines = self.run_eval()[0].splitlines()
        self.assertTrue(lines[1].startswith("UYARI: uzun konum boşluğu"), lines[1])
        self.assertTrue(lines[2].startswith("UYARI: yayınlanan tahminlerde kaçırtma"), lines[2])
        self.assertTrue(lines[3].startswith("UYARI: saatlik kaçırtma"), lines[3])

    def test_empty_day(self):
        build(self.dir, [])
        text, early = self.run_eval()
        self.assertNotIn("UYARI", text)
        self.assertNotIn("saat başına", text)
        self.assertEqual(early, [{"date": DAY, "win_early": "", "early_warn": "0", "hour_max": "", "hour_max_early": "",
                                  "hour_max_n": "", "hours_warn": "", "hourly": ""}])


class Compat(Base):
    def test_daily_csv_unchanged(self):
        """daily.csv başlığı E1 öncesiyle aynı; uyarı olsa da olmasa da bayt bayt aynı."""
        build(self.dir, [(0, 5000, 1000)])
        self.run_eval("a")
        with mock.patch.object(selfcheck, "EARLY_WARN", 2), mock.patch.object(selfcheck, "EARLY_HOUR_WARN", 2):
            text, _ = self.run_eval("b")
        self.assertNotIn("UYARI", text)
        with open(self.p("a", "daily.csv"), "rb") as f, open(self.p("b", "daily.csv"), "rb") as g:
            a = f.read()
            self.assertEqual(a, g.read())
        self.assertEqual(a.decode().split("\r\n")[0], DAILY_COLS)

    def test_report_only_adds_lines(self):
        """Uyarı ve saatlik satır çıkarılınca rapor, yeni satırlar dışında aynı: mevcut satırlar değişmedi."""
        build(self.dir, [(0, 5000, 1000)])
        text, _ = self.run_eval("a")
        with mock.patch.object(selfcheck, "early_lines", lambda day, w, h: ([], [], {"date": day})):
            text0, _ = self.run_eval("b")
        new = [x for x in text.splitlines() if not x.startswith(("UYARI: yayınlanan", "UYARI: saatlik",
                                                                   "  saat başına"))]
        self.assertEqual(new, text0.splitlines())
        self.assertEqual(len(text.splitlines()) - len(new), 3)

    def test_one_row_per_day_unknown_columns_kept(self):
        build(self.dir, [(0, 5000, 1000)])
        os.makedirs(self.p("rep"))
        with open(self.p("rep", "daily_early.csv"), "w", newline="") as f:
            f.write("date,win_early,future\r\n2026-11-10,0.05,x\r\n2026-11-12,0.9,y\r\n")
        for _ in range(2):
            _, early = self.run_eval()
            self.assertEqual([r["date"] for r in early], ["2026-11-10", DAY])
            self.assertEqual((early[0]["win_early"], early[0]["future"]), ("0.05", "x"))
            self.assertEqual(early[1]["win_early"], "0.2")

    def test_write_failure_keeps_report_and_daily(self):
        build(self.dir, [(0, 5000, 1000)])
        real = selfcheck._write_atomic

        def write(path, fn):
            if path.endswith("daily_early.csv"):
                fn(io.StringIO())
                raise OSError("disk dolu")
            real(path, fn)
        with mock.patch.object(selfcheck, "_write_atomic", write), self.assertLogs("live", "ERROR") as cm:
            text, early = self.run_eval()
        self.assertIn("daily_early.csv yazılamadı", cm.output[0])
        self.assertIn("UYARI: yayınlanan", text)
        self.assertIsNone(early)
        self.assertTrue(os.path.exists(self.p("rep", "daily.csv")))
        self.assertTrue(os.path.exists(self.p("rep", "daily_gap.csv")))


def add_pred(d, now, actual, t):
    """Gün dosyalarına tek bir yayınlanan, doğrulanan tahmin ekler (yeni gzip üyesi)."""
    with gzip.open(os.path.join(d, "passings", f"{DAY}.csv.gz"), "at", newline="") as f:
        csv.writer(f).writerow(["1", "L", "L_G_D0", "VX", "1", "SX", "0", actual, 0])
    with gzip.open(os.path.join(d, "log", f"{DAY}_preds.csv.gz"), "at", newline="") as f:
        csv.writer(f).writerow([now, "VX", "L", "L_G_D0", "SX", t, 1, t])


class BadTimestamp(Base):
    def test_out_of_range_now_skips_hour_only(self):
        """İnceleme bulgusu: geçişle eşleşen ama datetime aralığı dışındaki `now` saatlik sayımdan düşer; önceki sürümün ürettiği
        rapor, daily.csv ve daily_gap.csv yine yazılır, daily_early.csv de (o örnek saatlik kırılımda yok)."""
        build(self.dir, [(0, 100, 10)])
        _, ref = self.run_eval("ref")
        for now in (10 ** 13, -(10 ** 13)):
            with self.subTest(now=now):
                shutil.rmtree(self.dir)
                build(self.dir, [(0, 100, 10)])
                add_pred(self.dir, now, now + 600, now + 600)
                text, early = self.run_eval()
                for name in ("daily.csv", "daily_gap.csv", f"{DAY}.txt"):
                    self.assertTrue(os.path.exists(self.p("rep", name)), name)
                self.assertEqual(early[0]["hourly"], ref[0]["hourly"])  # aynı saatlik sayım: örnek atlandı
                self.assertIn("saat başına", text)


class EarlyOnly(Base):
    """İnceleme bulgusu: daily_early.csv satırı eksik kalırsa yalnız o satır yeniden hesaplanır (live.selfcheck --early-only)."""

    def test_same_row_as_full_run(self):
        build(self.dir, [(0, 5000, 1000), (1, 1000, 1000), (3, 30, 0)], gap_every=7)
        _, full = self.run_eval("full")
        os.makedirs(self.p("only"))
        with open(self.p("only", "daily_early.csv"), "w", newline="") as f:
            f.write("date,win_early,future\r\n2026-11-10,0.05,x\r\n")
        with mock.patch("builtins.print"):
            selfcheck.main(["--early-only", "--date", DAY, "--log-dir", self.p("log"), "--passings", self.p("passings"),
                            "--reports", self.p("only")])
        self.assertEqual(sorted(os.listdir(self.p("only"))), ["daily_early.csv"])  # rapor ve daily.csv'ye dokunmaz
        with open(self.p("only", "daily_early.csv"), newline="") as f:
            rows = list(csv.DictReader(f))
        self.assertEqual(rows[0], {"date": "2026-11-10", "win_early": "0.05", "future": "x", "early_warn": "",
                                   "hour_max": "", "hour_max_early": "", "hour_max_n": "", "hours_warn": "",
                                   "hourly": ""})
        self.assertEqual({k: v for k, v in rows[1].items() if k != "future"}, full[0])

    def test_cli_requires_flag(self):
        with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
            selfcheck.main(["--date", DAY])


class BrokenSummary(Base):
    """İnceleme bulgusu (E1d inceleme): okunamayan daily_early.csv (geçersiz UTF-8, bozuk CSV, başlıkta date yok) yazıcıyı
    düşürüyordu. Bozuk dosya daily_early.csv.bozuk-<zaman> adıyla kenara alınır (içeriği aynen), yeni dosya bu günün
    satırıyla kurulur; öz-ölçümün geri kalanı etkilenmez."""
    BAD = (b"date,win_early\r\n2026-11-10,0.05\r\n\xff\xfe bozuk\r\n",          # geçersiz UTF-8
           b'date,win_early\r\n2026-11-10,"0.05\r\n2026-11-11,0.06\r\n',      # kapanmamış tırnak
           b'date,win_early\r\n2026-11-10,"0.05"x\r\n',                       # tırnaktan sonra ayraç yok
           b"tarih,kacirtma\r\n2026-11-10,0.05\r\n")                          # başlıkta date yok

    def bozuk(self, rep):
        return sorted(n for n in os.listdir(self.p(rep)) if n.startswith("daily_early.csv.bozuk-"))

    def test_early_only(self):
        build(self.dir, [(0, 5000, 1000)])
        _, full = self.run_eval("full")
        for k, bad in enumerate(self.BAD):
            with self.subTest(bad=bad):
                rep = f"only{k}"
                os.makedirs(self.p(rep))
                with open(self.p(rep, "daily_early.csv"), "wb") as f:
                    f.write(bad)
                with mock.patch("builtins.print"), self.assertLogs("live", "WARNING") as cm:
                    selfcheck.main(["--early-only", "--date", DAY, "--log-dir", self.p("log"),
                                    "--passings", self.p("passings"), "--reports", self.p(rep)])
                self.assertIn("kenara alındı", cm.output[0])
                names = self.bozuk(rep)
                self.assertEqual(len(names), 1)
                with open(self.p(rep, names[0]), "rb") as f:
                    self.assertEqual(f.read(), bad)  # kanıt aynen kalır
                with open(self.p(rep, "daily_early.csv"), newline="", encoding="utf-8") as f:
                    self.assertEqual(list(csv.DictReader(f)), full)

    def test_full_run(self):
        build(self.dir, [(0, 5000, 1000)])
        _, ref = self.run_eval("ref")
        os.makedirs(self.p("rep"))
        with open(self.p("rep", "daily_early.csv"), "wb") as f:
            f.write(self.BAD[0])
        with self.assertLogs("live", "WARNING"):
            text, early = self.run_eval()
        self.assertIn("UYARI: yayınlanan", text)
        self.assertEqual(early, ref)
        self.assertEqual(len(self.bozuk("rep")), 1)
        for name in ("daily.csv", "daily_gap.csv"):
            with open(self.p("rep", name), "rb") as f, open(self.p("ref", name), "rb") as g:
                self.assertEqual(f.read(), g.read(), name)

    def test_quarantine_name_unique(self):
        os.makedirs(self.p("rep"))
        row = {"date": DAY, "win_early": 0.1, "early_warn": 0}
        for k in range(3):
            with open(self.p("rep", "daily_early.csv"), "wb") as f:
                f.write(self.BAD[0] + str(k).encode())
            with mock.patch.object(selfcheck, "datetime") as m, self.assertLogs("live", "WARNING"):
                m.now.return_value.strftime.return_value = "20261118103000"
                selfcheck.write_day_row(self.p("rep"), selfcheck.EARLY_SUMMARY, selfcheck.EARLY_FIELDS, row)
        names = self.bozuk("rep")
        self.assertEqual(len(names), 3)
        contents = set()
        for n in names:
            with open(self.p("rep", n), "rb") as f:
                contents.add(f.read()[-1:])
        self.assertEqual(contents, {b"0", b"1", b"2"})


class NightlyCatchup(NightBase):
    """Gece işi: o günün raporu var ama daily_early.csv'de satırı yoksa sonraki koşu yalnız bu satırı tamamlar."""

    def early_calls(self, f):
        return f.called("live.selfcheck")

    def test_missing_row_is_completed_next_run(self):
        make_data(self.root, TODAY, [YDAY])
        code, f = self.run_night(FakeRun(early_row=False))  # 09:40: rapor yazıldı, ek özet yazılamadı
        self.assertEqual((code, len(f.called("live", "selfcheck")), self.early_calls(f)), (0, 1, []))
        code, f = self.run_night()  # 11:15
        self.assertEqual(f.called("live", "selfcheck"), [])  # öz-ölçümün tamamı yeniden koşmaz
        self.assertEqual(self.early_calls(f), [("live.selfcheck", None, YDAY.isoformat())])
        argv = [a for a in f.argvs if "live.selfcheck" in a][0]
        self.assertIn("--early-only", argv)
        self.assertEqual(argv[:3], ["nice", "-n", "19"])
        code, f = self.run_night()  # satır var: bir şey yapılmaz
        self.assertEqual(self.early_calls(f), [])

    def test_row_present_or_no_report(self):
        make_data(self.root, TODAY, [YDAY])
        code, f = self.run_night()  # selfcheck satırı da yazdı
        code, f = self.run_night()
        self.assertEqual(self.early_calls(f), [])
        rep = self.path("derived", "reports", f"{YDAY.isoformat()}.txt")
        os.remove(rep)
        os.remove(self.path("derived", "reports", "daily_early.csv"))
        code, f = self.run_night()  # rapor yok: tam öz-ölçüm (ek satır onunla gelir), ayrı telafi yok
        self.assertEqual((len(f.called("live", "selfcheck")), self.early_calls(f)), (1, []))

    def test_unreadable_file_counts_as_missing_and_failures_capped(self):
        make_data(self.root, TODAY, [YDAY])
        self.run_night(FakeRun(early_row=False))
        os.makedirs(self.path("derived", "reports", "daily_early.csv"))  # dosya yerine klasör: okunamaz
        for k in range(3):
            code, f = self.run_night(FakeRun(fail={("live.selfcheck", None): 1}))
            self.assertEqual(code, 0)
            self.assertEqual(len(self.early_calls(f)), 1 if k < 2 else 0)  # MAX_FAILURES sonra atlanır

    def early_rows(self):
        with open(self.path("derived", "reports", "daily_early.csv"), newline="", encoding="utf-8") as f:
            return list(csv.DictReader(f))

    def test_row_needs_all_fields(self):
        """İnceleme bulgusu (E1d inceleme): yalnız tarihi kalan kırpık satır önceki kodda 'tamam' sayılıyordu."""
        rep = self.path("derived", "reports")
        os.makedirs(rep)
        head = ",".join(selfcheck.EARLY_FIELDS) + "\r\n"
        p = os.path.join(rep, "daily_early.csv")
        self.assertEqual(nightly.EARLY_FIELDS, tuple(selfcheck.EARLY_FIELDS))
        for text, want in ((head + "2026-11-12,0.098,1,16,0.255,45232,15 16,1:2:3\r\n", True),
                           (head + "2026-11-12,,0,,,,,\r\n", True),               # örneksiz gün: boş alanlar geçerli
                           (head + "2026-11-12\r\n", False),                      # kırpık: yalnız tarih
                           (head + "2026-11-12,0.098,1\r\n", False),              # kırpık: ortadan
                           (head + "2026-11-12,0.098,,16,0.255,45232,15 16,\r\n", False),  # early_warn boş
                           ("date,win_early\r\n2026-11-12,0.05\r\n", False),       # başlıkta alan eksik
                           (head + '2026-11-12,"0.098,1,16,0.255,45232,15 16,\r\n', False)):  # kapanmamış tırnak
            with self.subTest(text=text):
                with open(p, "w", newline="", encoding="utf-8") as f:
                    f.write(text)
                self.assertIs(nightly.early_row_present(rep, "2026-11-12"), want)

    def test_truncated_row_is_rewritten(self):
        make_data(self.root, TODAY, [YDAY])
        self.run_night(FakeRun(early_row=False))
        with open(self.path("derived", "reports", "daily_early.csv"), "w", newline="", encoding="utf-8") as f:
            f.write(",".join(selfcheck.EARLY_FIELDS) + "\r\n" + YDAY.isoformat() + "\r\n")
        code, f = self.run_night()
        self.assertEqual((code, self.early_calls(f)), (0, [("live.selfcheck", None, YDAY.isoformat())]))
        rows = self.early_rows()
        self.assertEqual([(r["date"], r["early_warn"]) for r in rows], [(YDAY.isoformat(), "0")])
        code, f = self.run_night()
        self.assertEqual(self.early_calls(f), [])

    def test_unreadable_file_rebuilt_for_window(self):
        """Geçersiz UTF-8: telafi yazıcısı düşmez; bozuk dosya kenara alınır, aynı koşuda penceredeki günlerin
        satırları yeniden kurulur; gece işinin çıkış kodu 0."""
        days = [YDAY - timedelta(days=1), YDAY]
        make_data(self.root, TODAY, days)
        self.run_night(FakeRun(early_row=False))
        for d in days:
            self.assertTrue(os.path.exists(self.path("derived", "reports", f"{d.isoformat()}.txt")))
        bad = b"date,win_early\r\n2026-11-01,0.05\r\n\xff\xfe\r\n"
        with open(self.path("derived", "reports", "daily_early.csv"), "wb") as f:
            f.write(bad)
        code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.early_calls(f)), 2)
        self.assertEqual([r["date"] for r in self.early_rows()], [d.isoformat() for d in days])
        names = [n for n in os.listdir(self.path("derived", "reports")) if n.startswith("daily_early.csv.bozuk-")]
        self.assertEqual(len(names), 1)
        with open(self.path("derived", "reports", names[0]), "rb") as fh:
            self.assertEqual(fh.read(), bad)
        self.assertEqual(self.state()["last_run"]["exit"], 0)
        self.assertNotIn("selfcheck-early", json.dumps(self.state().get("failures")))

    def test_exit_zero_without_row_is_failure(self):
        """Kod karışırsa (eski live/selfcheck.py'nin komut satırı girişi yok: modül hiçbir şey yapmadan 0 ile çıkar)
        satır yazılmaz: adım başarısız sayılır, MAX_FAILURES sonra denenmez."""
        make_data(self.root, TODAY, [YDAY])
        self.run_night(FakeRun(early_row=False))
        real = FakeRun.write_early
        with mock.patch.object(FakeRun, "write_early", staticmethod(lambda reports, day: os.makedirs(reports,
                                                                                                    exist_ok=True))):
            for k in range(3):
                code, f = self.run_night()
                self.assertEqual((code, len(self.early_calls(f))), (0, 1 if k < 2 else 0))
        self.assertEqual(self.state()["failures"][YDAY.isoformat()]["selfcheck-early"], 2)
        self.assertIs(FakeRun.write_early, real)


if __name__ == "__main__":
    unittest.main()
