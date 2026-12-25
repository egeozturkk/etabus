"""VM gece işi. Zamanlayıcı günde iki kez çalıştırır (09:40, 11:15 İstanbul); her adım yapılmışsa atlanır.

Aşamalar (her biri ayrı sarılı; bir aşamanın ya da adımın hatası sonrakileri durdurmaz):
  A temel        yarım dosya taraması (karantina) → son `--lookback` günün görev arşivi dönüştürme (ham arşiv
                 D+1…D+5 dosyalarında aranır) → geçişi olmayan günlerin durak geçişleri (yeniden eskiye, koşu başına
                 en fazla `--max-days`) → arşiv önbilgisi (haftada bir) → segment tablosu → güncel İETT tarifesi
  B yan ürünler  yayında kullanılan belirsizlik, düzeltme, kaçırtma tabloları, kalkış girdileri/geçmişi, bekleme
                 oranları, LightGBM canlı etiketleri
  C yeniden başlatma: yayındaki ürünlerden biri son başarılı yeniden başlatmadan (data/state/nightly.json) yeniyse
  D haftalık ML eğitimi + öz-ölçüm/tarife raporları + deneysel girdiler (süre sınırlı), sonra yeniden C: yalnız
    eğitim yayındaki bir modeli değiştirdiyse ikinci yeniden başlatma olur

Tetikler dosya zamanına dayanır ("girdi çıktıdan yeniyse yeniden kur"), yarıda ölen bir koşunun işini sonraki koşu
tamamlar. Temel adımlardan biri düşerse çıkış kodu 1; isteğe bağlı adımlar yalnız ERROR loglar. Gece işi İBB'ye hiç
istek atmaz; yalnız diskteki ham veriyi işler.

    python3 scripts/vm/nightly.py --data data
    python3 scripts/vm/nightly.py --data data --lookback 28 --max-days 28   # uzun kesintiden sonra elle telafi
"""
import argparse
import csv
import fcntl
import glob
import gzip
import json
import logging
import math
import os
import resource
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
import zlib
from datetime import date, datetime, timedelta, timezone

# Betik `python3 scripts/vm/nightly.py` olarak çalışıyor (sys.path[0] = scripts/vm). Tablo girdisi seçimi
# `eta build-table` ile aynı yerden gelsin diye proje kökü eklenir; eta.table_inputs yalnız standart kütüphane.
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from eta.table_inputs import table_files  # noqa: E402

log = logging.getLogger("nightly")
IST = timezone(timedelta(hours=3))  # VM UTC'de; gün İstanbul'a göre
PLANNED_MIN_LINES = 700  # tam bir planlı kalkış çekiminde ~783 hat
LOOKBACK = 7            # bekleyen gün penceresi: toplayıcı bir günün arşivini en geç D+4'te çekebiliyor
MAX_DAYS = 3            # bir koşuda en fazla bu kadar günün geçişi
MAX_FAILURES = 2        # aynı gün × adım en fazla bu kadar başarısız denenir (sonra elle: --retry-failed)
CATCHUP_DEADLINE_S = 40 * 60   # bu süre geçtiyse ikinci/üçüncü telafi günü başlatılmaz
LATE_DEADLINE_S = 80 * 60      # D aşamasında yeni adım başlatılmaz (11:15 koşusu yutulmasın)
LATE_HARD_S = 90 * 60          # D'nin gün adımları en geç burada durdurulur (09:40 → 11:15 arası 95 dk)
T_CORE, T_OPT, T_ML = 90 * 60, 30 * 60, 90 * 60   # alt süreç zaman aşımları (VM'de henüz ölçülmedi)
ARCHIVE_FETCH_SPAN = 5  # D'nin arşivi raw/archive_tasks/<D+1 … D+5>.jsonl.gz içinde aranır
DAY_PRODUCTS = ("passings", "gbm_features", "gbm_live_features", "dep_features", "dep_live_features")
# deploy/istmap-live.service'in yüklediği ürünler; biri son yeniden başlatmadan yeniyse servis yeniden başlatılır
SERVED = ("derived/segment_table.pkl", "gtfs/iett_planned.gtfs.zip", "derived/uncertainty.pkl",
          "derived/correction.pkl", "derived/asym.json", "derived/asym_gbm.json", "derived/gbm_live.txt",
          "derived/dep_model.txt", "derived/dep_hist.pkl", "derived/hold_rates.json")
READ_ERRORS = (ValueError, EOFError, OSError, zlib.error)  # yarım son gzip üyesi / yarım satır
# Yayın kilidi (proje kökünde): tazeyse yayın sürüyor, kod karışık olabilir → bu koşu atlanır.
# Bu süreden eski kilit (yarıda kalmış yayın) yok sayılır; 11:15 koşusu ya da ertesi gün telafi eder.
DEPLOY_LOCK = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                           ".deploy-lock")
DEPLOY_LOCK_MAX_AGE = 2 * 3600
# Adım kaydı (data/state/nightly_history.jsonl): gün başına tek satır, alt süreç adımlarının duvar ve CPU süresi
# (kullanıcı + sistem, RUSAGE_CHILDREN farkı) ile adım başı/sonu 1 dk yük ortalaması. Gece işi süresi her gün
# uzuyor (21 → 38 dk, 14–18 Kasım): çekişme mi (yük yüksek, CPU aynı) iş mi (CPU artıyor) ayrımı için.
HISTORY = "nightly_history.jsonl"
HISTORY_MAX = 400  # satır (gün)
# live.selfcheck.EARLY_FIELDS (gece işi live/'ı içe aktarmaz; testte eşitliği denetlenir): daily_early.csv satırı
# bunların hepsini taşımıyorsa eksik sayılır ve telafi edilir
EARLY_FIELDS = ("date", "win_early", "early_warn", "hour_max", "hour_max_early", "hour_max_n", "hours_warn", "hourly")


ML_PYTHON = next((p for p in (os.path.expanduser("~/ml-venv/bin/python"),) if os.path.exists(p)), None)  # numpy+lightgbm


# --- yardımcılar -----------------------------------------------------------------------------------------------

