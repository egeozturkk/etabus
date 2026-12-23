"""Gece işi adım kaydı (E1 ek 2): data/state/nightly_history.jsonl — gün başına tek satır, adım başına duvar ve
CPU süresi, adım başı/sonu yük ortalaması; yazım hatası gece işini düşürmez; nightly.json biçimi değişmez."""
import json
import os
import sys
from datetime import timedelta
from unittest import mock

from tests.test_nightly import Base, TODAY, YDAY, FakeRun, make_data, nightly

STEP_KEYS = {"wall_s", "cpu_s", "load_start", "load_end", "ok", "run"}


class History(Base):
    def history(self):
        with open(self.path("state", nightly.HISTORY), encoding="utf-8") as f:
            return [json.loads(x) for x in f.read().splitlines()]

    def test_one_line_per_day_with_steps(self):
        make_data(self.root, TODAY, [YDAY])
        code, f = self.run_night(FakeRun(fail={("eta", "build-asym"): 1}))
        self.assertEqual(code, 0)
        h = self.history()
        self.assertEqual(len(h), 1)
        rec = h[0]
        self.assertEqual(rec["date"], TODAY.isoformat())
        self.assertEqual(len(rec["runs"]), 1)
        self.assertEqual(set(rec["runs"][0]), {"started", "finished", "total_s", "exit"})
        self.assertEqual(rec["runs"][0]["exit"], 0)
        self.assertEqual(rec["total_s"], rec["runs"][0]["total_s"])
        steps = rec["steps"]
        self.assertIn(f"passing {YDAY.isoformat()}", steps)
        self.assertIn("table", steps)
        self.assertFalse(steps["asym"]["ok"])
        self.assertTrue(steps["table"]["ok"])
        for v in steps.values():
            self.assertEqual(set(v), STEP_KEYS)
            self.assertGreaterEqual(v["wall_s"], 0)
            self.assertEqual(v["run"], 1)
        self.assertEqual(len(steps), len(f.calls))  # her alt süreç adımı bir kez
        # nightly.json adımları eski biçimde (yeni alanlar yalnız geçmiş dosyasında)
        with open(self.path("state", "nightly.json")) as fh:
            st = json.load(fh)
        self.assertTrue(all(set(s) == {"step", "day", "ok", "rc", "s"} for s in st["last_run"]["steps"]))
        # Aynı günün ikinci koşusu aynı satıra; başka gün yeni satır
        make_data(self.root, TODAY, [TODAY - timedelta(days=2)], archive_delay=1)
        self.run_night()
        h = self.history()
        self.assertEqual(len(h), 1)
        self.assertEqual(len(h[0]["runs"]), 2)
        self.assertTrue(any(v["run"] == 2 for v in h[0]["steps"].values()))
        self.assertAlmostEqual(h[0]["total_s"], sum(r["total_s"] for r in h[0]["runs"]), places=1)
        self.run_night(today=TODAY + timedelta(days=1))
        self.assertEqual([r["date"] for r in self.history()], [TODAY.isoformat(), (TODAY + timedelta(days=1)).isoformat()])

    def test_repeated_step_names_and_cap(self):
        data, today = self.root, TODAY
        m = [{"step": "x", "day": None, "wall_s": 1.0, "cpu_s": 0.5, "load_start": 0.1, "load_end": 0.2, "ok": True}] * 3
        os.makedirs(self.path("state"))
        with open(self.path("state", nightly.HISTORY), "w") as f:
            f.write("bozuk satır\n")
        with mock.patch.object(nightly, "HISTORY_MAX", 3):
            for k in range(4):
                nightly.write_history(data, today + timedelta(days=k), {"total_s": 1.0}, m)
            nightly.write_history(data, today + timedelta(days=3), {"total_s": 2.0}, m[:1])
        h = self.history()
        self.assertEqual([r["date"] for r in h], [(today + timedelta(days=k)).isoformat() for k in (1, 2, 3)])
        self.assertEqual(list(h[-1]["steps"]), ["x", "x#2", "x#3", "x#4"])
        self.assertEqual(h[-1]["steps"]["x#4"]["run"], 2)
        self.assertEqual(h[-1]["total_s"], 3.0)
        self.assertFalse(os.path.exists(self.path("state", nightly.HISTORY + ".tmp")))

    def test_bad_fields_do_not_block_new_run(self):
        """İnceleme bulgusu: sabah kaydında total_s metin ("38.1") ise 11:15 kaydı TypeError ile eklenemiyordu. Bozuk değer
        korunur, toplamdan atlanır; yeni koşu eklenir."""
        day = TODAY.isoformat()
        os.makedirs(self.path("state"))
        bad_runs = [{"started": "a", "total_s": "38.1", "exit": 0}, {"total_s": True}, {"total_s": float("nan")},
                    "bozuk", {"total_s": 2.5}]
        with open(self.path("state", nightly.HISTORY), "w", encoding="utf-8") as f:
            f.write(json.dumps({"date": day, "total_s": "x", "runs": bad_runs, "steps": {"a": 1}}) + "\n")
        m = [{"step": "x", "day": None, "wall_s": 1.0, "cpu_s": 0.5, "load_start": 0.1, "load_end": 0.2, "ok": True}]
        nightly.write_history(self.root, TODAY, {"total_s": 4.0, "exit": 0}, m)
        h = self.history()
        self.assertEqual(len(h), 1)
        self.assertEqual(len(h[0]["runs"]), 6)
        self.assertEqual(h[0]["runs"][3:5], ["bozuk", {"total_s": 2.5}])
        self.assertEqual(h[0]["runs"][0]["total_s"], "38.1")  # bozuk değer korunur
        self.assertEqual(h[0]["runs"][-1], {"total_s": 4.0, "exit": 0})
        self.assertEqual(h[0]["total_s"], 6.5)  # 2,5 + 4,0; metin, bool ve NaN sayılmaz
        self.assertEqual(h[0]["steps"]["x"]["run"], 6)

    def test_overflowing_duration_does_not_block_new_run(self):
        """İnceleme bulgusu (E1d inceleme): total_s JSON tamsayısı 10**400 ise math.isfinite OverflowError veriyordu, yeni kayıt
        yazılmıyordu. Taşan, sonsuz ve negatif değer toplamdan çıkarılır, kayıtta kalır; yeni koşu eklenir."""
        day = TODAY.isoformat()
        os.makedirs(self.path("state"))
        big = "1" + "0" * 400
        with open(self.path("state", nightly.HISTORY), "w", encoding="utf-8") as f:
            f.write(f'{{"date": "{day}", "total_s": {big}, "runs": [{{"total_s": {big}, "exit": 0}}, '
                    f'{{"total_s": 1e400}}, {{"total_s": -5}}, {{"total_s": 2.5}}], "steps": {{}}}}\n')
        nightly.write_history(self.root, TODAY, {"total_s": 4.0, "exit": 0}, [])
        h = self.history()
        self.assertEqual(len(h), 1)
        self.assertEqual(len(h[0]["runs"]), 5)
        self.assertEqual(h[0]["runs"][0]["total_s"], 10 ** 400)  # bozuk değer korunur
        self.assertEqual(h[0]["runs"][-1], {"total_s": 4.0, "exit": 0})
        self.assertEqual(h[0]["total_s"], 6.5)
        # uçtan uca: gece işi yeni koşuyu aynı satıra ekler, çıkış kodu etkilenmez
        make_data(self.root, TODAY, [YDAY])
        code, _ = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.history()[0]["runs"]), 6)

    def test_bad_shape_line_kept_new_record_added(self):
        """Aynı güne ait ama biçimi bozuk satır (runs liste değil) silinmez, olduğu gibi kalır; yeni kayıt ayrı
        satıra yazılır, sonraki koşu geçerli satıra eklenir."""
        day = TODAY.isoformat()
        os.makedirs(self.path("state"))
        bad = json.dumps({"date": day, "runs": "x", "steps": {}})
        with open(self.path("state", nightly.HISTORY), "w", encoding="utf-8") as f:
            f.write(bad + "\n")
        for k in range(2):
            nightly.write_history(self.root, TODAY, {"total_s": 1.0}, [])
        with open(self.path("state", nightly.HISTORY), encoding="utf-8") as f:
            lines = f.read().splitlines()
        self.assertEqual(lines[0], bad)
        self.assertEqual(len(lines), 2)
        self.assertEqual(len(json.loads(lines[1])["runs"]), 2)

    def test_end_to_end_with_bad_morning_record(self):
        make_data(self.root, TODAY, [YDAY])
        os.makedirs(self.path("state"))
        with open(self.path("state", nightly.HISTORY), "w", encoding="utf-8") as f:
            f.write(json.dumps({"date": TODAY.isoformat(), "total_s": "38.1",
                                "runs": [{"total_s": "38.1", "exit": 0}], "steps": {}}) + "\n")
        code, _ = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(len(self.history()[0]["runs"]), 2)

    def test_write_failure_swallowed(self):
        make_data(self.root, TODAY, [YDAY])
        with mock.patch.object(nightly, "write_history", side_effect=OSError("disk dolu")):
            code, _ = self.run_night()
        self.assertEqual(code, 0)
        self.assertEqual(self.state()["last_run"]["exit"], 0)
        os.makedirs(self.path("state", nightly.HISTORY))  # dosya yerine klasör: gerçek yazım hatası
        code, _ = self.run_night()
        self.assertEqual(code, 0)

    def test_usage_unavailable(self):
        make_data(self.root, TODAY, [YDAY])
        with mock.patch.object(nightly.resource, "getrusage", side_effect=OSError), \
                mock.patch.object(nightly.os, "getloadavg", side_effect=OSError):
            code, _ = self.run_night()
        self.assertEqual(code, 0)
        v = next(iter(self.history()[0]["steps"].values()))
        self.assertEqual((v["cpu_s"], v["load_start"], v["load_end"]), (None, None, None))

    def test_real_child_cpu(self):
        """Gerçek alt süreçte CPU süresi ölçülür (sahte subprocess yok)."""
        n = nightly.Night(self.root, TODAY, mock.Mock(), {})
        self.assertTrue(n.cmd("cpu", [sys.executable, "-c", "sum(i * i for i in range(10_000_000))"]))
        m = n.metrics[-1]
        self.assertEqual((m["step"], m["ok"]), ("cpu", True))
        self.assertGreater(m["cpu_s"], 0)
        self.assertLessEqual(m["cpu_s"], m["wall_s"] + 0.2)
