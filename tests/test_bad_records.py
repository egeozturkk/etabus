"""Çevrimdışı okuyucularda bozuk kayıt: yalnız kendisi atlanır, sayılır, dosya başına tek özet log satırı.

matching.fleet.load_tracks / load_truth (ham filo ve hat çağrısı), live.departures.blocks / learn (görev arşivi).
Ağ çağrısı yok; dosyalar geçici dizinde.
"""
import gzip
import json
import os
import tempfile
import unittest

from live.departures import blocks, learn
from matching.fleet import load_tracks, load_truth

FETCHED = ["2026-10-13T09:00:00+00:00", "2026-10-13T09:01:00+00:00"]  # İstanbul 12:00, 12:01

BAD_FLEET = [
    {"KapiNo": "B1", "Saat": "25:00:00", "Boylam": "29.0", "Enlem": "41.0"},
    {"KapiNo": "B2", "Saat": "11:60:00", "Boylam": "29.0", "Enlem": "41.0"},
    {"KapiNo": "B3", "Saat": "-1:00:00", "Boylam": "29.0", "Enlem": "41.0"},
    {"KapiNo": "B4", "Saat": "9" * 30 + ":00:00", "Boylam": "29.0", "Enlem": "41.0"},
    {"KapiNo": "B5", "Saat": "11:00", "Boylam": "29.0", "Enlem": "41.0"},
    {"KapiNo": "B6", "Saat": None, "Boylam": "29.0", "Enlem": "41.0"},
    {"KapiNo": "B7", "Boylam": "29.0", "Enlem": "41.0"},
    {"KapiNo": "B8", "Saat": "11:00:00", "Boylam": "nan", "Enlem": "41.0"},
    {"KapiNo": "B9", "Saat": "11:00:00", "Boylam": "29.0", "Enlem": "inf"},
    {"KapiNo": "B10", "Saat": "11:00:00", "Boylam": "29,0", "Enlem": "41.0"},
    {"Saat": "11:00:00", "Boylam": "29.0", "Enlem": "41.0"},
    {"KapiNo": ["L1"], "Saat": "11:00:00", "Boylam": "29.0", "Enlem": "41.0"},
    {"KapiNo": {"x": 1}, "Saat": "11:00:00", "Boylam": "29.0", "Enlem": "41.0"},
    None, "metin", 7, ["liste"],
]


def _fleet_good(i):
    return [{"KapiNo": "A1", "Saat": f"11:5{i}:00", "Boylam": "29.01", "Enlem": "41.01"},
            {"KapiNo": "A2", "Saat": f"11:5{i}:30", "Boylam": "29.02", "Enlem": "41.02"},
            {"KapiNo": "A3", "Saat": "23:59:00", "Boylam": "29.03", "Enlem": "41.03"}]  # dünden


def _write_jsonl(path, payloads):
    with gzip.open(path, "wt", encoding="utf-8") as f:
        for fetched, payload in zip(FETCHED, payloads):
            f.write(json.dumps({"fetched_at_utc": fetched, "params": {}, "ok": True, "payload": payload}) + "\n")


def _ms(s):
    return f"/Date({int(s * 1000)})/"


T0 = 1792058400  # 2026-10-13 09:00 İstanbul


def _archive_good():
    """İki araç, ikişer hat; her araç gün boyu ardışık görevler (learn için hat başına 20+ görev)."""
    rows = []
    for k, line in (("K1", "15F"), ("K2", "500T")):
        for i in range(24):
            p = T0 + i * 1800
            rows.append({"SKAPINUMARA": k, "SHATKODU": line, "SGUZERGAHKODU": f"{line}_G_D0", "SGOREVDURUM": "T",
                         "DTPLANLANANBASLANGICZAMANI": _ms(p), "DTBASLAMAZAMANI": _ms(p + 60 + i),
                         "DTBITISZAMANI": _ms(p + 1500 + 7 * i)})
    rows.append({"SKAPINUMARA": None, "SHATKODU": "15F", "SGUZERGAHKODU": "15F_G_D0", "SGOREVDURUM": "I",
                 "DTPLANLANANBASLANGICZAMANI": _ms(T0)})  # iptal: zaten atlanıyor, bozuk sayılmaz
    rows.append({"SKAPINUMARA": "K3", "SHATKODU": "15F", "SGUZERGAHKODU": "15F_G_D0", "SGOREVDURUM": "T",
                 "DTPLANLANANBASLANGICZAMANI": None, "DTBASLAMAZAMANI": None, "DTBITISZAMANI": None})  # saatsiz
    return rows


def _task(**kw):
    r = {"SKAPINUMARA": "K9", "SHATKODU": "15F", "SGUZERGAHKODU": "15F_G_D0", "SGOREVDURUM": "T",
         "DTPLANLANANBASLANGICZAMANI": _ms(T0 + 300), "DTBASLAMAZAMANI": _ms(T0 + 360),
         "DTBITISZAMANI": _ms(T0 + 1800)}
    r.update(kw)
    return {k: v for k, v in r.items() if v is not KeyError}


# Hem blocks hem learn için bozuk: kayıt sözlük değil, kapı no eksik/anahtar olamaz, planlı zaman metin değil/taşar.
BAD_COMMON = [
    None, "metin", 7, ["liste"],
    _task(SKAPINUMARA=KeyError),
    _task(SKAPINUMARA=["K9"]),
    _task(DTPLANLANANBASLANGICZAMANI=1792058700000),
    _task(DTPLANLANANBASLANGICZAMANI="/Date(" + "9" * 400 + ")/"),  # float'a sığmaz
]
# blocks güzergah koduna ve planlı saatin takvim karşılığına bakar (hat koduna ve gerçek zamanlara bakmaz).
BAD_BLOCKS = BAD_COMMON + [
    _task(SGUZERGAHKODU=KeyError),
    _task(SGUZERGAHKODU=12),
    _task(DTPLANLANANBASLANGICZAMANI="/Date(99999999999999999)/"),  # datetime'a sığmaz
]
# learn hat koduna ve gerçek zamanlara bakar (güzergah koduna bakmaz).
BAD_LEARN = BAD_COMMON + [
    _task(SHATKODU=KeyError),
    _task(SHATKODU=None),
    _task(SHATKODU=["15F"]),
    _task(DTBASLAMAZAMANI=1792058760000),
]


class FleetBadRecordTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def path(self, name):
        return os.path.join(self.tmp.name, name)

    def test_load_tracks_skips_only_bad_records(self):
        clean, mixed = self.path("clean.jsonl.gz"), self.path("mixed.jsonl.gz")
        _write_jsonl(clean, [_fleet_good(0), _fleet_good(1)])
        _write_jsonl(mixed, [BAD_FLEET[:9] + _fleet_good(0) + BAD_FLEET[9:], _fleet_good(1) + BAD_FLEET])
        with self.assertNoLogs("matching.fleet"):
            want = load_tracks(clean)
        with self.assertLogs("matching.fleet", "WARNING") as cm:
            got = load_tracks(mixed)
        self.assertEqual(got, want)
        self.assertEqual(sorted(got), ["A1", "A2", "A3"])
        self.assertEqual(len(cm.output), 1)  # dosya başına tek satır
        self.assertIn(f"{2 * len(BAD_FLEET)} bozuk filo kaydı atlandı", cm.output[0])
        self.assertIn("25:00:00", cm.output[0])  # örnek kayıt (ilk bozuk)

    def test_load_tracks_example_truncated(self):
        mixed = self.path("long.jsonl.gz")
        _write_jsonl(mixed, [[{"KapiNo": "X" * 1000, "Saat": "24:00:00", "Boylam": "29", "Enlem": "41"}], []])
        with self.assertLogs("matching.fleet", "WARNING") as cm:
            self.assertEqual(load_tracks(mixed), {})
        self.assertLess(len(cm.output[0]), 500)
        self.assertTrue(cm.output[0].endswith("…"))

    def test_load_truth_skips_only_bad_records(self):
        good = [{"kapino": "A1", "hatkodu": "15F", "guzergahkodu": "15F_G_D0",
                 "son_konum_zamani": "2026-10-13 11:59:00"},
                {"kapino": "A2", "hatkodu": "500T", "guzergahkodu": "500T_D_D0",
                 "son_konum_zamani": "2026-10-13 11:58:00"}]
        bad = [{"kapino": "B1", "hatkodu": "15F", "guzergahkodu": "15F_G_D0",
                "son_konum_zamani": "2026-10-13 25:00:00"},
               {"hatkodu": "15F", "guzergahkodu": "15F_G_D0", "son_konum_zamani": "2026-10-13 11:00:00"},
               {"kapino": "B3", "guzergahkodu": "15F_G_D0", "son_konum_zamani": "2026-10-13 11:00:00"},
               {"kapino": "B4", "hatkodu": "15F", "son_konum_zamani": "2026-10-13 11:00:00"},
               {"kapino": ["B5"], "hatkodu": "15F", "guzergahkodu": "15F_G_D0",
                "son_konum_zamani": "2026-10-13 11:00:00"},
               {"kapino": "B6", "hatkodu": "15F", "guzergahkodu": "15F_G_D0", "son_konum_zamani": None},
               None, "metin", ["liste"]]
        clean, mixed = self.path("clean.jsonl.gz"), self.path("mixed.jsonl.gz")
        _write_jsonl(clean, [good, good])
        _write_jsonl(mixed, [bad[:3] + good + bad[3:], good + bad])
        with self.assertNoLogs("matching.fleet"):
            want = load_truth(clean)
        with self.assertLogs("matching.fleet", "WARNING") as cm:
            got = load_truth(mixed)
        self.assertEqual(len(want), 2)
        self.assertEqual([{k: v for k, v in o.items() if k != "fetched"} for o in got],
                         [{k: v for k, v in o.items() if k != "fetched"} for o in want])
        self.assertEqual(len(cm.output), 1)
        self.assertIn(f"{2 * len(bad)} bozuk hat çağrısı kaydı atlandı", cm.output[0])

    def test_bad_record_does_not_hide_later_duplicate(self):
        """Bozuk kayıt görülenler kümesine girmez: aynı araç+zamanın sonraki sağlam kaydı alınır."""
        mixed = self.path("dup.jsonl.gz")
        _write_jsonl(mixed, [[{"kapino": "A1", "son_konum_zamani": "2026-10-13 11:59:00", "guzergahkodu": "x"}],
                             [{"kapino": "A1", "hatkodu": "15F", "guzergahkodu": "15F_G_D0",
                               "son_konum_zamani": "2026-10-13 11:59:00"}]])
        with self.assertLogs("matching.fleet", "WARNING"):
            got = load_truth(mixed)
        self.assertEqual([(o["kapino"], o["line"]) for o in got], [("A1", "15F")])


class ArchiveBadRecordTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, rows):
        p = os.path.join(self.tmp.name, name)
        with gzip.open(p, "wt", encoding="utf-8") as f:
            json.dump(rows, f)
        return p

    def test_blocks_skips_only_bad_records(self):
        good = _archive_good()
        clean = self.write("clean.json.gz", good)
        mixed = self.write("mixed.json.gz", BAD_BLOCKS[:5] + good + BAD_BLOCKS[5:])
        with self.assertNoLogs("live"):
            want = blocks(clean)
        with self.assertLogs("live", "WARNING") as cm:
            got = blocks(mixed)
        self.assertEqual(got, want)
        self.assertEqual(len(want), 2 * 23)
        self.assertEqual(len(cm.output), 1)  # dosya başına tek satır
        self.assertIn(f"{len(BAD_BLOCKS)} bozuk görev arşivi kaydı atlandı", cm.output[0])
        self.assertIn("mixed.json.gz", cm.output[0])

    def test_learn_skips_only_bad_records(self):
        good = _archive_good()
        clean = self.write("clean.json.gz", good)
        mixed = self.write("mixed.json.gz", BAD_LEARN[:5] + good + BAD_LEARN[5:])
        with self.assertNoLogs("live"):
            want = learn([clean])
        with self.assertLogs("live", "WARNING") as cm:
            got = learn([mixed])
        self.assertEqual(got, want)
        self.assertEqual(sorted(want[0]), ["15F", "500T"])
        self.assertEqual(len(cm.output), 1)
        self.assertIn(f"{len(BAD_LEARN)} bozuk görev arşivi kaydı atlandı", cm.output[0])

    def test_learn_one_line_per_file(self):
        good = _archive_good()
        files = [self.write(f"{i}.json.gz", BAD_LEARN + good) for i in range(2)]
        with self.assertLogs("live", "WARNING") as cm:
            out, _ = learn(files)
        self.assertEqual(len(cm.output), 2)
        self.assertEqual(sorted(out), ["15F", "500T"])

    def test_learn_non_str_line_tie_does_not_break_sort(self):
        """Aynı araçta planlı/başlama/bitiş eşit iki görev sıralamada hat koduyla karşılaştırılır; metin olmayan hat
        kodu (None) eskiden sort'ta TypeError ile bütün öğrenmeyi düşürürdü."""
        good = _archive_good()
        mixed = self.write("tie.json.gz", good + [_task(), _task(SHATKODU=None)])
        with self.assertLogs("live", "WARNING") as cm:
            out, _ = learn([mixed])
        self.assertEqual(sorted(out), ["15F", "500T"])
        self.assertIn("1 bozuk", cm.output[0])


# --- G7: kalan arşiv/filo okuyucuları -------------------------------------------------------------------------
TYPE_BAD = [None, "metin", 7, ["liste"]]  # kayıt sözlük değil
OVER = "/Date(" + "9" * 400 + ")/"  # float'a sığmaz (OverflowError)
FAR = "/Date(99999999999999999)/"  # float'a sığar, datetime'a sığmaz
DAY_S = 86400


def _good_on(shift_days=0):
    """_archive_good'un `shift_days` gün kaydırılmışı (aynı saatler)."""
    rows = []
    for r in _archive_good():
        r = dict(r)
        for k in ("DTPLANLANANBASLANGICZAMANI", "DTBASLAMAZAMANI", "DTBITISZAMANI"):
            if r.get(k):
                r[k] = _ms(int(r[k][6:-2]) / 1000 + shift_days * DAY_S)
        rows.append(r)
    return rows


# task_windows: kapı no, durum ve üç zaman alanı okunur (hat/güzergah okunmaz).
BAD_WINDOWS = TYPE_BAD + [
    _task(SKAPINUMARA=["K9"]),
    _task(DTPLANLANANBASLANGICZAMANI=1792058700000),
    _task(DTPLANLANANBASLANGICZAMANI=OVER),
    _task(DTBASLAMAZAMANI=1792058760000),
    _task(DTBITISZAMANI=OVER),
]