def gz_complete(path):
    """Dosya tam bir gzip mi: boş değil, ilk satır bitmiş, akış sonuna kadar hatasız okunuyor."""
    try:
        if os.path.getsize(path) == 0:
            return False
        with gzip.open(path, "rb") as f:
            if not f.readline().endswith(b"\n"):
                return False
            while f.read(1 << 20):
                pass
        return True
    except (OSError, EOFError, zlib.error):  # gzip.BadGzipFile OSError alt sınıfı
        return False


def pickle_complete(path):
    """Pickle sonuna kadar yazılmış mı (son bayt STOP işlem kodu)."""
    try:
        with open(path, "rb") as f:
            f.seek(-1, os.SEEK_END)
            return f.read(1) == b"."
    except OSError:
        return False


def quarantine(path):
    """Yarım dosyayı globlara girmeyen bir ada taşır (silinmez, kanıt kalır)."""
    new = f"{path}.partial-{datetime.now(IST).strftime('%Y%m%d%H%M%S')}"
    os.replace(path, new)
    log.warning("yarım dosya kenara alındı: %s → %s", path, new)
    return new


def ts(path):
    """Dosyanın en son değişme zamanı (mtime ya da ctime; rsync -t eski mtime'ı korusa da ctime yazımda değişir)."""
    try:
        st = os.stat(path)
    except OSError:
        return 0.0
    return max(st.st_mtime, st.st_ctime)


def stale(out, inputs):
    """Çıktı yoksa ya da girdilerden biri çıktıdan yeniyse True."""
    if not os.path.exists(out):
        return True
    return max((ts(p) for p in inputs), default=0.0) > os.path.getmtime(out)


def tmp_beside(path):
    """Hedefle aynı klasörde öngörülemez adlı geçici dosya (mkstemp: O_EXCL, bağlantı izlenmez) → (fd, yol).
    İzinler open() ile aynı (0666 & ~umask); sabit adlı <yol>.tmp'ye önceden konmuş bağlantı izlenmez."""
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".", prefix=os.path.basename(path) + ".", suffix=".tmp")
    mask = os.umask(0)
    os.umask(mask)
    os.fchmod(fd, 0o666 & ~mask)
    return fd, tmp


def replace_from_tmp(path, write, mode="wb"):
    """write(dosya nesnesi) ile geçici dosyaya yaz, sonra atomik olarak yerine koy; hatada geçici silinir."""
    fd, tmp = tmp_beside(path)
    try:
        with os.fdopen(fd, mode) as f:
            write(f)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.remove(tmp)
        raise


def write_text_atomic(path, text):
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    replace_from_tmp(path, lambda f: f.write(text), mode="w")


def write_json_atomic(path, obj):
    write_text_atomic(path, json.dumps(obj, ensure_ascii=False, indent=1))


def child_cpu():
    """Bitmiş ve beklenmiş alt süreçlerin toplam CPU süresi (kullanıcı + sistem, sn); okunamazsa None."""
    try:
        r = resource.getrusage(resource.RUSAGE_CHILDREN)
        return r.ru_utime + r.ru_stime
    except (OSError, ValueError, AttributeError):
        return None


def load1():
    """1 dk yük ortalaması; okunamazsa None."""
    try:
        return round(os.getloadavg()[0], 2)
    except (OSError, AttributeError):
        return None


def write_history(data, today: date, run: dict, metrics: list):
    """Koşunun adım kaydı state/nightly_history.jsonl'e: gün başına tek satır (aynı günün ikinci koşusu o satıra
    eklenir), en fazla HISTORY_MAX satır, geçici dosya + os.replace. Okunamayan eski satırlar olduğu gibi kalır.
    Satır: {"date", "total_s" (koşuların toplamı), "runs": [{started, finished, total_s, exit}], "steps": {ad: {wall_s,
    cpu_s, load_start, load_end, ok, run}}}; ad "adım" ya da "adım gün", aynı ad tekrarlanırsa "#2", "#3"."""
    path = os.path.join(data, "state", HISTORY)
    day = today.isoformat()
    lines, rec = [], None
    try:
        with open(path, encoding="utf-8") as f:
            for line in f:
                line = line.rstrip("\n")
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except (ValueError, RecursionError):  # bozuk, çok uzun tamsayı ya da çok derin iç içe satır
                    obj = None
                # biçimi bozuk aynı gün satırı olduğu gibi kalır; kayıt ilk geçerli satıra eklenir
                if rec is None and isinstance(obj, dict) and obj.get("date") == day \
                        and isinstance(obj.get("runs"), list) and isinstance(obj.get("steps"), dict):
                    rec = obj
                    continue
                lines.append(line)
    except FileNotFoundError:
        pass
    if rec is None:
        rec = {"date": day, "total_s": 0.0, "runs": [], "steps": {}}
    rec["runs"].append(run)
    k = len(rec["runs"])
    for m in metrics:
        base = m["step"] + (f" {m['day']}" if m.get("day") else "")
        name, i = base, 1
        while name in rec["steps"]:
            i += 1
            name = f"{base}#{i}"
        rec["steps"][name] = {**{key: m[key] for key in ("wall_s", "cpu_s", "load_start", "load_end", "ok")}, "run": k}
    rec["total_s"] = round(sum(_seconds(r.get("total_s")) for r in rec["runs"] if isinstance(r, dict)), 1)
    lines.append(json.dumps(rec, ensure_ascii=False))
    write_text_atomic(path, "\n".join(lines[-HISTORY_MAX:]) + "\n")


def _seconds(v):
    """Kayıttaki süre alanı: sonlu, negatif olmayan sayıysa kendisi, değilse (metin, bool, NaN, sonsuz, negatif,
    float'a sığmayan tamsayı — JSON'da 10**400 gibi —, eksik) 0; bozuk değer kayıtta kalır."""
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return 0
    try:
        f = float(v)
    except OverflowError:
        return 0
    return v if math.isfinite(f) and f >= 0 else 0


def read_text(path):
    try:
        with open(path) as f:
            return f.read()
    except OSError:
        return None


def archive_file(data, day: date):
    return os.path.join(data, "archive", day.strftime("%Y%m%d") + ".json.gz")


