"""Ham filo ve hat çağrısı kayıtlarından araç izleri ve doğruluk etiketleri."""
import gzip
import json
import logging
import math
import zlib
from datetime import datetime, timedelta, timezone

from .badrec import BAD_RECORD, Skipped
from .geo import to_xy

log = logging.getLogger(__name__)

IST = timezone(timedelta(hours=3))


def _parse_utc(s: str) -> datetime:
    return datetime.fromisoformat(s)


def _log_skipped(path: str, what: str, bad: int, example) -> None:
    """Dosya başına tek özet satırı (kayıt başına log yok); örnek kayıt 300 karakterle kırpılır."""
    ex = repr(example)
    log.warning("%s: %d bozuk %s kaydı atlandı; örnek: %s", path, bad, what, ex if len(ex) <= 300 else ex[:300] + "…")


def load_tracks(path: str) -> dict[str, list[tuple[float, float, float]]]:
    """KapiNo -> [(epoch, x, y)] zaman sıralı; aynı konum zamanı tekrarları atılır.

    `Saat` tarihsizdir: tarih çekim anının İstanbul tarihinden alınır, çekimden ileri düşerse bir gün geri.
    """
    tracks: dict[str, dict[float, tuple[float, float]]] = {}
    bad, example = 0, None
    with gzip.open(path, "rt", encoding="utf-8") as f:
        try:
            for line in f:
                try:
                    rec = json.loads(line)
                except ValueError:
                    break  # yarım kalmış son satır
                if not rec.get("ok") or not isinstance(rec.get("payload"), list):
                    continue
                fetched = _parse_utc(rec["fetched_at_utc"]).astimezone(IST)
                for v in rec["payload"]:
                    # Bozuk kayıt (Saat 24+ ya da biçimsiz, koordinat sayı değil/sonsuz, KapiNo yok ya da anahtar
                    # olamaz, kayıt sözlük değil) yalnız kendisi atlanır; dosyanın kalanı işlenir.
                    try:
                        h, m, s = (int(p) for p in v["Saat"].split(":"))
                        lon, lat = float(v["Boylam"]), float(v["Enlem"])
                        t = fetched.replace(hour=h, minute=m, second=s, microsecond=0)
                        k = v["KapiNo"]
                        hash(k)  # liste/sözlük KapiNo iz sözlüğüne anahtar olamaz (TypeError)
                        ok = math.isfinite(lon) and math.isfinite(lat)
                    except (KeyError, ValueError, AttributeError, TypeError, OverflowError):
                        ok = False
                    if not ok:
                        bad += 1
                        if bad == 1:
                            example = v
                        continue
                    if t > fetched + timedelta(minutes=2):
                        t -= timedelta(days=1)
                    tracks.setdefault(k, {})[t.timestamp()] = to_xy(lon, lat)
        except (EOFError, gzip.BadGzipFile, zlib.error):
            pass  # toplayıcı ekleme ortasında öldü: son gzip üyesi yarım (collector.storage.read_records ile aynı)
    if bad:
        _log_skipped(path, "filo", bad, example)
    return {k: [(t, *xy) for t, xy in sorted(d.items())] for k, d in tracks.items()}


def load_truth(path: str) -> list[dict]:
    """Hat çağrılarından (kapino, hat, güzergah, zaman) gözlemleri; aynı araç+zaman tekrarı atılır."""
    seen, out = set(), []
    bad, example = 0, None
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                break
            if not rec.get("ok") or not isinstance(rec.get("payload"), list):
                continue
            for v in rec["payload"]:
                # Bozuk kayıt (zaman yok/biçimsiz, kapino/hatkodu/guzergahkodu eksik, kapino anahtar olamaz) yalnız
                # kendisi atlanır; dosyanın kalanı işlenir.
                try:
                    t = datetime.strptime(v["son_konum_zamani"], "%Y-%m-%d %H:%M:%S").replace(tzinfo=IST)
                    key = (v["kapino"], t)
                    hash(key)  # liste/sözlük kapino görülenler kümesine giremez (TypeError)
                    line_code, route = v["hatkodu"], v["guzergahkodu"]
                except (KeyError, ValueError, TypeError):
                    bad += 1
                    if bad == 1:
                        example = v
                    continue
                if key in seen:
                    continue
                seen.add(key)
                out.append({"kapino": v["kapino"], "line": line_code, "route": route,
                            "t": t.timestamp(), "fetched": _parse_utc(rec["fetched_at_utc"]).timestamp()})
    if bad:
        _log_skipped(path, "hat çağrısı", bad, example)
    return out


def load_garages(path: str) -> dict[str, str]:
    """KapiNo -> Garaj (filo kaydının ilk anlık görüntüsünden; sadece İETT araçlarında dolu).
    Bozuk kayıt (sözlük değil, KapiNo anahtar olamaz) yalnız kendisi atlanır; dosya başına tek özet satırı."""
    with gzip.open(path, "rt", encoding="utf-8") as f:
        for line in f:
            try:
                rec = json.loads(line)
            except ValueError:
                break  # yarım kalmış son satır (load_tracks ile aynı)
            if rec.get("ok") and isinstance(rec.get("payload"), list):
                out, skipped = {}, Skipped()
                for v in rec["payload"]:
                    try:
                        if v.get("KapiNo") and v.get("Garaj"):
                            out[v["KapiNo"]] = v["Garaj"]
                    except BAD_RECORD:
                        skipped.add(v)
                skipped.report(log, path, "filo")
                return out
    return {}