class RemainingReadersBadRecordTest(unittest.TestCase):
    """Her okuyucu: bozuk kayıtlar sağlamların arasına karışık; çıktı yalnız sağlamlarla üretilenle aynı, istisna
    yok, dosya başına (okuyucu başına) tek WARNING satırı, sayı doğru."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.clean = os.path.join(self.tmp.name, "clean")
        self.mixed = os.path.join(self.tmp.name, "mixed")
        os.makedirs(self.clean)
        os.makedirs(self.mixed)

    def write(self, ymd, good, bad, dirs=None):
        """Aynı gün: clean/ altında yalnız sağlamlar, mixed/ altında bozuklar araya karışık."""
        for d, rows in ((self.clean, good), (self.mixed, bad[:3] + good[:5] + bad[3:] + good[5:])):
            with gzip.open(os.path.join(d, ymd + ".json.gz"), "wt", encoding="utf-8") as f:
                json.dump(rows, f)

    def compare(self, fn, n_bad, lines=1):
        """fn(dizin) → çıktı; temiz dizinde log yok, karışıkta `lines` satır ve aynı çıktı."""
        with self.assertNoLogs(level="WARNING"):
            want = fn(self.clean)
        with self.assertLogs(level="WARNING") as cm:
            got = fn(self.mixed)
        self.assertEqual(got, want)
        self.assertEqual(len(cm.output), lines, cm.output)
        self.assertIn(f": {n_bad} bozuk", cm.output[0])
        return want

    def path(self, d, ymd="20261013"):
        return os.path.join(d, ymd + ".json.gz")

    def test_task_windows(self):
        from matching.history import load_archive_day, task_windows
        self.write("20261013", _archive_good(), BAD_WINDOWS)
        want = self.compare(lambda d: task_windows(load_archive_day(self.path(d)), self.path(d)), len(BAD_WINDOWS))
        self.assertEqual(len(want), 48)

    def test_run_day(self):
        from matching.history import load_archive_day
        from matching.routes import Route
        from passing.compute import run_day
        route = Route("R_G_D0", "R", "GİDİŞ", "R", [(x, 0.0) for x in range(0, 3001, 100)])
        stops = {"R_G_D0": {"stops": [("A", "A", 250.0, 0), ("B", "B", 1000.0, 0), ("C", "C", 1750.0, 0)]}}
        tracks = {k: [(T0 + 300 + i * 60, i * 250.0 + j, 0.0) for i in range(12)] for j, k in enumerate(("K1", "K2"))}
        good = [_task(SKAPINUMARA=k, SGUZERGAHKODU="R_G_D0", SHATKODU="R") for k in ("K1", "K2")]
        good.append(_task(SKAPINUMARA="K3", SGUZERGAHKODU="YOK_G_D0"))  # durak dizisi yok
        bad = BAD_WINDOWS + [
            _task(SKAPINUMARA="K1", SGUZERGAHKODU=["R_G_D0"], SHATKODU="R",
                  DTPLANLANANBASLANGICZAMANI=_ms(T0 + 4000), DTBASLAMAZAMANI=_ms(T0 + 4000),
                  DTBITISZAMANI=_ms(T0 + 5000)),  # güzergah kodu anahtar olamaz
            _task(SKAPINUMARA="K2", SGUZERGAHKODU="R_G_D0", SHATKODU=KeyError,
                  DTPLANLANANBASLANGICZAMANI=_ms(T0 + 4000), DTBASLAMAZAMANI=_ms(T0 + 4000),
                  DTBITISZAMANI=_ms(T0 + 5000)),  # hat kodu yok
        ]
        self.write("20261013", good, bad)

        def run(d):
            rows, c = run_day(load_archive_day(self.path(d)), tracks, {"R_G_D0": route}, stops)
            c = dict(c)
            if d == self.mixed:
                self.assertEqual(c.pop("bozuk kayıt"), len(bad))
                self.assertEqual(c.pop("görev"), 3 + sum(isinstance(r, dict) for r in bad))
            else:
                self.assertEqual(c.pop("görev"), 3)
            return rows, c
        rows, c = self.compare(run, len(bad), lines=2)  # küçük girdide bozuklar adayların yarısından çok: ERROR da
        self.assertEqual(len(rows), 6)  # iki görev × üç durak
        self.assertEqual(c["durak dizisi yok"], 1)

    def test_vehicle_history_and_garage_pools(self):
        from matching.history import garage_pools, vehicle_history
        common = TYPE_BAD + [_task(SKAPINUMARA=KeyError), _task(SKAPINUMARA=["K9"])]
        for key in ("SHATKODU", "SGUZERGAHKODU"):  # yalnız istenen alan okunur
            bad = common + [_task(**{key: ["15F"]}), _task(**{key: {"x": 1}})]
            self.write("20261013", _archive_good(), bad)
            want = self.compare(lambda d: vehicle_history(d, "2026-10-14", 1, key=key), len(bad))
            self.assertEqual(sorted(want), ["K1", "K2", "K3"])
        garage_of = {"K1": "G1", "K2": "G2", "K9": "G9"}
        bad = TYPE_BAD + [_task(SKAPINUMARA=["K9"]), _task(SHATKODU=KeyError), _task(SHATKODU=["15F"])]
        self.write("20261013", _archive_good(), bad)
        want = self.compare(lambda d: garage_pools(d, "2026-10-14", garage_of, 1), len(bad))
        self.assertEqual(want, {"G1": {"15F"}, "G2": {"500T"}})

    def test_active_lines(self):
        from matching.history import active_lines
        bad = TYPE_BAD + [_task(SHATKODU=KeyError), _task(SHATKODU=["15F"])]
        self.write("20261013", _archive_good(), bad)
        self.assertEqual(self.compare(lambda d: active_lines(self.path(d)), len(bad)), {"15F", "500T"})

    def test_depgbm_tasks_and_hold_rates(self):
        from datetime import date
        from eta import depgbm
        from live.departures import hold_rates
        bad = TYPE_BAD + [
            _task(DTPLANLANANBASLANGICZAMANI=1792058700000), _task(DTPLANLANANBASLANGICZAMANI=OVER),
            _task(DTPLANLANANBASLANGICZAMANI=FAR, DTBASLAMAZAMANI=FAR),  # takvime sığmaz (saat hesabı düşerdi)
            _task(SGUZERGAHKODU=KeyError), _task(SGUZERGAHKODU=12), _task(SKAPINUMARA=KeyError)]
        self.write("20261014", _good_on(1), bad)
        self.write("20261013", _archive_good(), [])
        depgbm._CACHE.clear()
        want = self.compare(lambda d: depgbm._tasks(self.path(d, "20261014")), len(bad))
        self.assertEqual(len(want), 48)
        depgbm._CACHE.clear()
        self.compare(lambda d: hold_rates([d], date(2026, 10, 15), days=1), len(bad))
        depgbm._CACHE.clear()

    def test_load_garages_and_operators(self):
        from matching.fleet import load_garages
        from matching.patterns import operators
        good = [{"KapiNo": "A1", "Garaj": "G1", "Operator": "İETT"}, {"KapiNo": "A2", "Garaj": "G2"},
                {"KapiNo": "A3", "Garaj": None}]
        bad = [None, "metin", 7, {"KapiNo": ["L1"], "Garaj": "G9", "Operator": "x"}]
        for d, payload in ((self.clean, good), (self.mixed, bad[:2] + good + bad[2:])):
            with gzip.open(os.path.join(d, "f.jsonl.gz"), "wt", encoding="utf-8") as f:
                f.write(json.dumps({"fetched_at_utc": FETCHED[0], "ok": True, "payload": payload}) + "\n")
        fp = lambda d: os.path.join(d, "f.jsonl.gz")  # noqa: E731
        self.assertEqual(self.compare(lambda d: load_garages(fp(d)), len(bad)), {"A1": "G1", "A2": "G2"})
        self.assertEqual(self.compare(lambda d: operators(fp(d)), len(bad)), {"A1": "İETT", "A2": "", "A3": ""})

    def test_load_garages_partial_first_line(self):
        from matching.fleet import load_garages
        p = os.path.join(self.mixed, "half.jsonl.gz")
        with gzip.open(p, "wt", encoding="utf-8") as f:
            f.write('{"fetched_at_utc": "2026-10-13T09:00:00+00:00", "ok": tr')
        self.assertEqual(load_garages(p), {})

    def test_patterns_main_lines(self):
        from matching.patterns import main_lines
        bad = TYPE_BAD + [_task(SHATKODU=KeyError), _task(SKAPINUMARA=["K9"]), _task(SHATKODU=["15F"])]
        self.write("20261013", _archive_good(), bad)
        want = self.compare(lambda d: {k: dict(v) for k, v in main_lines(d, ["20261013"]).items()}, len(bad))
        self.assertEqual(want, {"K1": {"20261013": "15F"}, "K2": {"20261013": "500T"}, "K3": {"20261013": "15F"}})

    def test_departure_schedule(self):
        from matching.departure import Schedule
        bad = TYPE_BAD + [_task(DTPLANLANANBASLANGICZAMANI=1792058700000), _task(DTPLANLANANBASLANGICZAMANI=OVER),
                          _task(DTPLANLANANBASLANGICZAMANI=FAR), _task(SGUZERGAHKODU=["15F_G_D0"])]
        self.write("20261013", _archive_good(), bad)
        want = self.compare(lambda d: Schedule([d], "2026-10-14", days=1).slots, len(bad))
        self.assertEqual(sorted(want), ["15F_G_D0", "500T_G_D0"])

    def test_evaluate_archive_load_tasks(self):
        from matching.evaluate_archive import load_tasks
        bad = BAD_WINDOWS + [_task(SHATKODU=KeyError), _task(SHATKODU=["15F"])]  # None hat eskisi gibi geçerli
        self.write("20261013", _archive_good(), bad)
        want = self.compare(lambda d: dict(load_tasks(self.path(d))), len(bad))
        self.assertEqual(sorted(want), ["K1", "K2"])

    def test_priors_build(self):
        from eta.priors import build
        bad = TYPE_BAD + [_task(DTBASLAMAZAMANI=1792058760000), _task(DTPLANLANANBASLANGICZAMANI=OVER),
                          _task(DTPLANLANANBASLANGICZAMANI=FAR), _task(SGUZERGAHKODU=["15F_G_D0"])]
        good = [r for i in range(4) for r in _good_on(-7 * i)]  # 4 salı: saat başına 8 gözlem
        self.write("20261013", good, bad)
        want = self.compare(lambda d: build(d), len(bad))
        self.assertTrue(want["delay"])

    def test_evaluate_schedule_tasks(self):
        from eta.evaluate_schedule import tasks
        bad = TYPE_BAD + [_task(DTPLANLANANBASLANGICZAMANI=1792058700000), _task(DTPLANLANANBASLANGICZAMANI=FAR),
                          _task(DTBASLAMAZAMANI=OVER), _task(SGUZERGAHKODU=KeyError)]
        good = [dict(r, NARSIVGOREVID=i) for i, r in enumerate(_archive_good())]
        self.write("20261013", good, bad)
        self.assertEqual(len(self.compare(lambda d: tasks(self.path(d)), len(bad))), 48)

    def test_selfcheck_day_tasks(self):
        from live.selfcheck import day_tasks
        open_ = dict(DTBITISZAMANI=None)
        good = _archive_good() + [_task(SKAPINUMARA="K5", **open_)]
        bad_open = [_task(SKAPINUMARA=KeyError, **open_), _task(SKAPINUMARA=["K9"], **open_),
                    _task(SGUZERGAHKODU=KeyError, **open_), _task(DTBITISZAMANI=7)]
        bad = BAD_WINDOWS + bad_open
        self.write("20261013", good, bad)

        def run(d):
            tasks, opens = day_tasks([d], "2026-10-13")
            return dict(tasks), dict(opens)
        # Aynı dosya iki okuyucudan geçer: arşiv görevleri (task_windows) ve bitişsiz görevler; birer satır.
        with self.assertNoLogs(level="WARNING"):
            want = run(self.clean)
        with self.assertLogs(level="WARNING") as cm:
            got = run(self.mixed)
        self.assertEqual(got, want)
        self.assertEqual(len(cm.output), 2, cm.output)
        # task_windows (güzergah pencereden önce denetlenir): BAD_WINDOWS + liste kapı no + güzergahı eksik + bitişi
        # metin değil (kapı nosu eksik görev pencere adayı değil, sessizce atlanır).
        self.assertIn(f": {len(BAD_WINDOWS) + 3} bozuk", cm.output[0])
        # bitişsizler: sözlük olmayanlar + taşan bitiş + bad_open (bitişi olan diğer bozuklar bu yola girmez).
        self.assertIn(f": {len(TYPE_BAD) + 1 + len(bad_open)} bozuk", cm.output[1])
        self.assertEqual(sorted(want[1]), ["K5"])

    def test_replay_archive_tasks_and_actual_departures(self):
        from live.replay import actual_departures, archive_tasks
        bad = BAD_WINDOWS + [_task(SGUZERGAHKODU=KeyError), _task(SGUZERGAHKODU=12)]
        self.write("20261013", _archive_good(), bad)
        self.assertEqual(sorted(self.compare(lambda d: dict(archive_tasks(self.path(d))), len(bad))), ["K1", "K2"])
        bad = TYPE_BAD + [_task(DTBASLAMAZAMANI=1792058760000), _task(DTPLANLANANBASLANGICZAMANI=OVER),
                          _task(SGUZERGAHKODU=KeyError), _task(SGUZERGAHKODU=12)]
        self.write("20261013", _archive_good(), bad)
        want = self.compare(lambda d: dict(actual_departures(self.path(d))), len(bad))
        self.assertEqual(sorted(want), [("15F", "G"), ("500T", "G")])


class EmptyVehicleBlockTest(unittest.TestCase):
    """Kapı nosu boş (None/"") görevler blok kurarken ve öğrenirken atlanır: birbirine bağlanmaz, gerçek bağı ezmez."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, rows):
        p = os.path.join(self.tmp.name, name)
        with gzip.open(p, "wt", encoding="utf-8") as f:
            json.dump(rows, f)
        return p

    def empty_tasks(self):
        # İlki K1'in ilk göreviyle aynı (güzergah, planlı): eski kodda None "aracının" sıradaki görevi bu anahtarın
        # gerçek bağını ezerdi. Diğerleri birbirine bağlanırdı (farklı hat).
        return [_task(SKAPINUMARA=None, SGUZERGAHKODU="15F_G_D0", DTPLANLANANBASLANGICZAMANI=_ms(T0),
                      DTBASLAMAZAMANI=_ms(T0 + 60), DTBITISZAMANI=_ms(T0 + 900)),
                _task(SKAPINUMARA=None, SHATKODU="34Z", SGUZERGAHKODU="34Z_G_D0",
                      DTPLANLANANBASLANGICZAMANI=_ms(T0 + 600), DTBASLAMAZAMANI=_ms(T0 + 650),
                      DTBITISZAMANI=_ms(T0 + 2000)),
                _task(SKAPINUMARA="", SHATKODU="34Z", SGUZERGAHKODU="34Z_D_D0",
                      DTPLANLANANBASLANGICZAMANI=_ms(T0 + 2400), DTBASLAMAZAMANI=_ms(T0 + 2460),
                      DTBITISZAMANI=_ms(T0 + 3600))]

    def test_blocks_ignore_empty_vehicle(self):
        good = _archive_good()
        want = blocks(self.write("good.json.gz", good))
        got = blocks(self.write("mixed.json.gz", good[:10] + self.empty_tasks() + good[10:]))
        self.assertEqual(got, want)  # dolu kapı nolu blokları aynı; gerçek bağ ezilmedi
        self.assertEqual(got[("15F_G_D0", "13:00")], ("15F_G_D0", "13:30"))  # T0 İstanbul 13:00
        self.assertFalse({k for k in got if k[0].startswith("34Z")})  # boş kapı nolar birbirine bağlanmadı

    def test_learn_ignores_empty_vehicle(self):
        good = _archive_good()
        want = learn([self.write("good.json.gz", good)])
        got = learn([self.write("mixed.json.gz", good + self.empty_tasks())])
        self.assertEqual(got, want)