def convert_archive(data, day: date, today: date):
    """raw/archive_tasks/<D+1 … D+5>.jsonl.gz (bugüne kadar) içindeki Tarih=D olan son dolu yanıt → archive/<D>.json.gz.

    Toplayıcı ham kaydı çekim gününün dosyasına yazıyor ve kesintide son günleri telafi ediyor; D'nin arşivi
    D+1'den sonraki bir dosyada da olabilir."""
    out = archive_file(data, day)
    if os.path.exists(out):
        return True
    key = day.strftime("%Y%m%d")
    best, seen = None, 0
    for k in range(1, ARCHIVE_FETCH_SPAN + 1):
        fetch = day + timedelta(days=k)
        if fetch > today:
            break
        src = os.path.join(data, "raw", "archive_tasks", fetch.isoformat() + ".jsonl.gz")
        if not os.path.exists(src):
            continue
        seen += 1
        try:
            with gzip.open(src, "rt", encoding="utf-8") as f:
                for line in f:
                    r = json.loads(line)
                    if r.get("ok") and isinstance(r.get("payload"), list) and r["payload"] \
                            and (r.get("params") or {}).get("Tarih") == key:
                        best = r["payload"]
        except READ_ERRORS as e:
            log.info("%s sonuna kadar okunamadı (%s), okunan kısım kullanılıyor", src, type(e).__name__)
    if not seen:
        log.warning("%s arşivi henüz yok (raw/archive_tasks D+1…D+%d)", day, ARCHIVE_FETCH_SPAN)
        return False
    if not best:
        log.warning("%s arşivi boş, sonra tekrar denenecek", day)
        return False
    os.makedirs(os.path.dirname(out), exist_ok=True)

    def dump(raw):
        with gzip.open(raw, "wt", encoding="utf-8") as f:
            json.dump(best, f)
    replace_from_tmp(out, dump)
    log.info("arşiv yazıldı: %s (%d görev)", out, len(best))
    return True


def latest_planned(data):
    """En yeni tam planlı kalkış çekimi (bütün gün tiplerini içerir)."""
    d = os.path.join(data, "raw", "planned_departures")
    if not os.path.isdir(d):
        return None
    for name in sorted(os.listdir(d), reverse=True):
        path = os.path.join(d, name)
        lines = set()
        try:  # bugünün dosyasına toplayıcı hâlâ ekliyor olabilir: son üye yarım
            with gzip.open(path, "rt", encoding="utf-8") as f:
                for line in f:
                    r = json.loads(line)
                    if r.get("ok") and r.get("payload"):
                        lines.add((r.get("params") or {}).get("HatKodu"))
        except READ_ERRORS:
            pass
        if len(lines) >= PLANNED_MIN_LINES:
            return path
        log.info("%s eksik (%d hat), bir öncekine bakılıyor", name, len(lines))
    return None


def keep_history(path, hist, day, keep=14):
    """Bugün yayına giren tarifenin tarihli kopyası (ertesi gün ölçülür); son `keep` gün tutulur."""
    os.makedirs(hist, exist_ok=True)
    dst = os.path.join(hist, f"iett_planned_{day.isoformat()}.gtfs.zip")
    with open(path, "rb") as src:
        replace_from_tmp(dst, lambda f: shutil.copyfileobj(src, f))
    for name in sorted(n for n in os.listdir(hist) if n.endswith(".gtfs.zip"))[:-keep]:
        os.remove(os.path.join(hist, name))


# --- koşu -------------------------------------------------------------------------------------------------------

