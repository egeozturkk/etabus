"""Kalıcı saatlik istek bütçesi.

Son 1 saatteki çağrı zaman damgaları diskte tutulur; yeniden başlatma limiti aşmaya yol açmaz.
Limit işareti gelince bir sonraki saat dilimine kadar tüm çağrılar durdurulur. Kısa süre içinde
yeni işaret gelirse (ör. saatlerce süren geçici engel) bekleme 2, 4, en çok 6 saate uzar; engel
sürerken saatte bir deneme yapıp engeli uzatmamak için.
"""
import json
import logging
import os
import threading
import time

log = logging.getLogger(__name__)

WINDOW = 3600.0
STRIKE_MEMORY = 6 * 3600.0  # bu süre içinde gelen işaretler ardışık sayılır
MAX_BLOCK = 6 * 3600.0


class Budget:
    def __init__(self, path: str, max_per_hour: int, clock=time.time):
        self.path = path
        self.max_per_hour = max_per_hour
        self.clock = clock
        self._lock = threading.Lock()
        self.calls: list[float] = []
        self.blocked_until = 0.0
        self.strikes = 0
        self.last_signal = 0.0
        self._load()

    def _load(self):
        try:
            with open(self.path, encoding="utf-8") as f:
                d = json.load(f)
            self.calls = sorted(float(t) for t in d.get("calls", []))
            self.blocked_until = float(d.get("blocked_until", 0))
            self.strikes = int(d.get("strikes", 0))
            self.last_signal = float(d.get("last_signal", 0))
        except FileNotFoundError:
            pass
        except (ValueError, OSError) as e:
            # Bozuk durum dosyası: güvenli tarafta kal, bir saat hiç çağrı yapma.
            log.error("bütçe dosyası okunamadı (%s); bir saat bekleniyor", e)
            self.blocked_until = self.clock() + WINDOW

    def _save(self):
        os.makedirs(os.path.dirname(self.path) or ".", exist_ok=True)
        tmp = self.path + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump({"calls": self.calls, "blocked_until": self.blocked_until,
                       "strikes": self.strikes, "last_signal": self.last_signal}, f)
        os.replace(tmp, self.path)

    def _prune(self, now: float):
        cutoff = now - WINDOW
        while self.calls and self.calls[0] <= cutoff:
            self.calls.pop(0)

    def try_acquire(self, reserve: int = 0) -> bool:
        """Bir çağrı hakkı al. `reserve` kadar hak daha öncelikli akışlara bırakılır."""
        with self._lock:
            now = self.clock()
            self._prune(now)
            if now < self.blocked_until:
                return False
            if len(self.calls) >= self.max_per_hour - reserve:
                return False
            self.calls.append(now)
            self._save()
            return True

    def block_until_next_hour(self):
        """Limit aşıldı işareti: ilk işarette bir sonraki saat başı + 1 dk'ya kadar dur (en az kayan
        pencere kadar); son işaretten sonraki 6 saat içinde gelen her yeni işarette 2, 4, 6 saat."""
        with self._lock:
            now = self.clock()
            if self.last_signal and now - self.last_signal < STRIKE_MEMORY:
                self.strikes += 1
            else:
                self.strikes = 1
            self.last_signal = now
            next_hour = (now // 3600 + 1) * 3600 + 60
            oldest_free = (self.calls[0] + WINDOW) if self.calls else now
            until = max(next_hour, oldest_free)
            if self.strikes > 1:
                until = max(until, now + min(WINDOW * 2 ** (self.strikes - 1), MAX_BLOCK))
            self.blocked_until = max(self.blocked_until, until)
            self._save()
            log.warning("limit işareti (%d. ardışık): SeferGerceklesme çağrıları %s'e kadar durduruldu",
                        self.strikes, time.strftime("%H:%M:%S", time.localtime(self.blocked_until)))

    def merge_observed(self, times: list[float], tolerance: float = 120.0) -> int:
        """Ham kayıtlarda görülen ama bütçede olmayan çağrıları ekle (ör. başka bir süreç yaptıysa).

        Ham kaydın zamanı çağrı bitince alınır, bütçeninki çağrıdan önce; bu yüzden bir ham zaman,
        kendinden en fazla `tolerance` sn önceki eşleşmemiş bir bütçe kaydıyla aynı çağrı sayılır.
        """
        with self._lock:
            now = self.clock()
            self._prune(now)
            unmatched = list(self.calls)
            added = []
            for t in sorted(x for x in times if now - WINDOW < x <= now):
                match = next((c for c in unmatched if t - tolerance <= c <= t), None)
                if match is not None:
                    unmatched.remove(match)
                else:
                    added.append(t)
            if added:
                self.calls = sorted(self.calls + added)
                self._save()
            return len(added)

    def seconds_until_free(self, reserve: int = 0) -> float:
        with self._lock:
            now = self.clock()
            self._prune(now)
            wait = max(0.0, self.blocked_until - now)
            over = len(self.calls) - (self.max_per_hour - reserve) + 1
            if over > 0:
                wait = max(wait, self.calls[over - 1] + WINDOW - now)
            return wait

    def snapshot(self) -> dict:
        with self._lock:
            now = self.clock()
            self._prune(now)
            return {
                "used_last_hour": len(self.calls),
                "max_per_hour": self.max_per_hour,
                "blocked_until": self.blocked_until if self.blocked_until > now else None,
                "limit_strikes": self.strikes if self.last_signal and now - self.last_signal < STRIKE_MEMORY else 0,
            }