def _between(bad_fields):
    """K1: T0'da başlayan bitişsiz görev A, T0+3600'de sağlam görev B; aralarına (T0+600) bozuk kayıt."""
    a = _task(SKAPINUMARA="K1", SHATKODU="R", SGUZERGAHKODU="R_G_D0", DTPLANLANANBASLANGICZAMANI=_ms(T0),
              DTBASLAMAZAMANI=_ms(T0), DTBITISZAMANI=None, NARSIVGOREVID=1)
    b = _task(SKAPINUMARA="K1", SHATKODU="R", SGUZERGAHKODU="R_G_D0", DTPLANLANANBASLANGICZAMANI=_ms(T0 + 3600),
              DTBASLAMAZAMANI=_ms(T0 + 3600), DTBITISZAMANI=_ms(T0 + 5000), NARSIVGOREVID=2)
    bad = _task(SKAPINUMARA="K1", SHATKODU="R", SGUZERGAHKODU="R_G_D0", DTPLANLANANBASLANGICZAMANI=_ms(T0 + 600),
                DTBASLAMAZAMANI=_ms(T0 + 600), DTBITISZAMANI=_ms(T0 + 900), NARSIVGOREVID=3)
    bad.update(bad_fields)
    return [a, b], [a, {k: v for k, v in bad.items() if v is not KeyError}, b]


