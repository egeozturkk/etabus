"""Komut satırı: probe | run | daily-now | stats."""
import argparse
import logging
import logging.handlers
import os
import sys
import time

from .budget import Budget
from .http import ALLOWED_DOWNLOAD_HOSTS
from .runner import Runner
from .soap import SERVICES, SoapClient
from .state import StreamState
from .stats import BUDGETED, print_summary, summarize
from .storage import RawWriter, recent_fetch_times
from .streams import (ALL_STREAMS, DAILY_STREAMS, ArchiveTasksStream, Context)
from .timeutil import ist_date

REPO_WSDL = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs", "wsdl")


def build_parser() -> argparse.ArgumentParser:
    common = argparse.ArgumentParser(add_help=False)
    common.add_argument("--data-dir", default="data")
    common.add_argument("--base-url", default="https://api.ibb.gov.tr/iett")
    common.add_argument("--ckan-url", default="https://data.ibb.gov.tr")
    common.add_argument("--ckan-download-host", action="append", default=[], metavar="HOST",
                        help="CKAN kaynak dosyaları için izinli ek ana makine (yalnız https; tekrarlanabilir). "
                             f"Varsayılan liste: {', '.join(ALLOWED_DOWNLOAD_HOSTS)}")
    common.add_argument("--tkm-url", default="https://api.ibb.gov.tr/tkmservices")
    common.add_argument("--metro-url", default="https://api.ibb.gov.tr/MetroIstanbul")
    common.add_argument("--max-per-hour", type=int, default=90,
                        help="SeferGerceklesme için saatlik üst sınır (belgelenen limit 100; aşınca "
                             "saatlerce engel bildirilmiş, 10 pay bırakılır)")
    common.add_argument("--fleet-interval", type=float, default=60)
    common.add_argument("--timeout", type=float, default=60)
    common.add_argument("--priority-lines", default="priority_lines.txt")
    common.add_argument("--priority-share", type=float, default=0.25,
                        help="hat çağrılarının öncelikli hatlara giden payı (0–1)")
    common.add_argument("--streams", help="sadece bu akışlar (virgülle), ör. fleet,line_positions")
    common.add_argument("--verbose", "-v", action="store_true")

    p = argparse.ArgumentParser(prog="python3 -m collector", description="İstMap canlı veri toplayıcı")
    sub = p.add_subparsers(dest="cmd", required=True)
    pr = sub.add_parser("probe", parents=[common], help="WSDL keşfi + filo ve tek hat için birer çağrı")
    pr.add_argument("--line", default="500T")
    sub.add_parser("run", parents=[common], help="sürekli toplama")
    sub.add_parser("daily-now", parents=[common], help="günlük işleri hemen çalıştır")
    st = sub.add_parser("stats", parents=[common], help="bir günün özeti")
    st.add_argument("--date", default=None, help="YYYY-MM-DD (varsayılan: bugün, İstanbul)")
    return p


def setup_logging(data_dir: str, verbose: bool):
    root = logging.getLogger()
    root.setLevel(logging.DEBUG if verbose else logging.INFO)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(threadName)s %(name)s: %(message)s")
    sh = logging.StreamHandler()
    sh.setFormatter(fmt)
    root.addHandler(sh)
    log_dir = os.path.join(data_dir, "logs")
    os.makedirs(log_dir, exist_ok=True)
    fh = logging.handlers.RotatingFileHandler(os.path.join(log_dir, "collector.log"),
                                              maxBytes=5_000_000, backupCount=5, encoding="utf-8")
    fh.setFormatter(fmt)
    root.addHandler(fh)


def make_context(a) -> Context:
    state_dir = os.path.join(a.data_dir, "state")
    budget = Budget(os.path.join(state_dir, "budget.json"), a.max_per_hour)
    soap = SoapClient(a.base_url, state_dir, budget, timeout=a.timeout, fallback_wsdl_dir=REPO_WSDL)
    return Context(data_dir=a.data_dir, soap=soap, budget=budget, writer=RawWriter(a.data_dir),
                   state=StreamState(os.path.join(state_dir, "streams.json")),
                   fleet_interval=a.fleet_interval, timeout=a.timeout, ckan_url=a.ckan_url,
                   tkm_url=a.tkm_url, metro_url=a.metro_url, priority_lines_file=a.priority_lines,
                   priority_share=a.priority_share,
                   download_hosts=ALLOWED_DOWNLOAD_HOSTS + tuple(a.ckan_download_host))


