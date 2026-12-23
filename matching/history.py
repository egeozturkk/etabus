"""Görev arşivinden araç geçmişi: KapiNo -> {hat: kaç gün çalıştı}."""
import collections
import gzip
import html
import json
import logging
import os
import re
from datetime import date, timedelta

from .badrec import BAD_RECORD, Skipped, not_task

log = logging.getLogger(__name__)

RESULT = re.compile(r"<GetIettArsivGorev_jsonResult>(.*)</GetIettArsivGorev_jsonResult>", re.S)


def load_archive_day(path: str) -> list[dict]:
    """`.json.gz` (backfill: yanıtın JSON listesi) ya da `.xml.gz` (ham SOAP zarfı)."""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        if path.endswith(".json.gz"):
            return json.load(f)
        m = RESULT.search(f.read())
    return json.loads(html.unescape(m.group(1))) if m else []


_MS = re.compile(r"/Date\((-?\d+)\)/")
MAX_TASK = 5 * 3600  # sn; bundan uzun görev bozuk sayılır
START_SLACK = 3 * 3600  # sn; gerçek başlangıç planlıdan bu kadar uzaksa bozuk
BAD_START_LEAD = 1800  # sn; bozuk/eksik başlangıç yerine planlıdan bu kadar öncesi


def _date_ms(v):
    m = _MS.match(v or "")
    return int(m.group(1)) / 1000 if m else None


def task_windows(rows, source="görev arşivi", skipped=None, valid=None):
    """Arşiv kayıtlarından kullanılabilir görev pencereleri: [(kayıt, başlama, bitiş, düzeltme)].

    16 Ekim arşivinde (52 bin görev) iptal/atanmamış dışında: ~120 görevin başlangıcı varsayılan tarih (2001-01-01,
    çoğu Metrobüs) — aracın gece boyunca "seferde" görünmesine ve bütün gün izinin tek sefere oturtulmasına yol
    açıyordu; ~1.850'sinde başlangıç, ~4.050'sinde bitiş yok. Bozuk/eksik başlangıç planlıdan BAD_START_LEAD öncesi
    alınır; eksik bitiş aynı aracın sonraki görevinin başlangıcıyla kapatılır; MAX_TASK'tan uzun görev atılır.
    `düzeltme` boşsa kayıt olduğu gibi kullanıldı (gerçek kalkış/bitiş ölçen yerler sadece bunları kullanmalı).
    Bozuk kayıt (sözlük değil, kapı no anahtar olamaz, zaman metin değil ya da taşar, `valid(r)` yanlış ya da hata)
    pencere kurulmadan atlanır: komşu görevin bitişine sınır olamaz. Okuyucu kendi kullandığı alanları `valid` ile
    burada denetler. `skipped` verilmezse `source` adıyla tek özet satırı (ve adayların yarıdan fazlası elendiyse
    ERROR) loglanır; verilirse sayım ve aday/kullanılan sayıları çağırana bırakılır."""
    own = skipped is None
    if own:
        skipped = Skipped()
    rows = rows if isinstance(rows, list) else list(rows)
    by_veh = collections.defaultdict(list)
    for r in rows:
        try:
            k = r.get("SKAPINUMARA")
            if not k or r.get("SGOREVDURUM") in ("I", "B"):
                continue
            a, b = _date_ms(r.get("DTBASLAMAZAMANI")), _date_ms(r.get("DTBITISZAMANI"))
            p = _date_ms(r.get("DTPLANLANANBASLANGICZAMANI"))
            hash(k)  # liste/sözlük kapı no araç sözlüğüne anahtar olamaz (TypeError)
            if valid is not None and not valid(r):
                raise TypeError("okuyucunun kullandığı alan geçersiz")
        except BAD_RECORD:
            skipped.add(r)
            continue
        fix = ""
        if p is not None and (a is None or abs(a - p) > START_SLACK):
            a, fix = p - BAD_START_LEAD, "başlangıç planlıdan"
        if a is None:
            continue
        by_veh[k].append((a, b, fix, r))
    out = []
    open_last = 0
    for lst in by_veh.values():
        lst.sort(key=lambda x: x[0])
        for i, (a, b, fix, r) in enumerate(lst):
            if b is None:
                nxt = lst[i + 1][0] if i + 1 < len(lst) else None
                if nxt is None:
                    open_last += 1
                    continue
                b, fix = nxt, (fix + ", " if fix else "") + "bitiş sonraki görevden"
            if 0 < b - a <= MAX_TASK:
                out.append((r, a, b, fix))
    # Kullanılan: pencere olabilen görev (süresi 0 < süre ≤ MAX_TASK). Aracın bitişsiz son görevi beklenen durum (gün
    # sonu / sürüyor): aday sayılmaz. Kapı nosu ya da zamanı olmayan, süresi geçersiz görev aday ama kullanılamaz.
    skipped.tally(rows, len(out), not_task, open_last)
    if own:
        skipped.report(log, source)
    return out