class Night:
    """Bir gece işi koşusu: adımları çalıştırır, sonuçları ve gün × adım başarısızlık sayaçlarını tutar."""

    def __init__(self, data, today: date, a, state: dict):
        self.data, self.today, self.a, self.state = data, today, a, state
        self.state.setdefault("failures", {})
        self.t0 = time.monotonic()
        self.steps: list[dict] = []
        self.metrics: list[dict] = []  # alt süreç adımlarının süre/CPU/yük kaydı (nightly_history.jsonl; nightly.json'a girmez)
        self.core_failed = False
        self.backlog: list[date] = []

    def p(self, *parts):
        return os.path.join(self.data, *parts)

    def window(self):
        """Bekleyen gün penceresi, eskiden yeniye (bugün hariç)."""
        return [self.today - timedelta(days=k) for k in range(self.a.lookback, 0, -1)]

    def elapsed(self):
        return time.monotonic() - self.t0

    def save_state(self):
        write_json_atomic(self.p("state", "nightly.json"), self.state)

    def failed_too_often(self, day, step):
        if day is None:
            return False
        return self.state["failures"].get(day.isoformat(), {}).get(step, 0) >= MAX_FAILURES

    def invalidate_table(self, path):
        """Segment tablosu bu girdiyle kurulmuş olabilir: yeniden kurulana kadar nightly.json'da işaretli kalır."""
        lst = self.state.setdefault("table_invalid", [])
        if path not in lst:
            lst.append(path)
        self.save_state()

    def _record(self, step, day, ok, rc, seconds, core, count=True):
        self.steps.append({"step": step, "day": day.isoformat() if day else None, "ok": ok, "rc": rc,
                           "s": round(seconds, 1)})
        if ok:
            return
        if core:
            self.core_failed = True
        if day is not None and count:
            f = self.state["failures"].setdefault(day.isoformat(), {})
            f[step] = f.get(step, 0) + 1
            self.save_state()  # süreç ölürse de sayaç kalsın

    def cmd(self, step, argv, *, day=None, core=False, timeout=T_OPT, check=None, budget_cut=False):
        """Alt süreç: istisna atmaz, zaman aşımı uygular. `check` verilirse çıkış kodu 0 iken çıktı denetimi.
        `budget_cut`: zaman aşımı koşunun süre bütçesiyle kısaltıldı; bu yüzden durdurulan adım başarısızlık
        sayacına yazılmaz (sonraki koşuda tam süreyle yeniden denenir)."""
        if self.failed_too_often(day, step):
            log.error("%s (%s) %d kez başarısız oldu, atlanıyor (yeniden denemek için --retry-failed)",
                      step, day, MAX_FAILURES)
            return False
        log.info("çalıştırılıyor (%s%s): %s", step, f" {day}" if day else "", " ".join(argv))
        t = time.monotonic()
        cpu0, load0 = child_cpu(), load1()
        count = True
        try:
            rc = subprocess.run(argv, timeout=timeout).returncode
        except subprocess.TimeoutExpired:
            if budget_cut:
                log.warning("%s koşunun süre bütçesi bitti (%d sn), durduruldu; sonraki koşuda yeniden denenecek",
                            step, timeout)
                count = False
            else:
                log.error("%s zaman aşımı (%d sn), süreç durduruldu", step, timeout)
            rc = None
        except OSError as e:
            log.error("%s başlatılamadı: %s", step, e)
            rc = None
        ok = rc == 0
        if ok and check is not None and not check():
            log.error("%s çıkış kodu 0 ama çıktı eksik ya da yarım", step)
            ok = False
        self._record(step, day, ok, rc, time.monotonic() - t, core, count)
        cpu1 = child_cpu()
        self.metrics.append({"step": step, "day": day.isoformat() if day else None,
                             "wall_s": round(time.monotonic() - t, 1),
                             "cpu_s": round(cpu1 - cpu0, 1) if cpu0 is not None and cpu1 is not None else None,
                             "load_start": load0, "load_end": load1(), "ok": ok})
        if not ok:
            if core:
                log.error("temel adım başarısız (kod %s): %s%s", rc, step, f" {day}" if day else "")
            else:
                log.error("isteğe bağlı adım başarısız (kod %s), devam: %s%s", rc, step, f" {day}" if day else "")
        return ok

    def py(self, step, *cmd, day=None, core=False, ml=False, nice=False, timeout=None, check=None, budget=None):
        """`budget` (sn) verilirse zaman aşımı bununla sınırlanır (D aşaması: sonraki zamanlayıcı koşusu yutulmasın)."""
        if ml:
            if not ML_PYTHON:
                log.info("ML ortamı yok, atlanıyor: %s", step)
                return False
            argv, timeout = ["nice", "-n", "19", ML_PYTHON, *cmd], timeout or T_ML
        else:
            argv = (["nice", "-n", "19"] if nice else []) + [sys.executable, *cmd]
            timeout = timeout or (T_CORE if core else T_OPT)
        cut = budget is not None and budget < timeout
        return self.cmd(step, argv, day=day, core=core, timeout=budget if cut else timeout, check=check,
                        budget_cut=cut)

    def guard(self, step, fn, *args, core=False, day=None):
        """Süreç içi kod: beklenmeyen istisna loglanır, sonraki adımlar sürer."""
        t = time.monotonic()
        try:
            return fn(*args)
        except Exception:
            log.exception("%s adımında beklenmeyen hata%s", step, " (temel)" if core else ", devam")
            self.steps.append({"step": step, "day": day.isoformat() if day else None, "ok": False, "rc": None,
                               "s": round(time.monotonic() - t, 1)})
            if core:
                self.core_failed = True
            return None

    # sık kullanılan yollar
    def passing(self, d):
        return self.p("derived", "passings", f"{d.isoformat()}.csv.gz")

    def preds(self, d):
        return self.p("derived", "live_log", f"{d.isoformat()}_preds.csv.gz")


# --- A: temel ---------------------------------------------------------------------------------------------------

def scan_partials(n: Night):
    """Gün ürünlerinden yarım olanları kenara alır. Geçişlerde tabloya gerçekten girecek dosyalar taranır
    (eta.table_inputs.table_files: build-table ile aynı seçim, takvim günü değil dosya sayısı) ve bekleyen gün
    penceresi; tek bir bozuk dosya tabloyu her gün düşürürdü. Bozuk dosya kenara alınınca seçime giren bir önceki
    dosya da taranır. Diğer ürünlerde yalnız `lookback` penceresi."""
    found, checked = [], set()
    pdir = n.p("derived", "passings")
    while True:
        in_table = table_files(pdir, n.a.table_days)
        todo = [p for p in dict.fromkeys(in_table + [n.passing(d) for d in n.window()])
                if p not in checked and os.path.exists(p)]
        if not todo:
            break
        for path in todo:
            checked.add(path)
            if not gz_complete(path):
                if path in in_table:
                    n.invalidate_table(path)  # karantinadan önce diske: süreç ölse de tablo yeniden kurulsun
                found.append(quarantine(path))
    for prod in DAY_PRODUCTS:
        if prod == "passings":
            continue
        for d in n.window():
            path = n.p("derived", prod, f"{d.isoformat()}.csv.gz")
            if os.path.exists(path) and not gz_complete(path):
                found.append(quarantine(path))
    return found


def pending_days(n: Night):
    """(bu koşuda geçişi kurulacak günler, sonraya kalanlar); yeniden eskiye."""
    cand = []
    for d in reversed(n.window()):
        if os.path.exists(n.passing(d)):
            continue
        has_archive = os.path.exists(archive_file(n.data, d))
        has_fleet = os.path.exists(n.p("raw", "fleet", f"{d.isoformat()}.jsonl.gz"))
        if not (has_archive and has_fleet):
            log.info("%s: %s yok, geçiş kurulamaz", d, "arşiv" if not has_archive else "ham filo")
            continue
        if n.failed_too_often(d, "passing"):
            log.error("%s geçişleri %d kez başarısız oldu, atlanıyor (yeniden denemek için --retry-failed)",
                      d, MAX_FAILURES)
            continue
        cand.append(d)
    return cand[:n.a.max_days], cand[n.a.max_days:]


def _passing_done(path):
    if not os.path.exists(path):
        return False
    if gz_complete(path):
        return True
    quarantine(path)
    return False


