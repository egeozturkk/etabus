"""İBB GTFS → standart GTFS.

Kullanım:
  python3 -m gtfsprep --src data/gtfs_src --stops-geojson data/static/iett_otobus_duraklari.geojson \
      --out data/gtfs --extend-expired-until 20271231

Girdi: data/gtfs_src/iett/ (İETT GTFS veri setinin CSV'leri + stop_times.zip) ve data/gtfs_src/other/
(metro, Marmaray, vapur, dolmuş). Çıktı: data/gtfs/iett.gtfs.zip, data/gtfs/other.gtfs.zip, report.json.

Bilinen sorunlar ve düzeltmeler (2026-10-13 itibarıyla, ayrıntı docs/gtfs-duzeltmeleri.md):
- İETT CSV'leri noktalı virgüllü + BOM; stop_times.csv Excel sınırında (1 048 576 satır) kesik → zip'teki tam dosya.
- İETT hat adları çift UTF-8 kodlanmış ("KADIKÃ–Y").
- İETT durak koordinatları binlik ayırıcıyla bozulmuş ("410.191.700.005.564") → onarılır; çözülemeyen
  satırlar durak GeoJSON'undan (DURAK_KODU) alınır.
- Diğer modlar cp1254 kodlu; takvimin büyük kısmı 2024-12-31'de bitmiş → en son biten servisler uzatılır.
- Standart dışı route_type (9, 10, boş) → 3 (otobüs).
"""
import argparse
import collections
import csv
import datetime as dt
import io
import json
import os
import re
import zipfile

ISTANBUL_BBOX = (40.7, 41.7, 27.9, 29.95)  # lat_min, lat_max, lon_min, lon_max
ROUTE_TYPE_MAP = {"9": "3", "10": "3", "": "3"}
VALID_ROUTE_TYPES = {"0", "1", "2", "3", "4", "5", "6", "7", "11", "12"}
VALID_LOCATION_TYPES = {"", "0", "1", "2", "3", "4"}
MOJIBAKE = re.compile(r"[ÃÄÅ][\x80-\xbf\u0152-\u2122]")


def decode(data: bytes) -> str:
    try:
        return data.decode("utf-8-sig")
    except UnicodeDecodeError:
        return data.decode("cp1254")


TEXT_COLUMNS = ("stop_name", "route_long_name", "trip_headsign", "stop_headsign", "stop_desc", "agency_name")
REPAIRED_ROWS = collections.Counter()


def _merge_overflow(row: dict, fields: list[str], delim: str) -> dict:
    """Tırnaklanmamış ayırıcı yüzünden taşan satırı, fazlalığı ilk metin sütununa katarak onar."""
    col = next((c for c in TEXT_COLUMNS if c in fields), None)
    if col is None:
        return row
    values = [row.get(f) or "" for f in fields] + list(row.pop(None))
    over = len(values) - len(fields)
    i = fields.index(col)
    values = values[:i] + [delim.join(values[i:i + over + 1])] + values[i + over + 1:]
    REPAIRED_ROWS[col] += 1
    return dict(zip(fields, values))


def read_table(text: str) -> tuple[list[str], list[dict]]:
    header = text.split("\n", 1)[0]
    delim = ";" if header.count(";") > header.count(",") else ","
    r = csv.DictReader(io.StringIO(text), delimiter=delim)
    raw_fields = list(r.fieldnames or [])
    rows = []
    for x in r:
        first = x.get(raw_fields[0]) or ""
        if delim in first and not any(x.get(f) for f in raw_fields[1:]):
            # Satırın tamamı tek tırnaklı alana yazılmış: içini yeniden ayrıştır.
            x = dict(zip(raw_fields, next(csv.reader([first], delimiter=delim))))
            REPAIRED_ROWS["tek alana sıkışmış satır"] += 1
        rows.append(_merge_overflow(x, raw_fields, delim) if x.get(None) else x)
    fields = [f for f in raw_fields if f]  # adsız (boş) sütunları at
    return fields, rows