def seed_budget(ctx: Context):
    """Son bir saatin ham kayıtlarındaki SeferGerceklesme çağrılarını bütçeye kat."""
    since = time.time() - 3600
    added = ctx.budget.merge_observed(recent_fetch_times(ctx.data_dir, BUDGETED, since))
    if added:
        logging.getLogger(__name__).warning(
            "ham kayıtlarda bütçede olmayan %d çağrı bulundu; bütçeye eklendi", added)


def select(classes, names: str | None):
    if not names:
        return list(classes)
    wanted = {n.strip() for n in names.split(",")}
    unknown = wanted - {c.name for c in classes}
    if unknown:
        sys.exit(f"bilinmeyen akış: {', '.join(sorted(unknown))}")
    return [c for c in classes if c.name in wanted]


def cmd_probe(ctx: Context, a):
    for svc in SERVICES:
        try:
            w = ctx.soap.wsdl(svc, refresh=True)
        except Exception as e:
            print(f"== {svc}: WSDL alınamadı: {e}")
            continue
        print(f"== {svc}  ns={w.tns}")
        for name, op in w.ops.items():
            if name.endswith("_json"):
                print(f"   {name}({', '.join(op.params)})  action={op.action}")
    for label, method, args, stream in (("filo", "GetFiloAracKonum_json", (), "fleet"),
                                        (f"hat {a.line}", "GetHatOtoKonum_json", (a.line,), "line_positions")):
        params = ctx.soap.params_for("SeferGerceklesme", method, args)
        try:
            payload = ctx.soap.call("SeferGerceklesme", method, *args)
        except Exception as e:
            ctx.writer.write(stream, params, error=f"{type(e).__name__}: {e}")
            print(f"-- {label}: HATA {type(e).__name__}: {e}")
            continue
        ctx.writer.write(stream, params, payload=payload)
        if isinstance(payload, list):
            keys = list(payload[0].keys()) if payload and isinstance(payload[0], dict) else []
            print(f"-- {label}: {len(payload)} kayıt; alanlar: {', '.join(keys)}")
        else:
            print(f"-- {label}: JSON liste değil: {str(payload)[:200]}")
    b = ctx.budget.snapshot()
    print(f"bütçe: son 1 saatte {b['used_last_hour']}/{b['max_per_hour']} SeferGerceklesme çağrısı")


def cmd_daily_now(ctx: Context, a):
    for cls in select(DAILY_STREAMS, a.streams):
        s = cls(ctx)
        try:
            if isinstance(s, ArchiveTasksStream):
                if not s.pending_dates():
                    print(f"{s.name}: bekleyen gün yok")
                while s.pending_dates():
                    before = s.pending_dates()
                    s.run_once()
                    if s.pending_dates() == before:
                        break  # boş döndü; sonra tekrar denenecek
            else:
                s.run_once()
            print(f"{s.name}: tamam")
        except Exception as e:
            print(f"{s.name}: HATA {type(e).__name__}: {e}")


def main(argv=None):
    a = build_parser().parse_args(argv)
    if a.cmd == "stats":
        print_summary(summarize(a.data_dir, a.date or ist_date()), a.max_per_hour)
        return
    setup_logging(a.data_dir, a.verbose)
    ctx = make_context(a)
    seed_budget(ctx)
    if a.cmd == "probe":
        cmd_probe(ctx, a)
    elif a.cmd == "daily-now":
        cmd_daily_now(ctx, a)
    elif a.cmd == "run":
        streams = [cls(ctx) for cls in select(ALL_STREAMS, a.streams)]
        Runner(ctx, streams).run_forever()


if __name__ == "__main__":
    main()
