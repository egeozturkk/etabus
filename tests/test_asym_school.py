"""Kaçırtma tablosunun okul günü / okul tatili gün seçimi (eta.asym.select_days, eta build-asym --target-day) ve
gece işinin bunu kullanması (E1). Ağ, VM, gerçek veri yok; takvim olarak depodaki ref/takvim.csv ya da sentetik."""
import contextlib
import csv
import gzip
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

from eta import asym
from eta import priors

from tests.test_nightly import Base as NightBase, TODAY, make_data, nightly, opt

D = date.fromisoformat
CAL = asym.school_calendar()  # depodaki ref/takvim.csv
PAS_FIELDS = ["task", "line", "route", "vehicle", "seq", "stop", "m", "t", "gap"]
PRED_FIELDS = ["now", "vehicle", "line", "route", "stop", "t", "published", "t_raw"]


def write_calendar(path, rows):
    with open(path, "w", newline="", encoding="utf-8") as f:
        w = csv.writer(f)
        w.writerow(["baslangic", "bitis", "tur", "ad", "dogrulama"])
        w.writerows(rows)


class Calendar(unittest.TestCase):
    def test_2026_27_school_year(self):
        self.assertIsNotNone(CAL)
        for d in ("2026-11-16", "2026-11-18", "2026-11-20", "2027-01-25", "2027-02-05", "2027-03-08", "2027-03-12",
                  "2026-10-29", "2027-01-01"):  # ara/yarıyıl tatili, hafta içi resmî tatil
            self.assertEqual(asym.day_kind(D(d), CAL), "tatil", d)
        for d in ("2026-11-13", "2026-11-23", "2027-02-08", "2027-03-15", "2026-10-28"):  # arife okul günü
            self.assertEqual(asym.day_kind(D(d), CAL), "okul", d)
        for d in ("2026-11-21", "2026-11-22", "2027-01-30"):  # hafta sonu ayrımın dışında (tatil içinde de)
            self.assertEqual(asym.day_kind(D(d), CAL), "hafta_sonu", d)
        self.assertEqual(asym.day_kind(D("2026-07-06"), CAL), "tatil")  # iki okul dönemi arası hafta içi (yaz)
        # son tanımlı dönemin (2027-06-30) sonrası ve ilk dönemden önce: kapsam dışı, tatil/okul sayılmaz
        for d in ("2027-07-05", "2023-09-08"):
            self.assertEqual(asym.day_kind(D(d), CAL), "bilinmiyor", d)
        self.assertEqual((CAL["status"], CAL["start"], CAL["end"]), ("ok", D("2023-09-11"), D("2027-06-30")))
        self.assertEqual(CAL["rejected"], [])

    def test_existing_readers_unchanged(self):
        """Yeni satırlar ara/yarıyıl tatili: Pazar sayılan resmî tatil/dinî bayram kümesi (eta.priors) değişmez."""
        hol = priors.holidays(asym.CALENDAR)
        self.assertNotIn(D("2026-11-16"), hol)
        self.assertNotIn(D("2027-01-25"), hol)
        self.assertIn(D("2026-10-29"), hol)
        with open(asym.CALENDAR, encoding="utf-8") as f:
            self.assertEqual(f.readline().strip(), "baslangic,bitis,tur,ad,dogrulama")
            rows = list(csv.reader(f))
        self.assertTrue(all(len(r) == 5 for r in rows))
        self.assertIn(["2026-11-16", "2026-11-20", "ara_tatil", "1. dönem ara tatili", "MEB 2026-2027 çalışma takvimi"],
                      rows)

    def test_missing_or_bad_calendar(self):
        """Takvim yok, bozuk ya da okul dönemi yok: hafta içi gün türü bilinmiyor (tatil/okul sayılmaz), hafta sonu
        yine hafta sonu."""
        with tempfile.TemporaryDirectory() as d:
            cal = asym.school_calendar(os.path.join(d, "yok.csv"))
            self.assertEqual(cal["status"], "unknown")
            self.assertIn("okunamadı", cal["reason"])
            self.assertEqual(asym.day_kind(D("2026-11-16"), cal), "bilinmiyor")
            self.assertEqual(asym.day_kind(D("2026-11-16"), None), "bilinmiyor")
            self.assertEqual(asym.day_kind(D("2026-11-21"), cal), "hafta_sonu")
            p = os.path.join(d, "t.csv")
            write_calendar(p, [["2026-11-17", "2026-11-17", "ara_tatil", "", ""]])  # okul dönemi satırı yok
            cal = asym.school_calendar(p)
            self.assertEqual((cal["status"], asym.day_kind(D("2026-11-18"), cal)), ("unknown", "bilinmiyor"))
            self.assertIn("okul dönemi", cal["reason"])

    def test_bad_header(self):
        """İnceleme bulgusu: `tur` başlığı bozuk. Önceki kod bütün satırları sessizce atlıyor, calendar=true ve kural okul
        üretiyordu."""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.csv")
            with open(p, "w", encoding="utf-8") as f:
                f.write("baslangic,bitis,tür,ad,dogrulama\n2026-09-14,2027-06-30,okul_donemi,,\n"
                        "2026-11-16,2026-11-20,ara_tatil,,\n")
            with self.assertLogs("eta.asym", "WARNING") as cm:
                cal = asym.school_calendar(p)
            self.assertEqual(cal["status"], "invalid")
            self.assertIn("tur", cal["reason"])
            self.assertTrue(any("başlık" in x for x in cm.output), cm.output)
            for x in ("2026-11-18", "2026-11-23"):
                self.assertEqual(asym.day_kind(D(x), cal), "bilinmiyor")
            _, m = asym.select_days(counts(NOV), D("2026-11-23"), cal)
            self.assertEqual((m["calendar"], m["rule"], m["target_kind"], m["excluded"]),
                             ("invalid", "hepsi (takvim)", "bilinmiyor", []))
            self.assertIn("tur", m["calendar_note"])
            self.assertEqual(m["used"], NOV)

    def test_bad_row_in_term(self):
        """İnceleme bulgusu: okul dönemi satırı geçerli, ara tatilin tarihi bozuk. Önceki kod tatili sessizce atlıyor, 18 Kasım'ı
        okul günü sayıyordu. Ayrıca bitişi başlangıçtan önce olan ve türü bilinmeyen satır."""
        bad_rows = (["2026-11-16", "2026-11-2O", "ara_tatil", "", ""],   # harf O
                    ["2026-11-20", "2026-11-16", "ara_tatil", "", ""],   # bitiş < başlangıç
                    ["2026-11-16", "2026-11-20", "ara_tatl", "", ""],    # bilinmeyen tür
                    ["2026-11-16", "", "ara_tatil", "", ""],             # eksik alan
                    ["2026-11-16"])                                       # kısa satır
        for bad in bad_rows:
            with tempfile.TemporaryDirectory() as d, self.subTest(bad=bad):
                p = os.path.join(d, "t.csv")
                write_calendar(p, [["2026-09-14", "2027-06-30", "okul_donemi", "", ""], bad])
                with self.assertLogs("eta.asym", "WARNING") as cm:
                    cal = asym.school_calendar(p)
                self.assertEqual(cal["status"], "invalid")
                self.assertEqual(len(cal["rejected"]), 1)
                self.assertTrue(any("satır 3" in x for x in cm.output), cm.output)  # başlık 1, dönem 2
                self.assertEqual(asym.day_kind(D("2026-11-18"), cal), "bilinmiyor")
                _, m = asym.select_days(counts(NOV + ["2026-11-18"]), D("2026-11-19"), cal)
                self.assertEqual((m["calendar"], m["rule"], m["excluded"]), ("invalid", "hepsi (takvim)", []))
                self.assertIn("satır 3", m["calendar_note"])

    def check_invalid(self, text, why):
        """Takvim metni yapısal olarak bozuk: invalid, 20 Kasım bilinmiyor, seçim bütün günler."""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.csv")
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write(text)
            with self.assertLogs("eta.asym", "WARNING") as cm:
                cal = asym.school_calendar(p)
            self.assertEqual(cal["status"], "invalid", cal)
            self.assertIn(why, cal["reason"])
            self.assertTrue(any(why in x for x in cm.output), cm.output)
            self.assertEqual(asym.day_kind(D("2026-11-20"), cal), "bilinmiyor")
            _, m = asym.select_days(counts(NOV + ["2026-11-18", "2026-11-19"]), D("2026-11-20"), cal)
            self.assertEqual((m["calendar"], m["target_kind"], m["rule"], m["excluded"]),
                             ("invalid", "bilinmiyor", "hepsi (takvim)", []))
            return cal

    def test_duplicate_header(self):
        """İnceleme bulgusu (E1d inceleme), girdi 1: yinelenen `tur` başlığı. Önceki kodda son sütundaki `ramazan` ara tatili
        eziyordu: 20 Kasım calendar=ok, target_kind=okul."""
        self.check_invalid("baslangic,bitis,tur,ad,tur\n"
                           "2026-09-14,2027-06-30,okul_donemi,1. dönem,okul_donemi\n"
                           "2026-11-16,2026-11-20,ara_tatil,ara tatil,ramazan\n", "yinelenen")

    def test_unclosed_quote(self):
        """İnceleme bulgusu, girdi 2: açıklamada kapanmamış tırnak sonraki tatil satırını yutuyordu (önceki kod: 20 Kasım ok,
        okul). Kapanmamış tırnak ve tırnaktan sonra ayraç olmayan alan yapısal hata."""
        cal = self.check_invalid("baslangic,bitis,tur,ad,dogrulama\n"
                                 "2026-09-14,2027-06-30,okul_donemi,1. dönem,MEB\n"
                                 '2026-10-28,2026-10-28,arife,"Cumhuriyet arifesi,MEB\n'
                                 "2026-11-16,2026-11-20,ara_tatil,ara tatil,MEB\n", "CSV")
        self.assertIn("satır", cal["reason"])
        self.check_invalid("baslangic,bitis,tur,ad,dogrulama\n"
                           "2026-09-14,2027-06-30,okul_donemi,1. dönem,MEB\n"
                           '2026-10-28,2026-10-28,arife,"Cumhuriyet "arifesi,MEB\n'
                           "2026-11-16,2026-11-20,ara_tatil,ara tatil,MEB\n", "CSV")

    def test_row_width(self):
        """Satırın alan sayısı başlıkla aynı olmalı (fazla ya da eksik alan: sütunlar kaymış olabilir); türü okul
        günü türünü etkilemeyen satırda da. Boş satır atlanır."""
        for extra in ("2026-10-28,2026-10-28,arife,a,b,c\n", "2026-10-28,2026-10-28,arife,a\n"):
            with self.subTest(extra=extra):
                cal = self.check_invalid("baslangic,bitis,tur,ad,dogrulama\n"
                                         "2026-09-14,2027-06-30,okul_donemi,1. dönem,MEB\n" + extra +
                                         "2026-11-16,2026-11-20,ara_tatil,ara tatil,MEB\n", "alan sayısı")
                self.assertIn("satır 3", cal["reason"])
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.csv")
            with open(p, "w", encoding="utf-8", newline="") as f:
                f.write("baslangic,bitis,tur,ad,dogrulama\n2026-09-14,2027-06-30,okul_donemi,,\n\n"
                        "2026-11-16,2026-11-20,ara_tatil,,\n\n")
            cal = asym.school_calendar(p)
            self.assertEqual((cal["status"], asym.day_kind(D("2026-11-20"), cal)), ("ok", "tatil"))

    def test_irrelevant_bad_row_logged_not_invalid(self):
        """Okul günü türünü etkilemeyen satır (arife, ramazan, arşiv örneği) bozuksa reddedilir ve günlüğe yazılır,
        takvim yine geçerli."""
        with tempfile.TemporaryDirectory() as d:
            p = os.path.join(d, "t.csv")
            write_calendar(p, [["2026-09-14", "2027-06-30", "okul_donemi", "", ""], ["bozuk", "", "arife", "", ""],
                               ["2026-11-16", "2026-11-20", "ara_tatil", "", ""]])
            with self.assertLogs("eta.asym", "WARNING") as cm:
                cal = asym.school_calendar(p)
            self.assertEqual((cal["status"], len(cal["rejected"])), ("ok", 1))
            self.assertIn("satır 3", cm.output[0])
            self.assertEqual(asym.day_kind(D("2026-11-18"), cal), "tatil")

    def test_after_last_term(self):
        """İnceleme bulgusu: son tanımlı dönemden sonraki hafta içi günler önceki kodda 'tatil' (yaz) sayılıyordu."""
        days = [f"2027-06-{x:02d}" for x in range(21, 31)] + [f"2027-07-0{x}" for x in range(1, 5)]
        _, m = asym.select_days(counts(days), D("2027-07-05"), CAL)
        self.assertEqual((m["calendar"], m["target_kind"], m["rule"], m["excluded"]),
                         ("unknown", "bilinmiyor", "hepsi (takvim)", []))
        self.assertIn("2027-06-30", m["calendar_note"])
        self.assertEqual(m["used"], days)
        self.assertNotIn("tatil", m["kinds"].values())
        # hedef kapsamda, penceredeki bir hafta içi günü kapsam dışı: yine bütün günler
        _, m = asym.select_days(counts(["2023-09-08", "2023-09-11", "2023-09-12"]), D("2023-09-13"), CAL)
        self.assertEqual((m["calendar"], m["rule"]), ("unknown", "hepsi (takvim)"))
        self.assertIn("2023-09-08", m["calendar_note"])

    def test_ok_meta(self):
        _, m = asym.select_days(counts(NOV), D("2026-11-23"), CAL)
        self.assertEqual((m["calendar"], m["calendar_note"]), ("ok", None))
        _, m = asym.select_days(counts(NOV), D("2026-11-21"), None)  # hafta sonu hedef, takvim yok
        self.assertEqual((m["calendar"], m["rule"], m["target_kind"]), ("unknown", "hepsi", "hafta_sonu"))