class RoundOneTest(unittest.TestCase):
    """İnceleme G7 (düzeltme turu 1) senaryoları."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    def write(self, name, rows):
        p = os.path.join(self.tmp.name, name)
        with gzip.open(p, "wt", encoding="utf-8") as f:
            json.dump(rows, f)
        return p

    # 1. Bozuk kayıt komşu sağlam görevin bitişini değiştirmez (alan denetimi pencere kurulmadan önce).
    def test_bad_record_between_tasks_does_not_end_previous_window(self):
        from live.replay import archive_tasks
        from matching.evaluate_archive import load_tasks
        cases = [(archive_tasks, {"SGUZERGAHKODU": KeyError}), (archive_tasks, {"SGUZERGAHKODU": ["R_G_D0"]}),
                 (load_tasks, {"SHATKODU": KeyError}), (load_tasks, {"SHATKODU": ["R"]})]
        for fn, fields in cases:
            with self.subTest(fn=fn.__name__, fields=fields):
                good, mixed = _between(fields)
                want = fn(self.write("good.json.gz", good))
                with self.assertLogs(level="WARNING"):
                    got = fn(self.write("mixed.json.gz", mixed))
                self.assertEqual(got, want)
                self.assertEqual(got["K1"][0][1], T0 + 3600)  # A'nın bitişi B'nin başlangıcı, bozuk kaydınki değil

    def test_run_day_bad_record_between_tasks(self):
        from matching.routes import Route
        from passing.compute import run_day
        route = Route("R_G_D0", "R", "GİDİŞ", "R", [(x, 0.0) for x in range(0, 3001, 100)])
        stops = {"R_G_D0": {"stops": [("A", "A", 250.0, 0), ("B", "B", 1000.0, 0), ("C", "C", 1750.0, 0)]}}
        tracks = {"K1": [(T0 + i * 60, i * 60.0, 0.0) for i in range(51)]}  # 1 m/sn; C'ye T0+1750'de varır
        for fields in ({"SGUZERGAHKODU": ["R_G_D0"]}, {"SHATKODU": KeyError}, {"SHATKODU": 5}):
            with self.subTest(fields=fields):
                good, mixed = _between(fields)
                want, _ = run_day(good, tracks, {"R_G_D0": route}, stops)
                with self.assertLogs("passing.compute", "WARNING"):
                    got, c = run_day(mixed, tracks, {"R_G_D0": route}, stops)
                self.assertEqual(got, want)
                self.assertEqual([r[5] for r in got], ["A", "B", "C"])  # A görevi bütün durakları geçti
                self.assertEqual(c["bozuk kayıt"], 1)

    def test_run_day_routeless_task_still_bounds_window(self):
        """Güzergahı boş (None) görev geçerli: eskisi gibi komşu görevin bitişine sınır olur, bozuk sayılmaz."""
        from passing.compute import run_day
        good, mixed = _between({"SGUZERGAHKODU": None})
        with self.assertNoLogs(level="WARNING"):
            _, c = run_day(mixed, {}, {}, {})
        self.assertNotIn("bozuk kayıt", c)
        self.assertEqual(c["durak dizisi yok"], 3)

    # 2. Bitişsiz görevde liste güzergah opens'e girmez; current_task sıralaması düşmez.
    def test_selfcheck_open_task_bad_route(self):
        from live.selfcheck import current_task, day_tasks
        d = os.path.join(self.tmp.name, "arch")
        os.makedirs(d)
        good = _task(SKAPINUMARA="K5", DTBITISZAMANI=None)
        rows = [good, dict(good, SGUZERGAHKODU=["bad"]), dict(good, SGUZERGAHKODU={"x": 1})]
        with gzip.open(os.path.join(d, "20261015.json.gz"), "wt", encoding="utf-8") as f:
            json.dump(rows, f)
        with self.assertLogs("live", "WARNING"):
            tasks, opens = day_tasks([d], "2026-10-15")
        self.assertEqual(opens["K5"], [(T0 + 360, "15F_G_D0", T0 + 300)])
        self.assertEqual(current_task(tasks, opens, "K5", T0 + 600), (T0 + 360, None, "15F_G_D0", T0 + 300))

    # 3. priors: bozuk hat line_of'u ezmez; iki gün tipiyle oran hesabı düşmez.
    def test_priors_bad_line_two_day_types(self):
        from eta.priors import build
        good = []
        for w in range(4):
            good += _good_on(7 * w)  # perşembe (hafta içi)
            good += _good_on(7 * w + 2)  # cumartesi
        bad = [_task(SHATKODU=["broken"]), _task(SHATKODU=5), _task(SHATKODU={"x": 1}),
               _task(SGUZERGAHKODU=7)]
        clean, mixed = os.path.join(self.tmp.name, "c"), os.path.join(self.tmp.name, "m")
        for d, rows in ((clean, good), (mixed, good[:100] + bad + good[100:] + bad)):
            os.makedirs(d)
            with gzip.open(os.path.join(d, "20261013.json.gz"), "wt", encoding="utf-8") as f:
                json.dump(rows, f)
        with self.assertNoLogs(level="WARNING"):
            want = build(clean)
        with self.assertLogs("eta.priors", "WARNING") as cm:
            got = build(mixed)
        self.assertEqual(got, want)
        self.assertTrue(want["ratio"])  # hafta sonu / hafta içi hat oranı gerçekten hesaplandı
        self.assertIn(f": {2 * len(bad)} bozuk", cm.output[0])

    # 4. Dolu girdinin tamamı kullanılamıyorsa açık hata; gerçekten boş girdi eski davranış.
    @staticmethod
    def renamed():
        """Şema değişmiş arşiv: zaman alanlarının adı değişti."""
        rows = []
        for r in _archive_good():
            rows.append({("YENI_" + k if k.startswith("DT") else k): v for k, v in r.items()})
        return rows

    def test_run_day_unusable_input_raises(self):
        from matching.badrec import UnusableInput
        from passing.compute import run_day
        for rows in (self.renamed(), TYPE_BAD * 5):
            with self.subTest(n=len(rows)):
                with self.assertLogs("passing.compute", "ERROR") as cm, self.assertRaises(UnusableInput):
                    run_day(rows, {}, {}, {})
                self.assertIn("hiçbiri kullanılabildi", "\n".join(cm.output))
        with self.assertNoLogs(level="WARNING"):
            self.assertEqual(run_day([], {}, {}, {})[0], [])  # gerçekten boş: eski davranış

    def test_mostly_bad_input_logs_error(self):
        from matching.history import task_windows
        good = _archive_good()[:10]
        with self.assertLogs("matching.history", "ERROR") as cm:
            out = task_windows(good + self.renamed()[:30], "x")
        self.assertEqual(len(out), 10)
        self.assertIn("40 aday görev arşivi kaydının yalnız 10 tanesi", cm.output[-1])

    def test_passing_run_does_not_publish_unusable_day(self):
        import sys
        from unittest import mock
        import passing.__main__ as pm
        out = os.path.join(self.tmp.name, "out")

        def run(rows):
            argv = ["passing", "run", "--date", "2026-10-15", "--out", out, "--raw", self.tmp.name,
                    "--cache", self.tmp.name]
            with mock.patch.object(pm, "load_routes", return_value=mock.Mock(routes=[])), \
                    mock.patch.object(pm, "build", return_value={}), \
                    mock.patch.object(pm, "load_tracks", return_value={}), \
                    mock.patch.object(pm, "load_archive_day", return_value=rows), \
                    mock.patch.object(pm, "archive_path", return_value="x"), \
                    mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
                pm.main()

        with self.assertLogs("passing.compute", "ERROR"), self.assertRaises(SystemExit) as cm:
            run(self.renamed())
        self.assertNotEqual(cm.exception.code, 0)
        self.assertNotIn(cm.exception.code, (None, 0))
        self.assertFalse(os.path.exists(out) and os.listdir(out))  # ne çıktı ne .tmp
        run([])  # gerçekten boş gün: eskisi gibi başlıklı dosya
        self.assertEqual(os.listdir(out), ["2026-10-15.csv.gz"])

    def test_schedule_and_other_readers_log_error_on_unusable_file(self):
        from eta.depgbm import _CACHE, _tasks
        from eta.evaluate_schedule import tasks
        from live.replay import actual_departures
        from matching.departure import Schedule
        from matching.history import active_lines, vehicle_history
        d = os.path.join(self.tmp.name, "arch")
        os.makedirs(d)
        renamed = [{("X_" + k if k in ("DTPLANLANANBASLANGICZAMANI", "DTBASLAMAZAMANI", "SHATKODU") else k): v
                    for k, v in r.items()} for r in _archive_good()]
        p = os.path.join(d, "20261013.json.gz")
        with gzip.open(p, "wt", encoding="utf-8") as f:
            json.dump(renamed, f)
        _CACHE.clear()
        for name, fn in (("Schedule", lambda: Schedule([d], "2026-10-14", days=1).slots),
                         ("_tasks", lambda: _tasks(p)), ("tasks", lambda: tasks(p)),
                         ("actual_departures", lambda: actual_departures(p)),
                         ("vehicle_history", lambda: vehicle_history(d, "2026-10-14", 1)),
                         ("active_lines", lambda: active_lines(p))):
            with self.subTest(name), self.assertLogs(level="ERROR") as cm:
                self.assertFalse(fn())
                self.assertIn("hiçbiri kullanılabildi", "\n".join(cm.output))
        _CACHE.clear()


def _passing_main(tmp, rows):
    """passing run'ı (yükleyiciler mock) verilen arşiv kayıtlarıyla çalıştırır; çıktı dizini döner."""
    import sys
    from unittest import mock
    import passing.__main__ as pm
    out = os.path.join(tmp, "out")
    argv = ["passing", "run", "--date", "2026-10-15", "--out", out, "--raw", tmp, "--cache", tmp]
    with mock.patch.object(pm, "load_routes", return_value=mock.Mock(routes=[])), \
            mock.patch.object(pm, "build", return_value={}), \
            mock.patch.object(pm, "load_tracks", return_value={}), \
            mock.patch.object(pm, "load_archive_day", return_value=rows), \
            mock.patch.object(pm, "archive_path", return_value="x"), \
            mock.patch.object(sys, "argv", argv), mock.patch("builtins.print"):
        pm.main()
    return out