def core_passings(n: Night):
    todo, n.backlog = pending_days(n)
    for i, d in enumerate(todo):
        if i > 0 and n.elapsed() > CATCHUP_DEADLINE_S:
            log.warning("telafi süresi doldu, %d gün sonraki koşuya kaldı", len(todo) - i)
            n.backlog = todo[i:] + n.backlog
            break
        out = n.passing(d)
        n.py("passing", "-m", "passing", "run", "--date", d.isoformat(), "--raw", n.p("raw"),
             "--archive", n.p("archive"), "--out", os.path.dirname(out), "--cache", n.p("derived"),
             "--gtfs", n.p("gtfs", "iett.gtfs.zip"), "--routes", n.p("static", "iett_hat_guzergahlari.geojson"),
             day=d, core=True, check=lambda out=out: _passing_done(out))
    if n.backlog:
        log.warning("sonraki koşulara kalan günler: %s", ", ".join(d.isoformat() for d in n.backlog))


def core_priors(n: Night):
    priors = n.p("derived", "priors.pkl")
    if not os.path.exists(priors) or time.time() - os.path.getmtime(priors) > 7 * 86400:
        n.py("priors", "-m", "eta", "build-priors", "--archive", n.p("archive"), "--out", priors)


def core_table(n: Night):
    files = table_files(n.p("derived", "passings"), n.a.table_days)
    table = n.p("derived", "segment_table.pkl")
    priors = n.p("derived", "priors.pkl")
    if not files:
        if n.state.get("table_invalid"):
            # Geçersiz sayılan tablo yerinde kalır ama tarife onunla yeniden üretilmez (core_schedule)
            log.error("segment tablosu geçersiz (girdileri kenara alındı: %s) ve kurulacak geçiş dosyası kalmadı; "
                      "temel adım başarısız, yayındaki tablo ve tarife olduğu gibi bırakılıyor",
                      ", ".join(n.state["table_invalid"]))
            n._record("table", None, False, None, 0.0, core=True)
        else:
            log.warning("geçiş dosyası yok, segment tablosu kurulmuyor")
        return
    # Kenara alınan bir girdi tablodan düşmeli; kalan dosyalar tablodan yeni olmasa da. Kayıt nightly.json'da,
    # yalnız başarılı kurulumdan sonra silinir (yarıda ölen ya da başarısız koşudan sonra da geçerli).
    force = bool(n.state.get("table_invalid"))
    if force or stale(table, files + [priors]):
        if force:
            log.info("kenara alınan geçiş dosyası nedeniyle tablo yeniden kuruluyor: %s",
                     ", ".join(n.state["table_invalid"]))
        ok = n.py("table", "-m", "eta", "build-table", "--passings", n.p("derived", "passings"),
                  "--days", str(n.a.table_days), "--priors", priors, "--out", table, core=True)
        if ok and n.state.pop("table_invalid", None) is not None:
            n.save_state()


def core_schedule(n: Night):
    if n.state.get("table_invalid"):
        # Tablo bu koşuda yeniden kurulamadı (başarılı kurulum işareti siler): geçersiz tabloyla tarife üretilmez,
        # mevcut tarife dosyasına dokunulmaz, bu yüzden yeniden başlatma da tetiklenmez. Hata tablo adımında sayıldı.
        log.error("segment tablosu geçersiz ve yeniden kurulamadı; tarife yeniden üretilmiyor, yayındaki tarife kalıyor")
        return
    planned = n.guard("planned", latest_planned, n.data, core=True)
    out = n.p("gtfs", "iett_planned.gtfs.zip")
    stamp = out + ".source"
    base = n.p("gtfs", "iett.gtfs.zip")
    table = n.p("derived", "segment_table.pkl")
    if not planned:
        log.warning("tam planlı kalkış çekimi yok, tarife kurulmuyor")
        return
    # Planlı kalkış dosyası da girdi: toplayıcı aynı dosyaya sonradan hat eklerse tarife yeniden kurulur
    # (koşu başına en fazla bir kez; seçilen dosya genellikle dünkü, gece yarısından sonra artık değişmez)
    if os.path.exists(out) and read_text(stamp) == f"{planned} {n.today}" \
            and not stale(out, [table, base, planned]):
        return
    # Ara durak saatleri segment tablosundan (16 Ekim testi: 30–60 dk'da ort. hata 12,9 → 5,9 dk)
    tmp = out + ".tmp"
    if n.py("schedule", "-m", "gtfsprep.planned", "--base", base, "--planned", planned, "--out", tmp,
            "--start", n.today.isoformat(), "--table", table, core=True, check=lambda: os.path.exists(tmp)):
        os.replace(tmp, out)
        write_text_atomic(stamp, f"{planned} {n.today}")
        n.guard("history", keep_history, out, n.p("gtfs", "history"), n.today)
    elif os.path.exists(tmp):
        os.remove(tmp)


def phase_core(n: Night):
    n.guard("scan", scan_partials, n, core=True)
    for d in n.window():
        n.guard("archive", convert_archive, n.data, d, n.today, core=True, day=d)
    n.guard("passing", core_passings, n, core=True)
    n.guard("priors", core_priors, n)
    n.guard("table", core_table, n, core=True)
    n.guard("schedule", core_schedule, n, core=True)


# --- B: yayında kullanılan yan ürünler ---------------------------------------------------------------------------

def _ready(n: Night):
    return [d for d in n.window() if os.path.exists(n.preds(d)) and os.path.exists(n.passing(d))]


def served_uncertainty(n: Night):
    ready = _ready(n)
    if not ready:
        return
    inp = [n.passing(d) for d in ready]
    for step, cmd, name in (("uncertainty", "build-uncertainty", "uncertainty.pkl"),
                            ("correction", "build-correction", "correction.pkl")):
        out = n.p("derived", name)
        if stale(out, inp) or not pickle_complete(out):
            n.py(step, "-m", "eta", cmd, "--log-dir", n.p("derived", "live_log"),
                 "--passings", n.p("derived", "passings"), "--out", out)


def asym_kind_changed(out, kind):
    """Tablo başka türde bir gün (okul günü / okul tatili / hafta sonu; eta.asym.day_kind) için kurulduysa True.
    Metasız (eski sürümün yazdığı) ya da okunamayan dosyada False: girdi değişince zaten yeniden kurulur."""
    try:
        with open(out) as f:
            built = json.load(f)["day_selection"]["target_kind"]
    except (OSError, ValueError, KeyError, TypeError):
        return False
    return built is not None and built != kind