def read_file(path: str) -> tuple[list[str], list[dict]]:
    with open(path, "rb") as f:
        return read_table(decode(f.read()))


def _to_bytes(s: str) -> bytes:
    # Bozulma kaynağa göre cp1252 ya da latin-1 ile olmuş (ör. "Ş" → "Å\x9e"); karakter karakter geri al.
    out = bytearray()
    for ch in s:
        try:
            out += ch.encode("cp1252")
        except UnicodeEncodeError:
            if ord(ch) > 255:
                raise
            out.append(ord(ch))
    return bytes(out)


def unmojibake(s: str) -> str:
    if not s or not MOJIBAKE.search(s):
        return s
    try:
        return _to_bytes(s).decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return s


def repair_coord(v: str) -> float | None:
    v = (v or "").strip()
    if re.fullmatch(r"-?\d{1,3}\.\d+", v) and v.count(".") == 1 and len(v.split(".")[0]) <= 2:
        return float(v)
    if re.fullmatch(r"\d{1,3}(\.\d{3})+|\d+", v):  # binlik ayırıcıyla bozulmuş
        d = v.replace(".", "")
        return float(d[:2] + "." + d[2:])
    return None


def gtfs_seconds(t: str) -> int:
    h, m, s = (int(x) for x in t.strip().split(":"))
    return h * 3600 + m * 60 + s


def seconds_to_gtfs(n: int) -> str:
    return f"{n // 3600:02d}:{n % 3600 // 60:02d}:{n % 60:02d}"


def in_istanbul(lat, lon) -> bool:
    return lat is not None and lon is not None and \
        ISTANBUL_BBOX[0] < lat < ISTANBUL_BBOX[1] and ISTANBUL_BBOX[2] < lon < ISTANBUL_BBOX[3]


class Feed:
    """Bir GTFS çıktısı: tablolar bellekte; stop_times akış halinde yazılır."""

    def __init__(self, name: str):
        self.name = name
        self.tables: dict[str, tuple[list[str], list[dict]]] = {}
        self.report = collections.OrderedDict()

    def note(self, key, value):
        self.report[key] = value
        print(f"  [{self.name}] {key}: {value}")

    def write(self, out_path: str, stop_times_iter, stop_times_fields):
        os.makedirs(os.path.dirname(out_path), exist_ok=True)
        with zipfile.ZipFile(out_path + ".tmp", "w", zipfile.ZIP_DEFLATED) as z:
            for name, (fields, rows) in self.tables.items():
                buf = io.StringIO()
                w = csv.DictWriter(buf, fieldnames=fields, extrasaction="ignore", lineterminator="\n")
                w.writeheader()
                w.writerows(rows)
                z.writestr(f"{name}.txt", buf.getvalue())
            with z.open("stop_times.txt", "w") as raw, \
                    io.TextIOWrapper(raw, encoding="utf-8", newline="") as f:
                w = csv.DictWriter(f, fieldnames=stop_times_fields, extrasaction="ignore", lineterminator="\n")
                w.writeheader()
                n = 0
                for row in stop_times_iter:
                    w.writerow(row)
                    n += 1
        os.replace(out_path + ".tmp", out_path)
        self.note("stop_times yazılan", n)


def feed_info(start: str, end: str, source: str) -> tuple[list[str], list[dict]]:
    return (["feed_publisher_name", "feed_publisher_url", "feed_lang", "feed_start_date",
             "feed_end_date", "feed_version"],
            [{"feed_publisher_name": f"İstMap — {source} (İBB Açık Veri Lisansı) verisinden türetildi",
              "feed_publisher_url": "https://data.ibb.gov.tr", "feed_lang": "tr",
              "feed_start_date": start, "feed_end_date": end,
              "feed_version": dt.date.today().strftime("%Y%m%d")}])