def counts(days, n=1000):
    return {D(d): [n] * len(asym.BUCKETS) for d in days}


# 9–17 Kasım 2026: 9–13 okul, 14–15 hafta sonu, 16–17 ara tatil
NOV = [f"2026-11-{x:02d}" for x in range(9, 18)]


class Select(unittest.TestCase):
    def sel(self, days, target, c=None):
        use, meta = asym.select_days(c or counts(days), D(target), CAL)
        self.assertEqual([d.isoformat() for d in use], meta["used"])
        return meta

    def test_school_day_excludes_holiday_weekdays_keeps_weekends(self):
        m = self.sel(NOV, "2026-11-23")
        self.assertEqual((m["target_kind"], m["rule"], m["note"]), ("okul", "okul", None))
        self.assertEqual(m["excluded"], ["2026-11-16", "2026-11-17"])
        self.assertEqual(m["used"], NOV[:7])
        self.assertEqual(m["kinds"]["2026-11-14"], "hafta_sonu")

    def test_holiday_excludes_school_weekdays_keeps_weekends(self):
        """Simetrik kural: tatil hedefinde okul hafta içi günleri dışlanır, hafta sonları kalır."""
        m = self.sel(NOV, "2026-11-18")
        self.assertEqual((m["target_kind"], m["rule"], m["note"]), ("tatil", "tatil", None))
        self.assertEqual(m["used"], ["2026-11-14", "2026-11-15", "2026-11-16", "2026-11-17"])
        self.assertEqual(m["excluded"], NOV[:5])
        m = self.sel(NOV + ["2026-11-18", "2026-11-19"], "2026-11-20")  # 20 Kasım tablosu: 14–19
        self.assertEqual(m["used"], ["2026-11-14", "2026-11-15", "2026-11-16", "2026-11-17", "2026-11-18",
                                     "2026-11-19"])

    def test_symmetric(self):
        """İki yönde de dışlanan yalnız karşı türün hafta içi günleri; hafta sonu her zaman kullanılır."""
        days = NOV + ["2026-11-18", "2026-11-19", "2026-11-20", "2026-11-21", "2026-11-22"]
        for target, other in (("2026-11-23", "tatil"), ("2026-11-19", "okul")):
            m = self.sel(days, target)
            self.assertEqual(m["excluded"], [d for d in days if m["kinds"][d] == other])
            self.assertTrue(all(d in m["used"] for d in days if m["kinds"][d] == "hafta_sonu"))

    def test_too_few_same_kind_days_falls_back_to_all(self):
        m = self.sel(NOV[:8], "2026-11-17")  # tatilin 2. günü: yalnız 16 Kasım var
        self.assertEqual((m["target_kind"], m["rule"]), ("tatil", "hepsi (geri düşüş)"))
        self.assertIn("1 hafta içi gün", m["note"])
        self.assertEqual((m["used"], m["excluded"]), (NOV[:8], []))
        m = self.sel(["2026-11-14", "2026-11-15", "2026-11-16", "2026-11-17"], "2026-11-23")  # okul günü yok
        self.assertEqual(m["rule"], "hepsi (geri düşüş)")
        self.assertIn("0 hafta içi gün", m["note"])

    def test_thin_bucket_falls_back_to_all(self):
        c = counts(NOV)
        for d in ("2026-11-16", "2026-11-17"):
            c[D(d)][7] = asym.MIN_ROWS  # 45–60 dk kovası tatilde dolu
        for d in NOV[:7]:
            c[D(d)][7] = 10
        m = self.sel(NOV, "2026-11-23", c)  # seçim 70 örnek, bütün günler 1070: tablo o kovada kaydırmayı kaybederdi
        self.assertEqual(m["rule"], "hepsi (geri düşüş)")
        self.assertIn("45-60 dk 70", m["note"])
        for d in NOV:
            c[D(d)][7] = 10  # bütün günlerde de az: seçim bir şey kaybettirmiyor
        self.assertEqual(self.sel(NOV, "2026-11-23", c)["rule"], "okul")

    def test_weekend_target_unchanged(self):
        for t in ("2026-11-21", "2026-11-22"):
            m = self.sel(NOV, t)
            self.assertEqual((m["target_kind"], m["rule"], m["used"], m["excluded"]), ("hafta_sonu", "hepsi", NOV, []))

    def test_no_holiday_in_window_is_old_behaviour(self):
        m = self.sel(NOV[:7], "2026-11-13")
        self.assertEqual((m["used"], m["excluded"]), (NOV[:7], []))

    def test_no_calendar_no_exclusion(self):
        use, m = asym.select_days(counts(NOV), D("2026-11-23"), None)
        self.assertEqual((m["calendar"], m["rule"], m["excluded"], len(use)), ("unknown", "hepsi (takvim)", [], len(NOV)))

    def test_empty_days_do_not_count(self):
        """İnceleme bulgusu: 16 ve 17 Kasım'ın dosyaları var ama kovaya giren örnek yok; 14–15 hafta sonu tek başına kovaları
        dolduruyor. Önceki kod 20 Kasım hedefinde iki tatil günü var sayıp tabloyu yalnız hafta sonundan kuruyordu."""
        c = counts(NOV + ["2026-11-18", "2026-11-19"])
        for d in ("2026-11-16", "2026-11-17", "2026-11-18", "2026-11-19"):
            c[D(d)] = [0] * len(asym.BUCKETS)
        m = self.sel(None, "2026-11-20", c)
        self.assertEqual((m["target_kind"], m["rule"]), ("tatil", "hepsi (geri düşüş)"))
        self.assertIn("aynı türden 0 hafta içi gün", m["note"])
        self.assertIn("örneksiz", m["note"])
        self.assertEqual(m["excluded"], [])
        c[D("2026-11-18")] = [1000] * len(asym.BUCKETS)  # bir tatil günü örnekli: yine < 2
        self.assertEqual(self.sel(None, "2026-11-20", c)["rule"], "hepsi (geri düşüş)")
        c[D("2026-11-19")] = [0] * 7 + [3]  # yalnız bir kovada 3 örnek: kullanılabilir gün sayılır
        m = self.sel(None, "2026-11-20", c)
        self.assertEqual((m["rule"], m["excluded"]), ("tatil", NOV[:5]))