def served_asym(n: Night):
    """Kaçırtma tablosu, yayındaki tahminin (kayıtta t_raw) hatalarından. LightGBM yayındaysa (gbm_publish.json,
    yayına geçtiği gün) sadece o günden sonraki kayıtlar ve ayrı dosya; en az 2 gün birikene kadar yayına geçerken
    gün dışı tahminlerden kurulan tablo kalır. Tablo bugün kullanılacak (servis gece işinden sonra yükler): günler
    bugünün türüne göre seçilir (okul günü / okul tatili, eta.asym.select_days); tür değiştiyse girdi aynı olsa da
    yeniden kurulur."""
    ready = _ready(n)
    if not ready:
        return
    # İçeride: eta.asym'deki bir hata yalnız bu adımı düşürsün (guard), bütün gece işini değil; yalnız standart kütüphane
    from eta.asym import day_kind, school_calendar
    kind = day_kind(n.today, school_calendar())
    if kind == "bilinmiyor":
        log.warning("takvim (ref/takvim.csv) güvenilmez ya da %s kapsamı dışında: gün türü bilinmiyor, kaçırtma tablosu "
                    "bütün günlerle kurulur", n.today)
    args = ("-m", "eta", "build-asym", "--log-dir", n.p("derived", "live_log"), "--passings", n.p("derived", "passings"),
            "--target-day", n.today.isoformat())
    pub = n.p("derived", "gbm_publish.json")
    if os.path.exists(pub):
        with open(pub) as f:
            since = json.load(f)["since"]
        s = date.fromisoformat(since)
        r = [d for d in ready if d >= s]
        out = n.p("derived", "asym_gbm.json")
        if r and (max(ready) - s).days >= 1 and (stale(out, [n.passing(d) for d in r]) or asym_kind_changed(out, kind)):
            log.info("kaçırtma tablosu %s (%s) için kuruluyor", n.today, kind)
            n.py("asym", *args, "--since", since, "--out", out)
    else:
        out = n.p("derived", "asym.json")
        if stale(out, [n.passing(d) for d in ready]) or asym_kind_changed(out, kind):
            log.info("kaçırtma tablosu %s (%s) için kuruluyor", n.today, kind)
            n.py("asym", *args, "--out", out)


def served_dep_build(n: Night):
    """Kalkış gecikmesi modelinin girdileri. Arşivi olmayan güne çağrılmaz: depgbm.build o gün için boş bir dosya
    yazıp bir daha kurmuyor."""
    for d in n.window():
        if os.path.exists(archive_file(n.data, d)) \
                and not os.path.exists(n.p("derived", "dep_features", f"{d.isoformat()}.csv.gz")):
            n.py("dep-build", "-m", "eta", "dep-build", "--archive", n.p("archive"), "--start", d.isoformat(),
                 "--end", d.isoformat(), "--out-dir", n.p("derived", "dep_features"), day=d)


def latest_archive_day(n: Night):
    d = n.p("archive")
    if not os.path.isdir(d):
        return None
    days = []
    for name in os.listdir(d):
        if len(name) == 16 and name.endswith(".json.gz") and name[:8].isdigit():
            try:
                days.append(datetime.strptime(name[:8], "%Y%m%d").date())
            except ValueError:
                continue
    days = [x for x in days if x < n.today]
    return max(days) if days else None


def served_history(n: Night):
    """Kalkış geçmişi ve bekleme oranları: bugüne göre geçmiş. Damga anahtarı (bugün, en yeni arşiv günü): sabah
    dünün arşivi yokken kurulan tablo öğlen arşiv gelince yeniden kurulur."""
    latest = latest_archive_day(n)
    if latest is None:
        log.info("arşiv yok, kalkış geçmişi ve bekleme oranları kurulmuyor")
        return
    key = f"{n.today.isoformat()} {latest.isoformat()}"
    for step, mod, cmd, name in (("dep-history", "eta", "dep-history", "dep_hist.pkl"),
                                 ("hold-rates", "live", "hold-rates", "hold_rates.json")):
        out = n.p("derived", name)
        if read_text(out + ".day") != key and n.py(step, "-m", mod, cmd, "--archive", n.p("archive"),
                                                   "--day", n.today.isoformat(), "--out", out):
            write_text_atomic(out + ".day", key)


def served_gbm_label(n: Night):
    """Seviye 3 gölge kaydı → canlı girdilerle eğitim satırları (haftalık eğitim bunları kullanıyor)."""
    for d in n.window():
        if os.path.exists(n.passing(d)) \
                and os.path.exists(n.p("derived", "live_log", f"{d.isoformat()}_gbm.csv.gz")) \
                and not os.path.exists(n.p("derived", "gbm_live_features", f"{d.isoformat()}.csv.gz")):
            n.py("gbm-label", "-m", "eta", "gbm-label", "--day", d.isoformat(), "--log-dir", n.p("derived", "live_log"),
                 "--passings", n.p("derived", "passings"), "--out-dir", n.p("derived", "gbm_live_features"), day=d)


def phase_served(n: Night):
    for step, fn in (("uncertainty", served_uncertainty), ("asym", served_asym), ("dep-build", served_dep_build),
                     ("dep-history", served_history), ("gbm-label", served_gbm_label)):
        n.guard(step, fn, n)


# --- C: yeniden başlatma -----------------------------------------------------------------------------------------

def maybe_restart(n: Night):
    name = n.a.restart
    if not name:
        return
    last = float(n.state.get("last_restart", 0.0))
    newer = [p for p in SERVED if ts(n.p(p)) > last]
    if not newer:
        log.info("yayındaki ürünler değişmedi, yeniden başlatma gerekmiyor")
        return
    log.info("%s yeniden başlatılıyor (yeni: %s)", name, ", ".join(newer))
    t = time.time()
    if n.cmd("restart", ["sudo", "systemctl", "restart", name], core=True, timeout=300):
        n.state["last_restart"] = t
        n.save_state()


# --- D: eğitim, raporlar, deneysel girdiler -----------------------------------------------------------------------