def filter_stop_times(rows, trip_ids: set, stop_ids: set, counter: collections.Counter):
    for r in rows:
        if r.get("trip_id") not in trip_ids:
            counter["sefer yok"] += 1
            continue
        if r.get("stop_id") not in stop_ids:
            counter["durak yok"] += 1
            continue
        yield r


# ------------------------------------------------------------------ İETT

def build_iett(src: str, geojson: str | None, out: str, today: str) -> dict:
    f = Feed("iett")
    _, agency = read_file(os.path.join(src, "agency.csv"))
    cal_fields, cal = read_file(os.path.join(src, "calendar.csv"))
    r_fields, routes = read_file(os.path.join(src, "routes.csv"))
    s_fields, stops = read_file(os.path.join(src, "stops.csv"))
    t_fields, trips = read_file(os.path.join(src, "trips.csv"))

    f.note("takvim", [(c["service_id"], c.get("service_name"), c["start_date"], c["end_date"]) for c in cal])
    soon = [c["service_id"] for c in cal if c["end_date"] < (dt.datetime.strptime(today, "%Y%m%d")
                                                             + dt.timedelta(days=90)).strftime("%Y%m%d")]
    if soon:
        f.note("UYARI takvim 90 gün içinde bitiyor", soon)

    # hatlar
    fixed_names = 0
    for r in routes:
        for k in ("route_long_name", "route_short_name", "route_desc", "route_code"):
            new = unmojibake(r.get(k) or "")
            fixed_names += new != (r.get(k) or "")
            r[k] = new
        if r.get("route_type") not in VALID_ROUTE_TYPES:
            r["route_type"] = ROUTE_TYPE_MAP.get(r.get("route_type") or "", "3")
    f.note("hat adı karakter onarımı", fixed_names)
    used_routes = {t["route_id"] for t in trips}
    routes = [r for r in routes if r["route_id"] in used_routes]
    f.note("seferi olan hat (route)", len(routes))

    # duraklar
    geo = {}
    if geojson:
        with open(geojson, encoding="utf-8") as fh:
            for feat in json.load(fh)["features"]:
                if feat.get("geometry"):
                    lon, lat = feat["geometry"]["coordinates"][:2]
                    geo[feat["properties"].get("DURAK_KODU")] = (lat, lon)
    stats = collections.Counter()
    for s in stops:
        lat, lon = repair_coord(s.get("stop_lat")), repair_coord(s.get("stop_lon"))
        if in_istanbul(lat, lon):
            stats["onarıldı/geçerli"] += 1
        elif s.get("stop_code") in geo:
            lat, lon = geo[s["stop_code"]]
            stats["GeoJSON'dan alındı"] += 1
            s["stop_desc"] = ""  # bu satırlarda sütunlar kaymış
        else:
            stats["atıldı (koordinat yok)"] += 1
            lat = lon = None
        s["stop_lat"], s["stop_lon"] = (f"{lat:.7f}", f"{lon:.7f}") if lat is not None else ("", "")
        s["stop_name"] = unmojibake(s.get("stop_name") or "")
        if (s.get("location_type") or "") not in VALID_LOCATION_TYPES:
            stats["location_type düzeltildi"] += 1
            s["location_type"] = "0"
    stops = [s for s in stops if s["stop_lat"]]
    f.note("durak koordinatları", dict(stats))
    stop_ids = {s["stop_id"] for s in stops}

    service_ids = {c["service_id"] for c in cal}
    trips = [t for t in trips if t["service_id"] in service_ids and t["route_id"] in used_routes]
    trip_ids = {t["trip_id"] for t in trips}
    f.note("sefer (trip)", len(trips))

    f.tables["agency"] = (["agency_id", "agency_name", "agency_url", "agency_timezone", "agency_lang"], agency)
    f.tables["calendar"] = ([c for c in cal_fields if c != "service_name"], cal)
    f.tables["routes"] = ([c for c in r_fields if c != "route_code"] + ["route_code"], routes)
    f.tables["stops"] = ([c for c in s_fields if c], stops)
    f.tables["trips"] = (t_fields, trips)
    f.tables["feed_info"] = feed_info(min(c["start_date"] for c in cal), max(c["end_date"] for c in cal),
                                      "İETT GTFS")

    z = zipfile.ZipFile(os.path.join(src, "stop_times.zip"))
    name = next(n for n in z.namelist() if n.endswith(".txt") or n.endswith(".csv"))
    raw = io.TextIOWrapper(z.open(name), encoding="utf-8-sig", newline="")
    header = raw.readline()
    delim = ";" if header.count(";") > header.count(",") else ","
    st_fields = next(csv.reader([header], delimiter=delim))
    reader = csv.DictReader(raw, fieldnames=st_fields, delimiter=delim)
    dropped = collections.Counter()
    f.write(os.path.join(out, "iett.gtfs.zip"), filter_stop_times(reader, trip_ids, stop_ids, dropped), st_fields)
    f.note("stop_times atılan", dict(dropped))
    return f.report