def archive_path(archive_dirs, yyyymmdd: str) -> str | None:
    """Günün arşiv dosyası; dizinler sırayla, önce .json.gz sonra .xml.gz aranır."""
    for d in ([archive_dirs] if isinstance(archive_dirs, str) else archive_dirs):
        for ext in (".json.gz", ".xml.gz"):
            p = os.path.join(d, yyyymmdd + ext)
            if os.path.exists(p):
                return p
    return None


def vehicle_history(archive_dir: str, day: str, days: int = 7, key: str = "SHATKODU") -> dict[str, collections.Counter]:
    """`day`den önceki `days` gün (bugün hariç). İptal (I) ve atanmamış (B) görevler sayılmaz.
    `key="SGUZERGAHKODU"`: hat yerine güzergah varyantı."""
    d0 = date.fromisoformat(day)
    hist: dict[str, collections.Counter] = {}
    for k in range(1, days + 1):
        p = archive_path(archive_dir, (d0 - timedelta(days=k)).strftime("%Y%m%d"))
        if not p:
            continue
        seen = set()
        skipped = Skipped()
        rows = load_archive_day(p)
        used = 0
        for r in rows:
            try:
                if r.get("SGOREVDURUM") in ("I", "B"):
                    continue
                kv = (r["SKAPINUMARA"], r.get(key))
                hash(kv)  # liste/sözlük kapı no ya da hat anahtar olamaz (TypeError)
            except BAD_RECORD:
                skipped.add(r)
                continue
            if kv[1]:
                used += 1
                if kv not in seen:
                    seen.add(kv)
                    hist.setdefault(kv[0], collections.Counter())[kv[1]] += 1
        skipped.tally(rows, used, not_task)
        skipped.report(log, p)
    return hist


def garage_pools(archive_dir: str, day: str, garage_of: dict[str, str], days: int = 7) -> dict[str, set]:
    """Garaj -> önceki günlerde o garajın araçlarının çalıştığı hatlar (İETT araçlarında %98,8 kapsıyor)."""
    d0 = date.fromisoformat(day)
    pools: dict[str, set] = {}
    for k in range(1, days + 1):
        p = archive_path(archive_dir, (d0 - timedelta(days=k)).strftime("%Y%m%d"))
        if not p:
            continue
        skipped = Skipped()
        for r in load_archive_day(p):
            try:
                g = garage_of.get(r.get("SKAPINUMARA"))
                if not g or r.get("SGOREVDURUM") in ("I", "B"):
                    continue
                line = r["SHATKODU"]
                hash(line)  # liste/sözlük hat kümeye giremez (TypeError)
            except BAD_RECORD:
                skipped.add(r)
                continue
            pools.setdefault(g, set()).add(line)
        skipped.report(log, p)
    return pools


def active_lines(path: str) -> set:
    """Arşiv gününde iptal (I) ve atanmamış (B) dışındaki görevlerin hatları; bozuk kayıt yalnız kendisi atlanır."""
    out, skipped = set(), Skipped()
    rows = load_archive_day(path)
    used = 0
    for r in rows:
        try:
            if r.get("SGOREVDURUM") not in ("I", "B"):
                out.add(r["SHATKODU"])
                used += 1
        except BAD_RECORD:
            skipped.add(r)
    skipped.tally(rows, used, not_task)
    skipped.report(log, path)
    return out