def _late(n: Night):
    if n.elapsed() > LATE_DEADLINE_S:
        log.warning("süre doldu (%d dk), kalan adımlar sonraki koşuya", n.elapsed() // 60)
        return True
    return False


def _budget(n: Night):
    """D'nin gün adımları için kalan süre (sn); zaman aşımı bununla sınırlanır."""
    return max(60.0, LATE_HARD_S - n.elapsed())


def _age(path):
    return time.time() - os.path.getmtime(path) if os.path.exists(path) else float("inf")


def late_train(n: Night):
    # Seviye 3 LightGBM modeli: haftada bir, canlı girdili son 28 günle (gölge kaydından etiketlenen
    # gbm_live_features). Satırların %36'sı okunur: bellek ve süre, bütün satırlarla 10 günlük eğitimle aynı kalır.
    # Yayıncı gbm_live.txt'yi kullanır.
    gm = n.p("derived", "gbm_live.txt")
    glf = n.p("derived", "gbm_live_features")
    if glob.glob(os.path.join(glf, "*.csv.gz")) and _age(gm) > 7 * 86400:
        if n.backlog and _age(gm) < 8 * 86400:
            log.info("bekleyen gün var, LightGBM eğitimi ertelendi (en fazla 1 gün)")
        else:
            n.py("gbm-train", "-m", "eta", "gbm-train", "--features", glf, "--test-days", "0", "--days", "28",
                 "--sample", "0.36", "--out", gm, ml=True)
    if _late(n):
        return
    # Kalkış gecikmesi modeli (eta.depgbm): haftalık yeniden eğitim
    dm = n.p("derived", "dep_model.txt")
    df = n.p("derived", "dep_features")
    if glob.glob(os.path.join(df, "*.csv.gz")) and _age(dm) > 7 * 86400:
        n.py("dep-train", "-m", "eta", "dep-train", "--features", df, "--save", dm, ml=True)


def early_row_present(reports, day):
    """reports/daily_early.csv'de (live.selfcheck.EARLY_SUMMARY) o günün TAM satırı var mı: EARLY_FIELDS'in hepsi
    satırda (kırpık satırda eksik alanlar None) ve early_warn dolu (öz-ölçüm her zaman 0/1 yazar). Dosya yoksa,
    okunamıyorsa (geçersiz UTF-8, bozuk CSV) ya da satır eksikse False: satır yeniden hesaplanır; okunamayan dosyayı
    yazıcı (live.selfcheck.write_day_row) kenara alıp yeniden kurar."""
    try:
        with open(os.path.join(reports, "daily_early.csv"), newline="", encoding="utf-8") as f:
            return any(r.get("date") == day and all(r.get(k) is not None for k in EARLY_FIELDS) and r["early_warn"]
                       for r in csv.DictReader(f, strict=True))
    except (OSError, ValueError, csv.Error):  # UnicodeDecodeError ValueError alt sınıfı
        return False


def late_day(n: Night, d: date):
    day = d.isoformat()
    log_dir = n.p("derived", "live_log")
    reports = n.p("derived", "reports")
    pas = n.passing(d)
    has_pas, has_preds = os.path.exists(pas), os.path.exists(n.preds(d))
    rep = os.path.join(reports, f"{day}.txt")
    # Her pahalı adımdan önce süre denetimi; zaman aşımı kalan bütçeyle sınırlı (_budget)
    if _late(n):
        return
    if has_pas and has_preds and (not os.path.exists(rep) or os.path.getsize(rep) == 0):
        n.py("selfcheck", "-m", "live", "selfcheck", "--date", day, "--log-dir", log_dir,
             "--passings", n.p("derived", "passings"), "--archive", n.p("archive"), "--reports", reports,
             day=d, nice=True, budget=_budget(n))
    elif has_pas and has_preds and not early_row_present(reports, day):
        # Rapor yazılmış ama ek özetin satırı yok (selfcheck yazamadı ya da rapor eski sürümden): yalnız bu satır
        # (tahmin kaydı + geçişler tek okuma; rapor, daily.csv ve daily_gap.csv'ye dokunulmaz)
        n.py("selfcheck-early", "-m", "live.selfcheck", "--early-only", "--date", day, "--log-dir", log_dir,
             "--passings", n.p("derived", "passings"), "--reports", reports, day=d, nice=True, budget=_budget(n),
             check=lambda: early_row_present(reports, day))  # eski live/selfcheck.py (girişi yok) 0 ile çıkar

    # O gün yayında olan planlı tarife, aynı günün planlı kalkışlarından eski usul (İBB şablonu) tarifeyle birlikte
    # o günün gerçek durak geçişlerine karşı ölçülür: canlı veri yokken MOTIS'in gösterdiği saatin hatası.
    used = n.p("gtfs", "history", f"iett_planned_{day}.gtfs.zip")
    sched = os.path.join(reports, f"{day}_schedule.txt")
    if _late(n):
        return
    if has_pas and os.path.exists(used) and (not os.path.exists(sched) or os.path.getsize(sched) == 0):
        if not zipfile.is_zipfile(used):
            log.warning("%s bozuk, %s tarife ölçümü atlandı (geçmiş tarife yeniden üretilemez)", used, day)
        else:
            gtfs, labels, ok = [used], ["yayindaki"], True
            tpl = n.p("tmp", "template.gtfs.zip")
            yplanned = n.p("raw", "planned_departures", f"{day}.jsonl.gz")
            if os.path.exists(yplanned):
                os.makedirs(os.path.dirname(tpl), exist_ok=True)
                if os.path.exists(tpl):
                    os.remove(tpl)  # önceki günün şablonuyla yanlış ölçüm yapılmasın
                ok = n.py("template", "-m", "gtfsprep.planned", "--base", n.p("gtfs", "iett.gtfs.zip"),
                          "--planned", yplanned, "--out", tpl, "--start", day, "--days", "2", day=d, nice=True,
                          check=lambda: os.path.exists(tpl), budget=_budget(n))
                gtfs, labels = [tpl, used], ["sablon", "yayindaki"]
            if ok and _late(n):
                ok = False
            elif ok:
                n.py("evaluate-schedule", "-m", "eta", "evaluate-schedule", "--gtfs", *gtfs, "--labels", *labels,
                     "--passings", pas, "--archive", n.p("archive"), "--report", sched,
                     "--summary", os.path.join(reports, "schedule_daily.csv"), day=d, nice=True,
                     budget=_budget(n))
            else:
                log.warning("şablon tarife kurulamadı ya da süre doldu, %s tarife ölçümü atlandı", day)
            if os.path.exists(tpl):
                os.remove(tpl)

    # Seviye 3 (LightGBM) gece girdileri (deneysel)
    if _late(n):
        return
    if has_pas and has_preds and not os.path.exists(n.p("derived", "gbm_features", f"{day}.csv.gz")):
        n.py("gbm-features", "-m", "eta", "gbm-features", "--day", day, "--log-dir", log_dir,
             "--passings", n.p("derived", "passings"), "--out-dir", n.p("derived", "gbm_features"), day=d, nice=True,
             budget=_budget(n))

    # Gölge kalkış modelinin canlı kaydı → canlıda gerçekten bilinen girdilerle eğitim verisi
    if _late(n):
        return
    if os.path.exists(os.path.join(log_dir, f"{day}_depshadow.csv.gz")) and os.path.exists(archive_file(n.data, d)) \
            and not os.path.exists(n.p("derived", "dep_live_features", f"{day}.csv.gz")):
        n.py("dep-label", "-m", "eta", "dep-label", "--day", day, "--log-dir", log_dir, "--archive", n.p("archive"),
             "--out-dir", n.p("derived", "dep_live_features"), day=d, nice=True, budget=_budget(n))


def phase_late(n: Night):
    if _late(n):
        return
    n.guard("train", late_train, n)
    for d in n.window():
        if _late(n):
            return
        n.guard("late-day", late_day, n, d, day=d)


# --- giriş --------------------------------------------------------------------------------------------------------

def load_state(path):
    try:
        with open(path) as f:
            state = json.load(f)
        return state if isinstance(state, dict) else {}
    except (OSError, ValueError):
        return {}


def deploy_lock_age(path=None, now=None):
    """Yayın kilidinin yaşı (sn; lock.json'daki başlangıç, okunamazsa klasör zamanı) ya da kilit yoksa None."""
    path = path or DEPLOY_LOCK
    if not os.path.lexists(path):
        return None
    now = time.time() if now is None else now
    try:
        with open(os.path.join(path, "lock.json"), encoding="utf-8") as f:
            started = float(json.load(f)["started"])
    except (OSError, ValueError, KeyError, TypeError):
        try:
            started = os.lstat(path).st_mtime
        except OSError:
            return None
    return now - started


def main(argv=None, today=None):
    """`today` yalnız testler için; komut satırında yok (geçmiş bir güne tarife kurup servisi yeniden başlatmasın)."""
    ap = argparse.ArgumentParser(description="VM gece işi (geçişler, segment tablosu, güncel tarife, yan ürünler)")
    ap.add_argument("--data", default="data")
    ap.add_argument("--table-days", type=int, default=28)
    ap.add_argument("--restart", default="istmap-live", help="ürün değişince yeniden başlatılacak systemd servisi")
    ap.add_argument("--lookback", type=int, default=LOOKBACK, help="geçişi eksik günlerin arandığı pencere (gün)")
    ap.add_argument("--max-days", type=int, default=MAX_DAYS, help="bir koşuda en fazla kaç günün geçişi kurulur")
    ap.add_argument("--retry-failed", action="store_true",
                    help=f"{MAX_FAILURES} kez başarısız olup atlanan gün × adımları yeniden dene")
    a = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    age = deploy_lock_age()
    if age is not None:
        if age < DEPLOY_LOCK_MAX_AGE:
            log.warning("yayın sürüyor (kilit %s, %d dk önce alındı): bu gece işi koşusu atlanıyor; sonraki koşu "
                        "telafi eder", DEPLOY_LOCK, max(0, age) // 60)
            return 0
        log.warning("bayat yayın kilidi yok sayılıyor (%s, %d dk önce; yarıda kalmış yayın olabilir: "
                    "kilidi elle denetleyin)", DEPLOY_LOCK, age // 60)
    today = today or datetime.now(IST).date()
    state_path = os.path.join(a.data, "state", "nightly.json")
    os.makedirs(os.path.dirname(state_path), exist_ok=True)
    lock = open(os.path.join(a.data, "state", "nightly.lock"), "a")
    try:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            log.warning("başka gece işi çalışıyor, çıkılıyor")
            return 0
        state = load_state(state_path)
        if a.retry_failed or not isinstance(state.get("failures"), dict):
            state["failures"] = {}
        n = Night(a.data, today, a, state)
        started = datetime.now(IST).isoformat(timespec="seconds")
        code = None
        try:
            n.guard("core", phase_core, n, core=True)
            n.guard("served", phase_served, n)
            n.guard("restart", maybe_restart, n, core=True)
            n.guard("late", phase_late, n)
            n.guard("restart", maybe_restart, n, core=True)  # yalnız D'de yayındaki bir model değiştiyse
            code = 1 if n.core_failed else 0
        finally:
            cutoff = today - timedelta(days=max(a.lookback, a.table_days))
            failures = {}
            for k, v in state["failures"].items():
                try:
                    if date.fromisoformat(k) >= cutoff:
                        failures[k] = v
                except (TypeError, ValueError):
                    continue
            state["failures"] = failures
            finished = datetime.now(IST).isoformat(timespec="seconds")
            state["last_run"] = {"today": today.isoformat(), "started": started,
                                 "finished": finished, "exit": code,
                                 "steps": n.steps, "backlog": [d.isoformat() for d in n.backlog]}
            write_json_atomic(state_path, state)
            try:  # yalnız kayıt: hatası gece işini ve çıkış kodunu etkilemez
                write_history(a.data, today, {"started": started, "finished": finished,
                                              "total_s": round(n.elapsed(), 1), "exit": code}, n.metrics)
            except Exception:
                log.warning("%s yazılamadı", HISTORY, exc_info=True)
        if code:
            log.error("gece işi bitti, temel adımlardan en az biri başarısız")
        else:
            log.info("gece işi bitti")
        return code
    finally:
        lock.close()  # kilit dosya kapanınca bırakılır


if __name__ == "__main__":
    sys.exit(main())