# ------------------------------------------------------------------ diğer modlar

def build_other(src: str, out: str, today: str, extend_until: str | None, drop_routes: set | None = None) -> dict:
    f = Feed("other")
    tables = {}
    for name in ("agency", "calendar", "routes", "stops", "trips", "shapes", "frequencies"):
        p = os.path.join(src, f"{name}.csv")
        if os.path.exists(p):
            tables[name] = read_file(p)

    cal_fields, cal = tables["calendar"]
    expired = [c for c in cal if c["end_date"] < today]
    f.note("takvim: servis / süresi dolmuş", f"{len(cal)} / {len(expired)}")
    if extend_until and expired:
        latest = max(c["end_date"] for c in cal)
        if latest < today:
            ext = [c for c in cal if c["end_date"] == latest]
            for c in ext:
                c["end_date"] = extend_until
            f.note(f"UYARI {latest} biten {len(ext)} servis {extend_until}'e uzatıldı (tarifeler doğrulanmadı)",
                   [c["service_id"] for c in ext])
    active = {c["service_id"] for c in cal if c["end_date"] >= today}
    cal = [c for c in cal if c["service_id"] in active]

    a_fields, agency = tables["agency"]
    r_fields, routes = tables["routes"]
    agency_name = {a["agency_id"]: a["agency_name"] for a in agency}
    remap = collections.Counter()
    for r in routes:
        rt = r.get("route_type") or ""
        if rt not in VALID_ROUTE_TYPES:
            remap[(agency_name.get(r.get("agency_id"), r.get("agency_id")), rt)] += 1
            r["route_type"] = ROUTE_TYPE_MAP.get(rt, "3")
    f.note("standart dışı route_type → 3", {f"{a}/{t or 'boş'}": n for (a, t), n in remap.items()})
    if drop_routes:
        # Başka kaynaktan güncel tarifesi gelen hatlar (ör. Metro İstanbul API'si) burada atılır.
        # "agency:<ad>" girdisi o işletmecinin tüm hatlarını atar (ör. agency:Şehirhatları A.Ş.).
        drop_agencies = {d.split(":", 1)[1] for d in drop_routes if d.startswith("agency:")}

        def dropped(r):
            return r["route_short_name"] in drop_routes or agency_name.get(r.get("agency_id")) in drop_agencies
        dropped_routes = sorted({r["route_short_name"] for r in routes if dropped(r)})
        routes = [r for r in routes if not dropped(r)]
        f.note("başka kaynaktan gelen hatlar atıldı", dropped_routes)

    t_fields, trips = tables["trips"]
    route_ids = {r["route_id"] for r in routes}
    before = len(trips)
    trips = [t for t in trips if t["service_id"] in active and t["route_id"] in route_ids]
    f.note("sefer (trip) kalan / atılan", f"{len(trips)} / {before - len(trips)}")
    trip_ids = {t["trip_id"] for t in trips}
    used_routes = {t["route_id"] for t in trips}
    routes = [r for r in routes if r["route_id"] in used_routes]
    s_fields, stops = tables["stops"]
    bad = [s["stop_id"] for s in stops
           if not in_istanbul(repair_coord(s.get("stop_lat")), repair_coord(s.get("stop_lon")))]
    stops = [s for s in stops if s["stop_id"] not in set(bad)]
    f.note("koordinatı geçersiz durak (atıldı)", bad[:20] + (["…"] if len(bad) > 20 else []))
    stop_ids = {s["stop_id"] for s in stops}

    f.tables["agency"] = (a_fields, agency)
    f.tables["calendar"] = (cal_fields, cal)
    f.tables["routes"] = (r_fields, routes)
    f.tables["stops"] = (s_fields, stops)
    f.tables["trips"] = (t_fields, trips)
    if "shapes" in tables:
        used_shapes = {t.get("shape_id") for t in trips}
        sh_fields, shapes = tables["shapes"]
        f.tables["shapes"] = (sh_fields, [s for s in shapes if s["shape_id"] in used_shapes])
    if "frequencies" in tables:
        fr_fields, fr = tables["frequencies"]
        fr = [x for x in fr if x["trip_id"] in trip_ids]
        fixed = 0
        for x in fr:
            if gtfs_seconds(x["end_time"]) <= gtfs_seconds(x["start_time"]):
                x["end_time"] = seconds_to_gtfs(gtfs_seconds(x["end_time"]) + 24 * 3600)  # 00:00 → 24:00
                fixed += 1
        f.note("frequencies: gece yarısında biten aralık (00:00 → 24:00)", fixed)
        f.tables["frequencies"] = (fr_fields, fr)
    f.tables["feed_info"] = feed_info(min(c["start_date"] for c in cal), max(c["end_date"] for c in cal),
                                      "İBB toplu taşıma GTFS")
    st_fields, st = read_file(os.path.join(src, "stop_times.csv"))
    dropped = collections.Counter()
    f.write(os.path.join(out, "other.gtfs.zip"), filter_stop_times(st, trip_ids, stop_ids, dropped), st_fields)
    f.note("stop_times atılan", dict(dropped))
    f.note("hatlar", sorted({r["route_short_name"] for r in routes if r["route_type"] in ("0", "1", "2", "6", "7")}))
    return f.report