class RoundTwoTest(unittest.TestCase):
    """İnceleme G7 tur 2: süresi geçersiz pencereler ve eksik güzergah alanı kullanılabilirlik denetimine girer."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)

    @staticmethod
    def zero(k, i, dur=0):
        t = T0 + i * 3600
        return _task(SKAPINUMARA=k, DTPLANLANANBASLANGICZAMANI=_ms(t), DTBASLAMAZAMANI=_ms(t),
                     DTBITISZAMANI=_ms(t + dur))

    def assert_not_published(self, rows):
        with self.assertLogs("passing.compute", "ERROR"), self.assertRaises(SystemExit) as cm:
            _passing_main(self.tmp.name, rows)
        self.assertNotIn(cm.exception.code, (None, 0))
        out = os.path.join(self.tmp.name, "out")
        self.assertFalse(os.path.exists(out) and os.listdir(out))

    # 1. Süresi geçersiz (0) pencereler kullanılabilir sayılmaz.
    def test_three_of_four_zero_duration_logs_error(self):
        from matching.history import task_windows
        rows = [self.zero("K1", 0, 1800)] + [self.zero(k, 1) for k in ("K2", "K3", "K4")]
        with self.assertLogs("matching.history", "ERROR") as cm:
            out = task_windows(rows, "x")
        self.assertEqual(len(out), 1)
        self.assertIn("4 aday görev arşivi kaydının yalnız 1 tanesi", cm.output[-1])

    def test_all_zero_duration_day_not_published(self):
        self.assert_not_published([self.zero(k, i) for i, k in enumerate(("K1", "K2", "K3", "K4"))])

    def test_open_last_tasks_are_not_candidates(self):
        """Aracın bitişsiz son görevi beklenen durum (gün sonu): yanlış alarm yok."""
        from matching.history import task_windows
        rows = [self.zero("K1", 0, 1800), self.zero("K1", 1, 1800)]
        rows += [_task(SKAPINUMARA=k, DTBITISZAMANI=None) for k in ("K2", "K3", "K4", "K5")]
        with self.assertNoLogs(level="WARNING"):
            self.assertEqual(len(task_windows(rows, "x")), 2)

    # 2. Güzergah alanının kendisi yoksa bozuk (şema değişti); açıkça None olan geçerli.
    def test_renamed_route_field_day_not_published(self):
        rows = [{("YENI_GUZERGAH" if k == "SGUZERGAHKODU" else k): v for k, v in r.items()}
                for r in _archive_good()]
        self.assert_not_published(rows)

    def test_none_route_task_keeps_old_behavior(self):
        from passing.compute import run_day
        rows = [dict(r, SGUZERGAHKODU=None) for r in _archive_good()]
        with self.assertNoLogs(level="WARNING"):
            got, c = run_day(rows, {}, {}, {})
        self.assertEqual(got, [])
        self.assertEqual(c["durak dizisi yok"], 48)
        self.assertNotIn("bozuk kayıt", c)
        _passing_main(self.tmp.name, rows)  # eski davranış: başlıklı dosya yayımlanır
        self.assertEqual(os.listdir(os.path.join(self.tmp.name, "out")), ["2026-10-15.csv.gz"])

if __name__ == "__main__":
    unittest.main()
