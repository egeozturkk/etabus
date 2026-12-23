"""Zaman yardımcıları. İstanbul saati sabit UTC+3 (zoneinfo kullanılmıyor, Windows'ta tzdata sorunu)."""
import datetime as dt

IST = dt.timezone(dt.timedelta(hours=3), "UTC+03")


def now_utc() -> dt.datetime:
    return dt.datetime.now(dt.timezone.utc)


def iso_utc(t: dt.datetime | None = None) -> str:
    return (t or now_utc()).astimezone(dt.timezone.utc).isoformat(timespec="seconds")


def ist_date(t: dt.datetime | None = None) -> str:
    """Kayıt dosyası adı için İstanbul tarihi (YYYY-MM-DD)."""
    return (t or now_utc()).astimezone(IST).strftime("%Y-%m-%d")


def seconds_until_local(hour: int, minute: int, now: dt.datetime | None = None) -> float:
    """Bir sonraki İstanbul saati hour:minute anına kalan saniye."""
    now = (now or now_utc()).astimezone(IST)
    target = now.replace(hour=hour, minute=minute, second=0, microsecond=0)
    if target <= now:
        target += dt.timedelta(days=1)
    return (target - now).total_seconds()