def main(argv=None):
    ap = argparse.ArgumentParser(prog="python3 -m gtfsprep")
    ap.add_argument("--src", default="data/gtfs_src")
    ap.add_argument("--stops-geojson", default="data/static/iett_otobus_duraklari.geojson")
    ap.add_argument("--out", default="data/gtfs")
    ap.add_argument("--extend-expired-until", default=None,
                    help="süresi dolmuş en son servisleri bu tarihe (YYYYMMDD) uzat")
    ap.add_argument("--today", default=dt.date.today().strftime("%Y%m%d"))
    ap.add_argument("--drop-other-routes", default="",
                    help="diğer modlar GTFS'inden atılacak hat kısa adları, virgülle (güncel kaynağı ayrı olanlar); "
                         "\"agency:<ad>\" o işletmecinin tüm hatları")
    a = ap.parse_args(argv)
    report = {
        "iett": build_iett(os.path.join(a.src, "iett"), a.stops_geojson, a.out, a.today),
        "other": build_other(os.path.join(a.src, "other"), a.out, a.today, a.extend_expired_until,
                             {x for x in a.drop_other_routes.split(",") if x}),
        "taşan satır onarımı": dict(REPAIRED_ROWS),
    }
    print("  taşan satır onarımı:", dict(REPAIRED_ROWS))
    with open(os.path.join(a.out, "report.json"), "w", encoding="utf-8") as fh:
        json.dump(report, fh, ensure_ascii=False, indent=1, default=str)


if __name__ == "__main__":
    main()