def make_logs(root, days, early):
    """Gün başına 600 tahmin (5–10 dk kovası); okul gününde otobüs zamanında, `early` günlerinde 4 dk erken."""
    os.makedirs(os.path.join(root, "log"))
    os.makedirs(os.path.join(root, "pas"))
    for d in days:
        base = 1_794_474_000 + (D(d) - D("2026-11-12")).days * 86400  # o gün 12:00 İstanbul
        preds, pas = [], []
        for i in range(600):
            v, s, shown = f"V{i}", f"S{i}", 300 + (i % 300)
            off = -240 if d in early else (i % 7 - 3) * 20
            preds.append([base, v, "L", "L_G_D0", s, base + shown, 1, base + shown])
            pas.append(["1", "L", "L_G_D0", v, "1", s, "0", base + shown + off, 0])
        for name, fields, rows in ((f"log/{d}_preds.csv.gz", PRED_FIELDS, preds), (f"pas/{d}.csv.gz", PAS_FIELDS, pas)):
            with gzip.open(os.path.join(root, name), "wt", newline="") as f:
                w = csv.writer(f)
                w.writerow(fields)
                w.writerows(rows)


class BuildAsym(unittest.TestCase):
    DAYS = ["2026-11-12", "2026-11-13", "2026-11-14", "2026-11-16", "2026-11-17"]

    def setUp(self):
        self.dir = tempfile.mkdtemp()
        self.addCleanup(shutil.rmtree, self.dir, True)
        make_logs(self.dir, self.DAYS, early={"2026-11-16", "2026-11-17"})

    def run_cli(self, out, *extra):
        from eta.__main__ import main
        argv = ["eta", "build-asym", "--log-dir", os.path.join(self.dir, "log"), "--passings",
                os.path.join(self.dir, "pas"), "--out", os.path.join(self.dir, out), *extra]
        buf = io.StringIO()
        with mock.patch.object(sys, "argv", argv), contextlib.redirect_stdout(buf):
            main()
        with open(os.path.join(self.dir, out)) as f:
            return json.load(f), buf.getvalue()

    def test_selection_meta_and_effect(self):
        old, _ = self.run_cli("old.json")  # --target-day yok: önceki davranış, meta yok
        self.assertNotIn("day_selection", old)
        school, text = self.run_cli("school.json", "--target-day", "2026-11-23")
        holiday, _ = self.run_cli("holiday.json", "--target-day", "2026-11-18")
        sel = school["day_selection"]
        self.assertEqual((sel["target"], sel["target_kind"], sel["rule"]), ("2026-11-23", "okul", "okul"))
        self.assertEqual(sel["excluded"], ["2026-11-16", "2026-11-17"])
        self.assertEqual(holiday["day_selection"]["used"], ["2026-11-14", "2026-11-16", "2026-11-17"])
        self.assertIn("1800 tahmin (2026-11-12, 2026-11-13, 2026-11-14)", text)
        self.assertIn("gün seçimi: hedef 2026-11-23 (okul), kural okul; dışlanan 2026-11-16, 2026-11-17", text)
        cut = {k: asym.cut(asym.load(os.path.join(self.dir, f"{k}.json")), 450) for k in ("old", "school", "holiday")}
        self.assertLess(cut["school"], cut["old"])  # tatil günleri okul günü tablosunu fazla kısaltmıyor
        self.assertLessEqual(cut["old"], cut["holiday"])  # kaydırma ızgarası kaba: ikisi de en çok kısaltmada olabilir
        same, _ = self.run_cli("same.json", "--target-day", "2026-11-13", "--calendar", os.path.join(self.dir, "yok"))
        self.assertEqual(same["day_selection"]["excluded"], [])  # takvim yok: hepsi, eski tabloyla aynı kovalar
        self.assertEqual(same["buckets"], old["buckets"])

    def test_old_reader_reads_new_file(self):
        """Eski kod (eta.asym.load, live.serve) yalnız 'buckets'a bakar: meta veri yüklenen tabloyu değiştirmez."""
        new, _ = self.run_cli("new.json", "--target-day", "2026-11-23")
        stripped = {k: v for k, v in new.items() if k != "day_selection"}
        with open(os.path.join(self.dir, "stripped.json"), "w") as f:
            json.dump(stripped, f)
        self.assertEqual(asym.load(os.path.join(self.dir, "new.json")), asym.load(os.path.join(self.dir, "stripped.json")))

    def test_empty_holiday_days_fall_back(self):
        """16–17 Kasım'ın kayıt ve geçiş dosyası var ama doğrulanan tahmin yok: 14 Kasım tek başına tatil tablosu
        kurmamalı (İnceleme bulgusu, uçtan uca)."""
        for d in ("2026-11-16", "2026-11-17"):
            with gzip.open(os.path.join(self.dir, "pas", f"{d}.csv.gz"), "wt", newline="") as f:
                csv.writer(f).writerow(PAS_FIELDS)
        tab, text = self.run_cli("h.json", "--target-day", "2026-11-18")
        sel = tab["day_selection"]
        self.assertEqual((sel["rule"], sel["excluded"]), ("hepsi (geri düşüş)", []))
        self.assertIn("örneksiz", sel["note"])
        self.assertIn("1800 tahmin (2026-11-12, 2026-11-13, 2026-11-14, 2026-11-16, 2026-11-17)", text)

    def test_bad_calendar_cli(self):
        cal = os.path.join(self.dir, "cal.csv")
        with open(cal, "w", encoding="utf-8") as f:
            f.write("baslangic,bitis,tip\n2026-09-14,2027-06-30,okul_donemi\n")
        with self.assertLogs("eta.asym", "WARNING"):
            tab, text = self.run_cli("c.json", "--target-day", "2026-11-23", "--calendar", cal)
        sel = tab["day_selection"]
        self.assertEqual((sel["calendar"], sel["rule"], sel["excluded"]), ("invalid", "hepsi (takvim)", []))
        self.assertIn("UYARI: takvim güvenilmez", text)

    def test_selection_error_still_builds(self):
        with mock.patch.object(asym, "select_days", side_effect=RuntimeError("bozuk")):
            tab, text = self.run_cli("err.json", "--target-day", "2026-11-23")
        self.assertIn("UYARI: gün seçimi yapılamadı", text)
        self.assertEqual(tab["day_selection"]["rule"], "hepsi (hata)")
        self.assertEqual(len(tab["day_selection"]["used"]), len(self.DAYS))


