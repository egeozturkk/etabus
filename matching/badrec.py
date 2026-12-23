"""Çevrimdışı okuyucularda bozuk kayıt: yalnız kendisi atlanır, sayılır, dosya başına tek özet log satırı.

Ayrıca dosyanın kullanılabilirliği: okuyucunun aday saydığı kayıtların yarıdan fazlası elendiyse ERROR (şema
değişikliği gibi bütün dosyayı etkileyen durumlar kayıt başına "bozuk" sayılmayabilir: alan adı değişince alan
yalnızca "yok" görünür). Hiç aday yoksa (gerçekten boş girdi) eski davranış: sessiz.
"""

# Bozuk kaydın verebileceği hatalar: kayıt sözlük değil, alan eksik/tipi yanlış, zaman damgası taşar.
BAD_RECORD = (AttributeError, KeyError, TypeError, ValueError, OverflowError, OSError)


class UnusableInput(ValueError):
    """Dolu girdinin aday kayıtlarının hiçbiri kullanılamadı (ör. şema değişti): çıktı yayımlanmamalı."""


def not_task(r) -> bool:
    """İptal (I) ya da atanmamış (B) görev: okuyucuların çoğu için aday değil."""
    return r.get("SGOREVDURUM") in ("I", "B")


def opt_str(v) -> bool:
    """Metin ya da boş (None) mu? Arşivde hat/güzergah alanı için geçerli değerler."""
    return v is None or isinstance(v, str)


def _clip(x):
    ex = repr(x)
    return ex if len(ex) <= 300 else ex[:300] + "…"


class Skipped:
    """Atlanan kayıt sayacı; ilk bozuk kaydı örnek olarak tutar. `seen`/`used`: okuyucunun aday saydığı ve
    kullanabildiği kayıt sayıları (okuyucu doldurur; doldurmazsa kullanılabilirlik denetimi yapılmaz)."""
    __slots__ = ("n", "example", "seen", "used", "sample")

    def __init__(self):
        self.n, self.example = 0, None
        self.seen, self.used, self.sample = 0, 0, None

    def add(self, rec):
        self.n += 1
        if self.n == 1:
            self.example = rec

    def tally(self, rows, used, excluded, not_candidates=0):
        """Aday/kullanılan sayıları. Kayıt başına ek iş yok: kullanılanlar kayıtların en az yarısıysa aday sayısı
        gerekmez (ERROR koşulu oluşamaz); değilse aday (excluded(r) yanlış olan) kayıtlar ikinci geçişte sayılır.
        not_candidates: excluded'ın yakalamadığı, okuyucunun "beklenen, aday değil" saydığı kayıt sayısı."""
        self.used += used
        if used * 2 >= len(rows) - not_candidates:
            self.seen += used  # alt sınır: yeter, ERROR koşulu oluşamaz
            return
        self.seen -= not_candidates
        for r in rows:
            try:
                if excluded(r):
                    continue
            except BAD_RECORD:
                pass  # sözlük olmayan kayıt da adaydır
            self.seen += 1
            if self.sample is None:
                self.sample = r

    @property
    def unusable(self) -> bool:
        """Aday vardı ama hiçbiri kullanılamadı."""
        return self.seen > 0 and self.used == 0

    def report(self, log, source, what="görev arşivi") -> bool:
        """Dosya başına tek WARNING satırı (kayıt başına log yok); örnek kayıt 300 karakterle kırpılır. Adayların
        yarıdan fazlası elendiyse ek olarak ERROR. Dönüş: `unusable`."""
        if self.n:
            log.warning("%s: %d bozuk %s kaydı atlandı; örnek: %s", source, self.n, what, _clip(self.example))
        if self.seen and self.used * 2 < self.seen:
            log.error("%s: %d aday %s kaydının %s kullanılabildi (biçim/şema değişmiş olabilir); örnek: %s",
                      source, self.seen, what, "hiçbiri" if not self.used else f"yalnız {self.used} tanesi",
                      _clip(self.example if self.n else self.sample))
        return self.unusable
