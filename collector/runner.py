"""Sürekli toplama: her akış ayrı iş parçacığında; dakikada bir data/status.json; temiz kapanış."""
import logging
import os
import signal
import threading
import time

from .http import LimitExceeded
from .soap import BudgetUnavailable
from .state import write_json_atomic
from .streams import Context, IntervalStream, LinePositionsStream, Stream
from .timeutil import iso_utc

log = logging.getLogger(__name__)


class Runner:
    def __init__(self, ctx: Context, streams: list[Stream], status_interval: float = 60):
        self.ctx = ctx
        self.streams = streams
        self.status_interval = status_interval
        self.stop = threading.Event()
        self.started_at = iso_utc()
        self.threads: list[threading.Thread] = []

    def _loop(self, s: Stream):
        delay = s.initial_delay()
        while not self.stop.wait(delay):
            t0 = time.monotonic()
            try:
                hint = s.run_once()
            except BudgetUnavailable:
                s.skipped += 1
                delay = max(5.0, min(self.ctx.budget.seconds_until_free(s.reserve), 3600))
                log.debug("%s: bütçe dolu, %.0f sn sonra", s.name, delay)
                continue
            except Exception as e:  # tek akışın hatası diğerlerini durdurmaz
                s.runs += 1
                s.errors += 1
                s.consecutive_errors += 1
                s.last_error = f"{type(e).__name__}: {e}"[:500]
                s.last_error_utc = iso_utc()
                if isinstance(e, LimitExceeded) and s.budgeted:
                    delay = max(60.0, self.ctx.budget.seconds_until_free(s.reserve))
                else:
                    delay = s.error_delay()
                log.warning("%s hata (%d. ardışık): %s; %.0f sn sonra tekrar",
                            s.name, s.consecutive_errors, s.last_error, delay)
                continue
            s.runs += 1
            s.ok += 1
            s.consecutive_errors = 0
            s.last_success_utc = iso_utc()
            if hint is not None:
                delay = hint
            elif isinstance(s, IntervalStream):
                delay = max(0.0, s.interval - (time.monotonic() - t0))  # sabit kadans
            else:
                delay = s.next_delay()

    def status(self) -> dict:
        vmap = next((s.vmap for s in self.streams if isinstance(s, LinePositionsStream)), None)
        return {
            "updated_at_utc": iso_utc(),
            "started_at_utc": self.started_at,
            "pid": os.getpid(),
            "budget": self.ctx.budget.snapshot(),
            "vehicle_line_map_size": len(vmap.data) if vmap else None,
            "streams": {s.name: s.status() for s in self.streams},
        }

    def write_status(self):
        write_json_atomic(os.path.join(self.ctx.data_dir, "status.json"), self.status())

    def start(self):
        for s in self.streams:
            t = threading.Thread(target=self._loop, args=(s,), name=s.name, daemon=True)
            t.start()
            self.threads.append(t)

    def run_forever(self):
        def handle(signum, _frame):
            log.info("sinyal %s alındı, kapanıyor", signum)
            self.stop.set()
        signal.signal(signal.SIGINT, handle)
        signal.signal(signal.SIGTERM, handle)
        log.info("toplayıcı başladı: %s", ", ".join(s.name for s in self.streams))
        self.start()
        while not self.stop.wait(self.status_interval):
            self.write_status()
        for t in self.threads:
            t.join(timeout=15)  # süren bir istek varsa en fazla 15 sn bekle
        self.write_status()
        log.info("toplayıcı durdu")