class Nightly(NightBase):
    """TODAY = 13 Kasım 2026 (cuma, okul günü)."""

    def write_out(self, sel):
        with open(self.path("derived", "asym.json"), "w") as f:
            json.dump({"buckets": [], **({"day_selection": sel} if sel is not None else {})}, f)

    def test_target_day_and_kind_change_rebuild(self):
        make_data(self.root, TODAY, [TODAY - timedelta(days=1)])
        code, f = self.run_night()
        argv = [a for a in f.argvs if "build-asym" in a][0]
        self.assertEqual(opt(argv, "--target-day"), TODAY.isoformat())
        self.write_out({"target_kind": "tatil"})  # dün tatil günü için kurulmuş: bugün okul günü
        code, f = self.run_night()
        self.assertEqual(len(f.called("eta", "build-asym")), 1)
        self.write_out({"target_kind": "okul"})
        code, f = self.run_night()
        self.assertEqual(f.called("eta", "build-asym"), [])
        for sel in (None, {"target_kind": None}):  # eski sürümün dosyası / seçim hatası: tür bilinmiyor
            self.write_out(sel)
            code, f = self.run_night()
            self.assertEqual(f.called("eta", "build-asym"), [])
        with open(self.path("derived", "asym.json"), "w") as fh:
            fh.write("{bozuk")
        code, f = self.run_night()
        self.assertEqual((code, f.called("eta", "build-asym")), (0, []))

    def test_unknown_calendar_rebuilds_with_warning(self):
        """Takvim güvenilmezse bugünün türü 'bilinmiyor': okul günü için kurulmuş tablo bütün günlerle yeniden kurulur,
        gece işi günlüğüne UYARI."""
        make_data(self.root, TODAY, [TODAY - timedelta(days=1)])
        self.run_night()
        self.write_out({"target_kind": "okul"})
        bad = {"status": "invalid", "reason": "başlıkta tur yok", "terms": [], "off": set(), "start": None,
               "end": None, "rejected": []}
        with mock.patch.object(asym, "school_calendar", return_value=bad), \
                self.assertLogs("nightly", "WARNING") as cm:
            code, f = self.run_night()
        self.assertEqual(len(f.called("eta", "build-asym")), 1)
        self.assertTrue(any("takvim" in x and "bilinmiyor" in x for x in cm.output), cm.output)
        self.write_out({"target_kind": "bilinmiyor"})
        with mock.patch.object(asym, "school_calendar", return_value=bad):
            code, f = self.run_night()
        self.assertEqual(f.called("eta", "build-asym"), [])

    def test_kind_helper(self):
        p = self.path("a.json")
        self.assertFalse(nightly.asym_kind_changed(p, "okul"))  # dosya yok
        with open(p, "w") as f:
            json.dump({"day_selection": {"target_kind": "okul"}}, f)
        self.assertFalse(nightly.asym_kind_changed(p, "okul"))
        self.assertTrue(nightly.asym_kind_changed(p, "hafta_sonu"))
        with open(p, "w") as f:
            json.dump([1], f)
        self.assertFalse(nightly.asym_kind_changed(p, "okul"))


if __name__ == "__main__":
    unittest.main()
