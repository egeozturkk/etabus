"""Gece işi (scripts/vm/nightly.py): sahte alt süreç (subprocess.run yerine), tmp veri dizini; ağ, VM, gerçek API yok."""
import fcntl
import gzip
import importlib.util
import json
import logging
import os
import pickle
import shutil
import subprocess
import sys
import tempfile
import time
import unittest
import zipfile
from datetime import date, timedelta
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
TODAY = date(2026, 11, 13)
YDAY = TODAY - timedelta(days=1)
FAKE_ML = "/fake/ml-venv/bin/python"


def load_nightly():
    spec = importlib.util.spec_from_file_location("nightly", os.path.join(ROOT, "scripts", "vm", "nightly.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


nightly = load_nightly()


def gz_write(path, text, mode="wt"):
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with gzip.open(path, mode, encoding="utf-8") as f:
        f.write(text)


def truncated_gz(path, text="task,line\n" + "1,2\n" * 2000):
    """Sonlandırıcısı (CRC + boy) yazılmamış tek üyeli gzip: yarıda ölen yazıcının bıraktığı dosya."""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    blob = gzip.compress(text.encode())
    with open(path, "wb") as f:
        f.write(blob[:len(blob) // 2])


def archive_rec(day):
    return json.dumps({"ok": True, "params": {"Tarih": day.strftime("%Y%m%d")}, "payload": [{"x": 1}]}) + "\n"


def add_archive(root, day, delay=1):
    """Toplayıcının yaptığı gibi: D'nin arşivi çekim gününün (D+delay) dosyasına eklenir."""
    gz_write(os.path.join(root, "raw", "archive_tasks", f"{(day + timedelta(days=delay)).isoformat()}.jsonl.gz"),
             archive_rec(day), "at")


def planned_rec(line, dt="06:00"):
    return json.dumps({"ok": True, "params": {"HatKodu": line},
                       "payload": [{"SGUZERAH": f"{line}_G_D0", "SGUNTIPI": "I", "DT": dt}]}) + "\n"


def make_data(root, today, days, *, archive_delay=1, preds=True, planned=True):
    for d in days:
        gz_write(os.path.join(root, "raw", "fleet", f"{d.isoformat()}.jsonl.gz"), "{}\n")
        if archive_delay is not None:
            add_archive(root, d, archive_delay)
        if preds:
            gz_write(os.path.join(root, "derived", "live_log", f"{d.isoformat()}_preds.csv.gz"), "now,t\n1,2\n")
    if planned:
        gz_write(os.path.join(root, "raw", "planned_departures", f"{(today - timedelta(days=1)).isoformat()}.jsonl.gz"),
                 "".join(planned_rec(h) for h in ("500T", "15F")))
    os.makedirs(os.path.join(root, "gtfs"), exist_ok=True)
    with zipfile.ZipFile(os.path.join(root, "gtfs", "iett.gtfs.zip"), "w") as z:
        z.writestr("agency.txt", "agency_id\n1\n")
    os.makedirs(os.path.join(root, "static"), exist_ok=True)
    with open(os.path.join(root, "static", "iett_hat_guzergahlari.geojson"), "w") as f:
        f.write("{}")


def opt(argv, name):
    return argv[argv.index(name) + 1] if name in argv else None


class FakeRun:
    """subprocess.run yerine: argv'den modül/alt komutu çıkarır, çağrıyı kaydeder, beklenen çıktıyı yazar."""

    def __init__(self, fail=None, raise_=None, partial=(), crash_after=None, on_call=None, early_row=True):
        self.early_row = early_row  # selfcheck reports/daily_early.csv satırını da yazar (False: ek özet yazılamadı)
        self.calls = []        # (modül, alt komut, gün)
        self.argvs = []
        self.timeouts = {}     # (modül, alt) → son çağrının zaman aşımı
        self.fail = fail or {}             # (modül, alt) → çıkış kodu (çıktı yazılmaz)
        self.raise_ = raise_ or {}         # (modül, alt) → istisna
        self.partial = set(partial)        # (modül, alt): yalnız <out>.tmp'ye yarım yazıp -9 döner
        self.crash_after = crash_after     # (modül, alt): çıktıyı yazıp KeyboardInterrupt (sürecin ölmesi)
        self.on_call = on_call

    @staticmethod
    def parse(argv):
        a = list(argv)
        if a[:3] == ["nice", "-n", "19"]:
            a = a[3:]
        if a[0] == "sudo":
            return "systemctl", "restart", None, a
        assert a[1] == "-m", a
        mod = a[2]
        sub = a[3] if mod in ("passing", "eta", "live") else None
        day = opt(a, "--date") or opt(a, "--day") or opt(a, "--start")
        return mod, sub, day, a

    def __call__(self, argv, timeout=None, **kw):
        mod, sub, day, a = self.parse(argv)
        key = (mod, sub)
        self.calls.append((mod, sub, day))
        self.argvs.append(list(argv))
        self.timeouts[key] = timeout
        if self.on_call:
            self.on_call(key, day)
        if key in self.raise_:
            exc = self.raise_[key]
            raise exc(argv, timeout) if exc is subprocess.TimeoutExpired else exc()
        if key in self.fail:
            return subprocess.CompletedProcess(argv, self.fail[key])
        time.sleep(0.005)  # kaba saatli dosya sistemlerinde (ext4) ardışık yazımların zamanı ayrışsın
        if key in self.partial:
            truncated_gz(self.output(mod, sub, day, a) + ".tmp")
            return subprocess.CompletedProcess(argv, -9)
        if key == ("live.selfcheck", None):
            self.write_early(opt(a, "--reports"), day)
        elif mod != "systemctl":
            self.write(self.output(mod, sub, day, a))
        if key == ("live", "selfcheck") and self.early_row:
            self.write_early(opt(a, "--reports"), day)
        if key == self.crash_after:
            raise KeyboardInterrupt
        return subprocess.CompletedProcess(argv, 0)

    @staticmethod
    def output(mod, sub, day, a):
        if (mod, sub) == ("passing", "run"):
            return os.path.join(opt(a, "--out"), f"{day}.csv.gz")
        if (mod, sub) == ("live", "selfcheck"):
            return os.path.join(opt(a, "--reports"), f"{day}.txt")
        if (mod, sub) == ("live.selfcheck", None):  # --early-only: yalnız daily_early.csv satırı
            return os.path.join(opt(a, "--reports"), "daily_early.csv")
        for name in ("--out", "--save", "--report"):
            if opt(a, name):
                return opt(a, name)
        if opt(a, "--out-dir"):
            return os.path.join(opt(a, "--out-dir"), f"{day}.csv.gz")
        raise AssertionError(f"çıktısı bilinmeyen komut: {a}")

    @staticmethod
    def write_early(reports, day):
        """Gerçek yazıcıyla (live.selfcheck.write_day_row): tam alanlı satır; okunamayan dosya kenara alınır."""
        from live import selfcheck
        os.makedirs(reports, exist_ok=True)
        selfcheck.write_day_row(reports, selfcheck.EARLY_SUMMARY, selfcheck.EARLY_FIELDS,
                                {"date": day, "win_early": 0.05, "early_warn": 0})

    @staticmethod
    def write(path):
        if path.endswith("daily_early.csv"):
            raise AssertionError("write_early kullanılmalı")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        if path.endswith(".csv.gz"):
            gz_write(path, "a,b\n1,2\n")
        elif path.endswith(".pkl"):
            with open(path, "wb") as f:
                pickle.dump({"ok": 1}, f)
        elif path.endswith(".zip") or path.endswith(".zip.tmp"):
            with zipfile.ZipFile(path, "w") as z:
                z.writestr("stop_times.txt", "trip_id\n1\n")
        else:
            with open(path, "w") as f:
                f.write("x\n")

    def subs(self):
        return [(m, s) for m, s, _ in self.calls]

    def called(self, mod, sub=None, day=None):
        return [c for c in self.calls if c[0] == mod and (sub is None or c[1] == sub)
                and (day is None or c[2] == day)]


class Base(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.root, True)
        self._patch(nightly, "ML_PYTHON", None)
        self._patch(nightly, "PLANNED_MIN_LINES", 2)
        self._patch(nightly, "DEPLOY_LOCK", os.path.join(self.root, "kod", ".deploy-lock"))
        self._patch(nightly.logging, "basicConfig", lambda **kw: None)
        logging.getLogger("nightly").setLevel(logging.CRITICAL)
        self.addCleanup(logging.getLogger("nightly").setLevel, logging.NOTSET)

    def _patch(self, target, name, value):
        p = mock.patch.object(target, name, value)
        p.start()
        self.addCleanup(p.stop)

    def run_night(self, fake=None, args=(), today=TODAY, restart=True):
        fake = fake or FakeRun()
        argv = ["--data", self.root, *args] + ([] if restart else ["--restart", ""])
        with mock.patch.object(nightly.subprocess, "run", fake):
            code = nightly.main(argv, today=today)
        time.sleep(0.02)  # koşular arası dosya zamanları ayrışsın
        return code, fake

    def state(self):
        with open(os.path.join(self.root, "state", "nightly.json")) as f:
            return json.load(f)

    def path(self, *parts):
        return os.path.join(self.root, *parts)

    def passing(self, d):
        return self.path("derived", "passings", f"{d.isoformat()}.csv.gz")


class NormalDay(Base):
    def test_01_normal_day_order(self):
        make_data(self.root, TODAY, [YDAY])
        code, f = self.run_night()
        self.assertEqual(code, 0)
        subs = f.subs()
        for x in [("passing", "run"), ("eta", "build-table"), ("gtfsprep.planned", None), ("eta", "build-uncertainty"),
                  ("eta", "build-correction"), ("eta", "build-asym"), ("eta", "dep-build"), ("eta", "dep-history"),
                  ("live", "hold-rates"), ("systemctl", "restart")]:
            self.assertIn(x, subs)
        i = subs.index
        self.assertLess(i(("passing", "run")), i(("eta", "build-table")))
        self.assertLess(i(("eta", "build-table")), i(("gtfsprep.planned", None)))
        self.assertLess(i(("gtfsprep.planned", None)), i(("eta", "build-uncertainty")))
        self.assertLess(i(("live", "hold-rates")), i(("systemctl", "restart")))
        self.assertEqual(f.called("passing", "run"), [("passing", "run", YDAY.isoformat())])
        self.assertEqual(len(f.called("systemctl")), 1)  # eğitim yoksa tek yeniden başlatma
        st = self.state()
        self.assertIn("last_restart", st)
        self.assertEqual(st["last_run"]["exit"], 0)
        self.assertTrue(os.path.exists(self.path("gtfs", "iett_planned.gtfs.zip")))
        self.assertFalse(os.path.exists(self.path("gtfs", "iett_planned.gtfs.zip.tmp")))
        self.assertTrue(os.path.exists(self.path("gtfs", "history", f"iett_planned_{TODAY}.gtfs.zip")))
        # yalnız izinli komutlar (test 23: ağ yok)
        for argv in f.argvs:
            a = argv[3:] if argv[:3] == ["nice", "-n", "19"] else argv
            if a[0] == "sudo":
                self.assertEqual(a[:3], ["sudo", "systemctl", "restart"])
            else:
                self.assertIn(a[0], (sys.executable, FAKE_ML))
                self.assertIn(a[2], ("passing", "eta", "live", "gtfsprep.planned"))

    def test_02_idempotent(self):
        make_data(self.root, TODAY, [YDAY])
        self.run_night()
        code, f = self.run_night()
        self.assertEqual(code, 0)
        for mod, sub in [("passing", "run"), ("eta", "build-table"), ("gtfsprep.planned", None), ("systemctl", "restart"),
                         ("eta", "build-uncertainty"), ("eta", "dep-history"), ("live", "hold-rates")]:
            self.assertEqual(f.called(mod, sub), [], (mod, sub))

    def test_03_late_archive(self):
        d = TODAY - timedelta(days=3)
        make_data(self.root, TODAY, [d], archive_delay=3)
        code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertTrue(os.path.exists(nightly.archive_file(self.root, d)))
        self.assertEqual(f.called("passing", "run"), [("passing", "run", d.isoformat())])

    def test_03b_archive_not_read_from_future_file(self):
        d = TODAY - timedelta(days=1)
        make_data(self.root, TODAY, [d], archive_delay=2)  # bugünden sonraki dosya: bakılmaz
        self.assertFalse(nightly.convert_archive(self.root, d, TODAY))

    def test_04_truncated_raw_archive(self):
        make_data(self.root, TODAY, [YDAY], archive_delay=None)
        src = self.path("raw", "archive_tasks", f"{TODAY.isoformat()}.jsonl.gz")
        gz_write(src, archive_rec(YDAY))
        blob = gzip.compress((archive_rec(YDAY) * 500).encode())
        with open(src, "ab") as f:
            f.write(blob[:len(blob) // 2])  # toplayıcı ekleme ortasında öldü
        self.assertTrue(nightly.convert_archive(self.root, YDAY, TODAY))
        with gzip.open(nightly.archive_file(self.root, YDAY), "rt") as f:
            self.assertEqual(json.load(f), [{"x": 1}])
        planned = self.path("raw", "planned_departures", f"{YDAY.isoformat()}.jsonl.gz")
        with open(planned, "ab") as f:
            f.write(blob[:len(blob) // 2])
        self.assertEqual(nightly.latest_planned(self.root), planned)
        # tarifeyi gerçekten kuran okuyucu da aynı dosyayı okuyabilmeli (inceleme bulgusu 2)
        from gtfsprep.planned import load_planned
        self.assertEqual(sorted(load_planned(planned)), [("15F_G_D0", "I", 21600), ("500T_G_D0", "I", 21600)])


class Backlog(Base):
    def test_05_backlog_newest_first(self):
        days = [TODAY - timedelta(days=k) for k in (4, 3, 2, 1)]
        make_data(self.root, TODAY, days)
        code, f = self.run_night(args=["--max-days", "2"])
        self.assertEqual(code, 0)
        self.assertEqual([c[2] for c in f.called("passing", "run")], [days[3].isoformat(), days[2].isoformat()])
        self.assertEqual(self.state()["last_run"]["backlog"], [days[1].isoformat(), days[0].isoformat()])
        self.assertEqual(len(f.called("eta", "build-table")), 1)
        code, f = self.run_night(args=["--max-days", "2"])
        self.assertEqual([c[2] for c in f.called("passing", "run")], [days[1].isoformat(), days[0].isoformat()])
        self.assertEqual(len(f.called("eta", "build-table")), 1)  # geç işlenen günler tabloyu yeniden kurdurur
        self.assertEqual(self.state()["last_run"]["backlog"], [])

    def test_06_catchup_deadline(self):
        days = [TODAY - timedelta(days=k) for k in (3, 2, 1)]
        make_data(self.root, TODAY, days)
        clock = [0.0]

        def on_call(key, day):
            if key == ("passing", "run"):
                clock[0] += 41 * 60

        self._patch(nightly.time, "monotonic", lambda: clock[0])
        code, f = self.run_night(FakeRun(on_call=on_call))
        self.assertEqual(code, 0)
        self.assertEqual([c[2] for c in f.called("passing", "run")], [days[2].isoformat()])
        self.assertEqual(self.state()["last_run"]["backlog"], [days[1].isoformat(), days[0].isoformat()])
        for x in [("eta", "build-table"), ("gtfsprep.planned", None), ("systemctl", "restart")]:
            self.assertIn(x, f.subs())

    def test_14_archive_arrives_at_noon(self):
        d2 = TODAY - timedelta(days=2)
        make_data(self.root, TODAY, [d2, YDAY], archive_delay=None)
        add_archive(self.root, d2, 1)
        code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(f.called("passing", "run"), [("passing", "run", d2.isoformat())])
        self.assertEqual(len(f.called("gtfsprep.planned")), 1)
        self.assertEqual(len(f.called("systemctl")), 1)
        self.assertEqual(len(f.called("eta", "dep-history")), 1)
        add_archive(self.root, YDAY, 1)  # öğlen arşiv geldi
        code, f = self.run_night()
        self.assertEqual(code, 0)
        subs = f.subs()
        self.assertEqual(f.called("passing", "run"), [("passing", "run", YDAY.isoformat())])
        self.assertLess(subs.index(("passing", "run")), subs.index(("eta", "build-table")))
        self.assertLess(subs.index(("eta", "build-table")), subs.index(("gtfsprep.planned", None)))
        self.assertEqual(len(f.called("systemctl")), 1)
        self.assertEqual(len(f.called("eta", "dep-history")), 1)  # damgadaki en yeni arşiv günü değişti
        self.assertEqual(len(f.called("live", "hold-rates")), 1)


class Partials(Base):
    def test_07_old_partial_passing_in_window(self):
        d = TODAY - timedelta(days=2)
        make_data(self.root, TODAY, [d])
        truncated_gz(self.passing(d))
        code, f = self.run_night()
        self.assertEqual(code, 0)
        parts = [n for n in os.listdir(self.path("derived", "passings")) if ".partial-" in n]
        self.assertEqual(len(parts), 1)
        self.assertEqual(f.called("passing", "run"), [("passing", "run", d.isoformat())])
        self.assertTrue(nightly.gz_complete(self.passing(d)))
        self.assertEqual(len(f.called("eta", "build-table")), 1)

    def test_08_partial_outside_lookback_inside_table_window(self):
        make_data(self.root, TODAY, [])
        good = TODAY - timedelta(days=3)
        old = TODAY - timedelta(days=20)
        FakeRun.write(self.passing(good))
        truncated_gz(self.passing(old))
        time.sleep(0.02)
        FakeRun.write(self.path("derived", "segment_table.pkl"))  # tablo bütün dosyalardan yeni
        FakeRun.write(self.path("derived", "priors.pkl"))
        os.utime(self.path("derived", "segment_table.pkl"))
        code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertFalse(os.path.exists(self.passing(old)))
        self.assertTrue(any(n.startswith(f"{old}.csv.gz.partial-") for n in os.listdir(self.path("derived", "passings"))))
        self.assertEqual(f.called("passing", "run"), [])
        self.assertEqual(len(f.called("eta", "build-table")), 1)

    def test_09_passing_dies_halfway(self):
        make_data(self.root, TODAY, [YDAY])
        fake = FakeRun(partial=[("passing", "run")])
        code, f = self.run_night(fake)
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(self.passing(YDAY)))
        self.assertEqual(self.state()["failures"][YDAY.isoformat()]["passing"], 1)
        self.assertIn(("gtfsprep.planned", None), f.subs())
        self.assertIn(("systemctl", "restart"), f.subs())
        code, f = self.run_night(FakeRun(partial=[("passing", "run")]))
        self.assertEqual(self.state()["failures"][YDAY.isoformat()]["passing"], 2)
        code, f = self.run_night(FakeRun(partial=[("passing", "run")]))
        self.assertEqual(f.called("passing", "run"), [])
        code, f = self.run_night(args=["--retry-failed"])
        self.assertEqual(f.called("passing", "run"), [("passing", "run", YDAY.isoformat())])
        self.assertEqual(code, 0)

    def test_09b_rc0_but_partial_output_not_done(self):
        make_data(self.root, TODAY, [YDAY])

        def on_call(key, day):
            if key == ("passing", "run"):
                fake.fail[key] = 0  # çıkış 0 ama çıktı yarım (eski yazıcı)
                truncated_gz(self.passing(YDAY))

        fake = FakeRun(on_call=on_call)
        code, f = self.run_night(fake)
        self.assertEqual(code, 1)
        self.assertFalse(os.path.exists(self.passing(YDAY)))
        self.assertEqual(self.state()["failures"][YDAY.isoformat()]["passing"], 1)


class Isolation(Base):
    def test_10_optional_failures_isolated(self):
        make_data(self.root, TODAY, [YDAY])
        self._patch(nightly, "ML_PYTHON", FAKE_ML)
        FakeRun.write(self.path("derived", "gbm_live_features", f"{YDAY}.csv.gz"))
        with open(self.path("derived", "gbm_publish.json"), "w") as f:
            f.write("{bozuk")
        fake = FakeRun(fail={("live", "selfcheck"): 1, ("eta", "gbm-train"): -9},
                       raise_={("eta", "build-uncertainty"): subprocess.TimeoutExpired})
        code, f = self.run_night(fake)
        self.assertEqual(code, 0)
        for x in [("eta", "build-table"), ("gtfsprep.planned", None), ("systemctl", "restart"), ("live", "selfcheck"),
                  ("eta", "gbm-train"), ("eta", "build-correction")]:
            self.assertIn(x, f.subs())
        steps = {s["step"]: s for s in self.state()["last_run"]["steps"]}
        self.assertFalse(steps["asym"]["ok"])
        self.assertFalse(steps["uncertainty"]["ok"])

    def test_11_table_fails(self):
        make_data(self.root, TODAY, [YDAY])
        code, f = self.run_night(FakeRun(fail={("eta", "build-table"): 1}))
        self.assertEqual(code, 1)
        self.assertIn(("gtfsprep.planned", None), f.subs())
        self.assertIn(("systemctl", "restart"), f.subs())
        code, f = self.run_night()
        self.assertEqual(len(f.called("eta", "build-table")), 1)  # geçişler tablodan yeni: yeniden denenir
        self.assertEqual(code, 0)

    def test_12_crash_recovery(self):
        make_data(self.root, TODAY, [YDAY])
        with self.assertRaises(KeyboardInterrupt):
            self.run_night(FakeRun(crash_after=("eta", "build-table")))
        self.assertIsNone(self.state()["last_run"]["exit"])
        code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(f.called("eta", "build-table"), [])
        self.assertEqual(len(f.called("gtfsprep.planned")), 1)
        self.assertEqual(len(f.called("systemctl")), 1)

    def test_13_restart_fails(self):
        make_data(self.root, TODAY, [YDAY])
        code, f = self.run_night(FakeRun(fail={("systemctl", "restart"): 1}))
        self.assertEqual(code, 1)
        self.assertNotIn("last_restart", self.state())
        code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(f.called("passing", "run"), [])
        self.assertEqual(len(f.called("systemctl")), 1)
        self.assertIn("last_restart", self.state())


class ServedSteps(Base):
    def test_15_dep_build_needs_archive(self):
        d = TODAY - timedelta(days=2)
        make_data(self.root, TODAY, [d, YDAY], archive_delay=None)
        add_archive(self.root, d, 1)
        code, f = self.run_night()
        self.assertEqual(f.called("eta", "dep-build"), [("eta", "dep-build", d.isoformat())])

    def test_16_asym_since(self):
        make_data(self.root, TODAY, [YDAY])
        pub = self.path("derived", "gbm_publish.json")
        os.makedirs(os.path.dirname(pub), exist_ok=True)
        with open(pub, "w") as f:
            json.dump({"since": YDAY.isoformat()}, f)
        code, f = self.run_night()
        self.assertEqual(f.called("eta", "build-asym"), [])
        d3 = TODAY - timedelta(days=3)
        make_data(self.root, TODAY, [d3], archive_delay=1)
        with open(pub, "w") as f:
            json.dump({"since": d3.isoformat()}, f)
        code, f = self.run_night()  # d3 geç işlenir; since = d3, hazır günler d3 ve dün
        self.assertEqual(len(f.called("eta", "build-asym")), 1)
        argv = [a for a in f.argvs if "build-asym" in a][0]
        self.assertEqual(opt(argv, "--since"), d3.isoformat())
        self.assertTrue(opt(argv, "--out").endswith("asym_gbm.json"))
        code, f = self.run_night()
        self.assertEqual(f.called("eta", "build-asym"), [])
        d2 = TODAY - timedelta(days=2)
        make_data(self.root, TODAY, [d2], archive_delay=1)  # geç gelen gün: sonraki koşuda yeniden kurdurur
        code, f = self.run_night()
        self.assertEqual(len(f.called("eta", "build-asym")), 1)

    def test_17_gbm_train_age_and_backlog(self):
        days = [TODAY - timedelta(days=k) for k in (3, 2, 1)]
        make_data(self.root, TODAY, days)
        FakeRun.write(self.path("derived", "gbm_live_features", f"{days[0]}.csv.gz"))
        gm = self.path("derived", "gbm_live.txt")
        FakeRun.write(gm)
        self._patch(nightly, "ML_PYTHON", FAKE_ML)
        now = time.time()
        os.utime(gm, (now - 7.5 * 86400, now - 7.5 * 86400))
        code, f = self.run_night(args=["--max-days", "1"])  # iki gün birikimde
        self.assertEqual(f.called("eta", "gbm-train"), [])
        os.utime(gm, (now - 8.5 * 86400, now - 8.5 * 86400))
        code, f = self.run_night(args=["--max-days", "1"])
        self.assertEqual(len(f.called("eta", "gbm-train")), 1)
        argv = [a for a in f.argvs if "gbm-train" in a][0]
        self.assertEqual(argv[:4], ["nice", "-n", "19", FAKE_ML])
        self.assertEqual(argv[argv.index("--days") + 1], "28")
        self.assertEqual(argv[argv.index("--sample") + 1], "0.36")  # bellek: 8 GB'lık VM

    def test_17b_no_ml_python(self):
        make_data(self.root, TODAY, [YDAY])
        FakeRun.write(self.path("derived", "gbm_live_features", f"{YDAY}.csv.gz"))
        FakeRun.write(self.path("derived", "dep_features", f"{YDAY}.csv.gz"))
        code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(f.called("eta", "gbm-train"), [])
        self.assertEqual(f.called("eta", "dep-train"), [])
        self.assertTrue(all(s["ok"] for s in self.state()["last_run"]["steps"]))

    def test_18_training_after_restart(self):
        make_data(self.root, TODAY, [YDAY])
        self._patch(nightly, "ML_PYTHON", FAKE_ML)
        FakeRun.write(self.path("derived", "gbm_live_features", f"{YDAY}.csv.gz"))
        code, f = self.run_night()
        subs = f.subs()
        self.assertEqual(code, 0)
        restarts = [i for i, x in enumerate(subs) if x == ("systemctl", "restart")]
        self.assertEqual(len(restarts), 2)  # model yazıldı → ikinci yeniden başlatma
        self.assertLess(restarts[0], subs.index(("eta", "gbm-train")))
        self.assertLess(subs.index(("eta", "dep-train")), restarts[1])
        code, f = self.run_night()
        self.assertEqual(f.called("systemctl"), [])

    def test_19_template_fails_no_stale_template(self):
        make_data(self.root, TODAY, [YDAY])
        hist = self.path("gtfs", "history", f"iett_planned_{YDAY}.gtfs.zip")
        FakeRun.write(hist)
        tpl = self.path("tmp", "template.gtfs.zip")
        FakeRun.write(tpl)  # önceki günden kalmış şablon

        seen = []

        def on_call(key, day):
            if key == ("gtfsprep.planned", None) and day == YDAY.isoformat():
                seen.append(os.path.exists(tpl))

        code, f = self.run_night(FakeRun(fail={("gtfsprep.planned", None): 1}, on_call=on_call))
        self.assertEqual(seen, [False])
        self.assertEqual(f.called("eta", "evaluate-schedule"), [])
        self.assertFalse(os.path.exists(tpl))
        self.assertEqual(code, 1)  # bugünün tarifesi de kurulamadı (aynı sahte komut)

    def test_19b_schedule_eval_with_template(self):
        make_data(self.root, TODAY, [YDAY])
        FakeRun.write(self.path("gtfs", "history", f"iett_planned_{YDAY}.gtfs.zip"))
        code, f = self.run_night()
        self.assertEqual(code, 0)
        argv = [a for a in f.argvs if "evaluate-schedule" in a][0]
        self.assertIn("sablon", argv)
        self.assertFalse(os.path.exists(self.path("tmp", "template.gtfs.zip")))


class ReviewRound1(Base):
    """Çapraz inceleme (inceleme bulgusu) bulgularının senaryoları."""

    def test_r1_planned_file_grows_rebuilds_schedule_once(self):
        make_data(self.root, TODAY, [YDAY])
        code, f = self.run_night()
        self.assertEqual(len(f.called("gtfsprep.planned")), 1)
        planned = self.path("raw", "planned_departures", f"{YDAY.isoformat()}.jsonl.gz")
        gz_write(planned, planned_rec("34AS"), "at")  # toplayıcı aynı dosyaya hat ekledi
        code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(len(f.called("gtfsprep.planned")), 1)
        self.assertEqual(len(f.called("systemctl")), 1)
        self.assertEqual(f.called("eta", "build-table"), [])
        code, f = self.run_night()  # dosya değişmedi: yeniden kurma ve yeniden başlatma yok
        self.assertEqual(f.called("gtfsprep.planned"), [])
        self.assertEqual(f.called("systemctl"), [])

    def _table_newer_than_inputs(self, days_back, broken):
        make_data(self.root, TODAY, [])
        for k in days_back:
            FakeRun.write(self.passing(TODAY - timedelta(days=k)))
        truncated_gz(self.passing(TODAY - timedelta(days=broken)))
        time.sleep(0.02)
        FakeRun.write(self.path("derived", "priors.pkl"))
        time.sleep(0.02)
        FakeRun.write(self.path("derived", "segment_table.pkl"))

    def test_r3_table_invalidation_survives_failure(self):
        self._table_newer_than_inputs([3, 4], broken=20)
        code, f = self.run_night(FakeRun(fail={("eta", "build-table"): 1}))
        self.assertEqual(code, 1)
        self.assertEqual(len(f.called("eta", "build-table")), 1)
        self.assertEqual(len(self.state()["table_invalid"]), 1)
        self.assertEqual(f.called("gtfsprep.planned"), [])  # geçersiz tabloyla tarife üretilmez
        code, f = self.run_night()  # yeni veri yok, dosya artık globda yok: yine de yeniden kurulmalı
        self.assertEqual(code, 0)
        self.assertEqual(len(f.called("eta", "build-table")), 1)
        self.assertEqual(len(f.called("gtfsprep.planned")), 1)
        self.assertNotIn("table_invalid", self.state())
        code, f = self.run_night()
        self.assertEqual(f.called("eta", "build-table"), [])

    def test_r3_table_invalidation_survives_crash(self):
        self._table_newer_than_inputs([3, 4], broken=20)
        with self.assertRaises(KeyboardInterrupt):
            self.run_night(FakeRun(raise_={("eta", "build-table"): KeyboardInterrupt}))
        self.assertIn("table_invalid", self.state())
        code, f = self.run_night()
        self.assertEqual(len(f.called("eta", "build-table")), 1)
        self.assertNotIn("table_invalid", self.state())

    def test_r2_invalid_table_without_inputs(self):
        """Tur 2: tablonun tek girdisi bozuk ve yeniden üretilemiyor (lookback dışında) → tablo da tarife de
        kurulmaz, temel adım başarısız, işaret korunur, yayındaki dosyalara dokunulmaz, yeniden başlatma yok."""
        self._table_newer_than_inputs([], broken=20)
        out = self.path("gtfs", "iett_planned.gtfs.zip")
        FakeRun.write(out)
        planned = self.path("raw", "planned_departures", f"{YDAY.isoformat()}.jsonl.gz")
        with open(out + ".source", "w") as f:
            f.write(f"{planned} {YDAY}")  # dünkü tarife: normalde bugün yeniden kurulurdu
        os.makedirs(self.path("state"), exist_ok=True)
        time.sleep(0.02)
        with open(self.path("state", "nightly.json"), "w") as f:
            json.dump({"last_restart": time.time()}, f)
        time.sleep(0.02)
        table = self.path("derived", "segment_table.pkl")
        before = {}
        for p in (table, out):
            with open(p, "rb") as fh:
                before[p] = (fh.read(), os.path.getmtime(p))
        for _ in range(2):  # sonraki koşu da aynı: sessizce "başarılı" olmaz
            code, f = self.run_night()
            self.assertEqual(code, 1)
            self.assertEqual(f.called("eta", "build-table"), [])
            self.assertEqual(f.called("gtfsprep.planned"), [])
            self.assertEqual(f.called("systemctl"), [])
            st = self.state()
            self.assertEqual(len(st["table_invalid"]), 1)
            self.assertEqual(st["last_run"]["exit"], 1)
            self.assertIn({"step": "table", "day": None, "ok": False, "rc": None, "s": 0.0}, st["last_run"]["steps"])
            for p, (data, mtime) in before.items():
                with open(p, "rb") as fh:
                    self.assertEqual(fh.read(), data)
                self.assertEqual(os.path.getmtime(p), mtime)
        FakeRun.write(self.passing(TODAY - timedelta(days=3)))  # girdi geldi
        code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(len(f.called("eta", "build-table")), 1)
        self.assertNotIn("table_invalid", self.state())
        subs = f.subs()
        self.assertLess(subs.index(("eta", "build-table")), subs.index(("gtfsprep.planned", None)))
        self.assertEqual(len(f.called("systemctl")), 1)

    def test_r4_scan_follows_table_selection_with_gaps(self):
        # Tablo son 3 DOSYAYI okuyor; tarihler kesintili, bozuk dosya 30 gün önce (takvim penceresinin dışında)
        self._table_newer_than_inputs([2, 10, 40, 60], broken=30)
        truncated_gz(self.passing(TODAY - timedelta(days=50)))  # seçime hiç girmeyen bozuk dosya
        code, f = self.run_night(args=["--table-days", "3"])
        self.assertEqual(code, 0)
        names = os.listdir(self.path("derived", "passings"))
        d30, d40, d50 = (TODAY - timedelta(days=k) for k in (30, 40, 50))
        self.assertTrue(any(n.startswith(f"{d30}.csv.gz.partial-") for n in names))
        self.assertIn(f"{d40}.csv.gz", names)  # karantinadan sonra seçime girdi, tam: dokunulmadı
        self.assertIn(f"{d50}.csv.gz", names)  # tabloya girmiyor: taranmadı
        self.assertEqual(len(f.called("eta", "build-table")), 1)
        from eta.table_inputs import table_files
        sel = [os.path.basename(p) for p in table_files(self.path("derived", "passings"), 3)]
        self.assertEqual(sel, [f"{d40}.csv.gz", f"{TODAY - timedelta(days=10)}.csv.gz",
                               f"{TODAY - timedelta(days=2)}.csv.gz"])

    def test_r6_late_deadline_checked_before_each_day_step(self):
        make_data(self.root, TODAY, [YDAY])
        FakeRun.write(self.path("gtfs", "history", f"iett_planned_{YDAY}.gtfs.zip"))
        clock = [0.0]

        def on_call(key, day):
            if key == ("live", "selfcheck"):
                clock[0] = 81 * 60  # selfcheck 79. dakikada başladı, 81'de bitti

        self._patch(nightly.time, "monotonic", lambda: clock[0])
        code, f = self.run_night(FakeRun(on_call=on_call))
        self.assertEqual(code, 0)
        self.assertEqual(len(f.called("live", "selfcheck")), 1)
        self.assertEqual(f.called("eta", "evaluate-schedule"), [])
        self.assertEqual(f.called("eta", "gbm-features"), [])
        self.assertEqual([c for c in f.called("gtfsprep.planned") if c[2] != TODAY.isoformat()], [])

    def test_r6_budget_caps_timeout_and_is_not_a_failure(self):
        make_data(self.root, TODAY, [YDAY])
        clock = [0.0]

        def on_call(key, day):
            if key == ("systemctl", "restart"):
                clock[0] = 75 * 60  # D 75. dakikada başlıyor: 15 dk bütçe

        self._patch(nightly.time, "monotonic", lambda: clock[0])
        fake = FakeRun(on_call=on_call, raise_={("live", "selfcheck"): subprocess.TimeoutExpired})
        code, f = self.run_night(fake)
        self.assertEqual(code, 0)
        self.assertEqual(f.timeouts[("live", "selfcheck")], 15 * 60)
        self.assertNotIn("selfcheck", self.state()["failures"].get(YDAY.isoformat(), {}))
        steps = [s for s in self.state()["last_run"]["steps"] if s["step"] == "selfcheck"]
        self.assertFalse(steps[0]["ok"])
        # bütçe kısıtı yokken normal zaman aşımı ve zaman aşımı başarısızlık sayılır
        clock[0] = 0.0
        code, f = self.run_night(FakeRun(raise_={("live", "selfcheck"): subprocess.TimeoutExpired}))
        self.assertEqual(f.timeouts[("live", "selfcheck")], nightly.T_OPT)
        self.assertEqual(self.state()["failures"][YDAY.isoformat()]["selfcheck"], 1)


class Edges(Base):
    def test_20_no_planned_dir(self):
        make_data(self.root, TODAY, [YDAY], planned=False)
        logging.getLogger("nightly").setLevel(logging.NOTSET)
        with self.assertLogs("nightly", "WARNING") as cm:
            code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(f.called("gtfsprep.planned"), [])
        self.assertTrue(any("planlı kalkış" in m for m in cm.output))

    def test_21_empty_data_dir(self):
        code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(f.called("eta", "build-table"), [])
        self.assertEqual(f.called("passing"), [])

    def test_22_lock_held(self):
        make_data(self.root, TODAY, [YDAY])
        os.makedirs(self.path("state"), exist_ok=True)
        with open(self.path("state", "nightly.lock"), "a") as lk:
            fcntl.flock(lk, fcntl.LOCK_EX | fcntl.LOCK_NB)
            code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(f.calls, [])

    def deploy_lock(self, started=None):
        os.makedirs(nightly.DEPLOY_LOCK)
        if started is not None:
            with open(os.path.join(nightly.DEPLOY_LOCK, "lock.json"), "w") as f:
                json.dump({"token": "x", "op": "deploy", "started": started}, f)

    def test_fresh_deploy_lock_skips_run(self):
        """yayın kilidi tazeyken gece işi hiçbir adım çalıştırmadan, hatasız çıkar."""
        make_data(self.root, TODAY, [YDAY])
        self.deploy_lock(time.time() - 600)
        logging.getLogger("nightly").setLevel(logging.NOTSET)
        with self.assertLogs("nightly", "WARNING") as cm:
            code, f = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(f.calls, [])
        self.assertTrue(any("yayın sürüyor" in m for m in cm.output))
        self.assertFalse(os.path.exists(self.path("state", "nightly.json")))

    def test_deploy_lock_without_json_uses_dir_time(self):
        make_data(self.root, TODAY, [YDAY])
        self.deploy_lock()
        code, f = self.run_night()
        self.assertEqual((code, f.calls), (0, []))

    def test_stale_deploy_lock_ignored(self):
        make_data(self.root, TODAY, [YDAY])
        self.deploy_lock(time.time() - 3 * 3600)
        logging.getLogger("nightly").setLevel(logging.NOTSET)
        with self.assertLogs("nightly", "WARNING") as cm:
            code, f = self.run_night()
        self.assertTrue(any("bayat yayın kilidi" in m for m in cm.output))
        self.assertTrue(f.called("passing"))

    def test_failures_pruned_and_state_corrupt(self):
        os.makedirs(self.path("state"), exist_ok=True)
        with open(self.path("state", "nightly.json"), "w") as f:
            json.dump({"failures": {"2026-01-01": {"passing": 2}, YDAY.isoformat(): {"passing": 1}, "x": {}}}, f)
        self.run_night()
        self.assertEqual(self.state()["failures"], {YDAY.isoformat(): {"passing": 1}})
        with open(self.path("state", "nightly.json"), "w") as f:
            f.write("{bozuk")
        code, _ = self.run_night()
        self.assertEqual(code, 0)

    def test_no_restart_flag(self):
        make_data(self.root, TODAY, [YDAY])
        code, f = self.run_night(restart=False)
        self.assertEqual(code, 0)
        self.assertEqual(f.called("systemctl"), [])


class Helpers(Base):
    def test_24_gz_complete(self):
        p = self.path("a.csv.gz")
        gz_write(p, "a,b\n1,2\n")
        self.assertTrue(nightly.gz_complete(p))
        truncated_gz(p)
        self.assertFalse(nightly.gz_complete(p))
        open(p, "wb").close()
        self.assertFalse(nightly.gz_complete(p))
        gz_write(p, "başlıksız")  # ilk satır bitmemiş
        self.assertFalse(nightly.gz_complete(p))
        with open(p, "wb") as f:
            f.write(b"gzip degil")
        self.assertFalse(nightly.gz_complete(p))
        self.assertFalse(nightly.gz_complete(self.path("yok.csv.gz")))

    def test_24_pickle_complete(self):
        p = self.path("t.pkl")
        with open(p, "wb") as f:
            pickle.dump({"a": list(range(100))}, f)
        self.assertTrue(nightly.pickle_complete(p))
        with open(p, "rb") as f:
            blob = f.read()
        with open(p, "wb") as f:
            f.write(blob[:-5])
        self.assertFalse(nightly.pickle_complete(p))
        open(p, "wb").close()
        self.assertFalse(nightly.pickle_complete(p))
        self.assertFalse(nightly.pickle_complete(self.path("yok.pkl")))

    def test_24_stale(self):
        out, inp = self.path("out"), self.path("in")
        self.assertTrue(nightly.stale(out, [inp]))
        FakeRun.write(inp)
        time.sleep(0.02)
        FakeRun.write(out)
        self.assertFalse(nightly.stale(out, [inp]))
        self.assertFalse(nightly.stale(out, [inp, self.path("yok")]))
        time.sleep(0.02)
        FakeRun.write(inp)
        self.assertTrue(nightly.stale(out, [inp]))
        # rsync -t gibi eski mtime korunsa da ctime yeni: bayat sayılır
        os.utime(inp, (1_000_000, 1_000_000))
        self.assertTrue(nightly.stale(out, [inp]))

    def test_24_quarantine_outside_globs(self):
        import glob
        p = self.path("derived", "passings", "2026-11-01.csv.gz")
        truncated_gz(p)
        new = nightly.quarantine(p)
        self.assertTrue(os.path.exists(new))
        self.assertFalse(os.path.exists(p))
        self.assertEqual(glob.glob(self.path("derived", "passings", "*.csv.gz")), [])

    def test_help_flags(self):
        import contextlib
        import io
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), self.assertRaises(SystemExit):
            nightly.main(["--help"])
        text = buf.getvalue()
        for flag in ("--data", "--table-days", "--restart", "--lookback", "--max-days", "--retry-failed"):
            self.assertIn(flag, text)
        self.assertNotIn("--today", text)

    def test_no_network_imports(self):
        with open(os.path.join(ROOT, "scripts", "vm", "nightly.py"), encoding="utf-8") as f:
            src = f.read()
        for word in ("urllib", "http", "soap", "socket", "requests"):
            self.assertNotIn(word, src)


class TmpFiles(Base):
    """Güvenlik taraması S-10: sabit adlı <yol>.tmp'ye konmuş bağlantı izlenmez; izinler ve sonuç aynı."""

    def test_planted_tmp_symlink_not_followed(self):
        victim = self.path("kurban.txt")
        with open(victim, "w") as f:
            f.write("dokunma")
        mask = os.umask(0)
        os.umask(mask)
        targets = [self.path("state", "nightly.json"), nightly.archive_file(self.root, YDAY),
                   self.path("gtfs", "history", f"iett_planned_{TODAY.isoformat()}.gtfs.zip")]
        for t in targets:
            os.makedirs(os.path.dirname(t), exist_ok=True)
            os.symlink(victim, t + ".tmp")
        nightly.write_json_atomic(targets[0], {"a": "ç"})
        make_data(self.root, TODAY, [YDAY])
        self.assertTrue(nightly.convert_archive(self.root, YDAY, TODAY))
        src = self.path("iett_planned.gtfs.zip")
        with open(src, "wb") as f:
            f.write(b"PK-zip")
        nightly.keep_history(src, os.path.dirname(targets[2]), TODAY)
        with open(victim) as f:
            self.assertEqual(f.read(), "dokunma")
        self.assertEqual(self.state(), {"a": "ç"})
        with gzip.open(targets[1], "rt") as f:
            self.assertEqual(json.load(f), [{"x": 1}])
        with open(targets[2], "rb") as f:
            self.assertEqual(f.read(), b"PK-zip")
        for t in targets:
            self.assertEqual(os.stat(t).st_mode & 0o777, 0o666 & ~mask, t)  # open() ile aynı izin
            left = [n for n in os.listdir(os.path.dirname(t)) if n.endswith(".tmp") and not os.path.islink(
                os.path.join(os.path.dirname(t), n))]
            self.assertEqual(left, [], t)

    def test_failed_write_leaves_no_tmp(self):
        os.makedirs(self.path("state"))

        def boom(f):
            f.write(b"yarim")
            raise RuntimeError("yazım kesildi")
        with self.assertRaises(RuntimeError):
            nightly.replace_from_tmp(self.path("state", "x.json"), boom)
        self.assertEqual(os.listdir(self.path("state")), [])


if __name__ == "__main__":
    unittest.main()
